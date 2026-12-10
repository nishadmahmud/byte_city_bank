"""OpenAI call that turns one rule text into a rule AST (Structured Outputs)."""
from __future__ import annotations

import asyncio
import json
import logging
import os

from ..keywords import ALL_KEYWORDS, DECISIONS, OPERATORS, REASONS, UNDEFINED, keyword_table_text

log = logging.getLogger("nightwatch.llm")

_SCALAR_SCHEMAS = [{"type": "string"}, {"type": "integer"}, {"type": "boolean"}, {"type": "null"}]

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["when", "decision", "reason", "freeze", "stop"],
    "properties": {
        "when": {"$ref": "#/$defs/cond"},
        "decision": {"type": "string", "enum": list(DECISIONS)},
        "reason": {"type": "string", "enum": list(REASONS)},
        "freeze": {"type": "boolean"},
        "stop": {"type": "boolean"},
    },
    "$defs": {
        "cond": {
            "anyOf": [
                {"type": "object", "additionalProperties": False, "required": ["all"],
                 "properties": {"all": {"type": "array", "items": {"$ref": "#/$defs/cond"}}}},
                {"type": "object", "additionalProperties": False, "required": ["any"],
                 "properties": {"any": {"type": "array", "items": {"$ref": "#/$defs/cond"}}}},
                {"type": "object", "additionalProperties": False, "required": ["not"],
                 "properties": {"not": {"$ref": "#/$defs/cond"}}},
                {"type": "object", "additionalProperties": False, "required": ["fact", "op", "value"],
                 "properties": {
                     "fact": {"type": "string", "enum": list(ALL_KEYWORDS) + [UNDEFINED]},
                     "op": {"type": "string", "enum": list(OPERATORS)},
                     "value": {"anyOf": _SCALAR_SCHEMAS + [
                         {"type": "array", "items": {"anyOf": _SCALAR_SCHEMAS}}]},
                 }},
            ]
        }
    },
}

SYSTEM_PROMPT = f"""You compile one bank fraud rule, spoken in English by a risk officer, into an exact rule AST.

OUTPUT: JSON with "when" (a condition), "decision", "reason", "freeze", "stop".
Condition forms: {{"all":[...]}} (every child true; empty all = true), {{"any":[...]}} (at least one; empty any = false), {{"not": c}}, or a leaf {{"fact": keyword, "op": operator, "value": value}}.

OPERATORS: eq, neq (same JSON type), gt, gte, lt, lte (integers), in, not_in (array), contains_any (array of strings; case-insensitive substring), is_missing (value null).

HOW THE DESK SPEAKS (strict conventions; every text means exactly one rule):
- Facts are named by meaning, never by code name, with enough detail that exactly one keyword fits. Match window length (minutes), which event types, what is keyed on (same account / same customer / same card / same device / same payee account), whether it is a count / sum / largest amount / number of different values / minutes since / latest value, any filter (failed logins, amount at least 10000, amount at most 100, payees never paid before), and whether the current event also counts ("including this one" / "this one also counts") or not.
- If the text names something the table does NOT define (a risk score, a window that does not exist for that feature such as failed logins over 25 minutes is f.failed_25m but over 40 minutes is undefined, outgoing payments counted over 45 minutes, etc.), use fact "{UNDEFINED}". Never approximate to a nearby keyword.
- "outgoing payments" always means transfers, MFS cash-outs, card payments and bill payments together.
- Numbers are in digits, exactly as in the rule: "50000 Taka" -> 50000. Windows like "in the 10 minutes before this one" are part of the keyword, not a value.
- Boundaries: "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than X" = gt; "less than X" = lt.
- "is not equal to"/"is something other than" = neq. "it is not the case that ..." = not over the whole group it covers. "is missing or null" = is_missing (value null).
- "is one of" = in, "is none of" = not_in (also for a one-element list). "contains any of these, ignoring case: ..." = contains_any.
- Open text values (memos, names, places, categories, reset methods) appear in double quotes; copy them exactly, keeping case, spacing and Bangla.
- Published enum values may be said in words: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+"; "online card payment" -> event.entry_mode eq "ONLINE"; "a failed login" -> event.success eq false.
- Types: booleans are true/false, null is null. When the text says "the number 1" or "the string \\"7000\\"" use exactly that JSON type, even if it can never match.
- Grouping: "both ... and ...", "either ... or ...", "all of these: ...", "any one of these: ...", "three things: ..." -> all/any. An empty group/list is said explicitly ("one of an empty list of values, which is never true" -> in []; "all of an empty list of conditions, which is always true" -> all []).
- Prefer the built-in fact or feature that matches the meaning (e.g. "a payee they have never paid before" -> counterparty.is_new eq true; "the customer's SIM was swapped 60 minutes ago or less" -> f.mins_since_sim_swap lte 60). Use event.* keywords when the text names a field of the current event ("the amount", "the memo", "the merchant's country").
- Facts that only exist on some event kinds already imply that kind: counterparty.* (transfers), the memo (transfers and MFS cash-outs), merchant/card/entry mode (card payments), rail (transfers), agent (cash-outs). Phrases like "a transfer to a payee ...", "the memo of a transfer or MFS cash-out", "this card payment's merchant" are just that fact: never add an event.type leaf unless the text separately states what kind of event this must be as its own condition. event.type values are exactly the codes in the event-type list (e.g. MFS_CASHOUT, CARD_TXN).
- "in the N minutes before this one" with nothing saying this event also counts means the current event does NOT count: pick the "excludes current" feature. Pick an "INCLUDES current" feature only when the text says this one counts too ("including this one", "this transfer also counts").
- The window in the feature name must be exactly the minutes the text says (60 minutes -> a _60m feature). If no feature has that window, use "{UNDEFINED}".
- Every part of the condition is said, nothing extra. Never add checks of your own. Ignore what the reason or memo suggests; follow the text exactly.

OUTCOME WORDS: decision approve/hold/decline -> APPROVE/HOLD/DECLINE. Reason "as an account takeover"/"as mule activity"/"as a social engineering scam"/"as card testing"/"as a dormant reactivation" -> ACCOUNT_TAKEOVER/MULE_ACTIVITY/SOCIAL_ENGINEERING_SCAM/CARD_TESTING/DORMANT_REACTIVATION; "with no fraud reason" -> NONE. "freeze the account" -> freeze true (otherwise false). "don't check any further rules" -> stop true; "keep checking the rest" -> stop false.

KEYWORD TABLE:
{keyword_table_text()}

EXAMPLES
Text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
AST: {{"when":{{"all":[{{"fact":"f.mins_since_sim_swap","op":"lte","value":60}},{{"fact":"counterparty.is_new","op":"eq","value":true}},{{"any":[{{"fact":"event.amount","op":"gte","value":50000}},{{"fact":"f.out_count_10m","op":"gte","value":1}}]}}]}},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}}

Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
AST: {{"when":{{"all":[{{"fact":"f.failed_logins_45m","op":"gte","value":2}},{{"fact":"f.mins_since_sim_swap","op":"lte","value":60}}]}},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}}
"""


_client = None


def _get_client():
    global _client
    if _client is None:
        from openai import AsyncOpenAI
        _client = AsyncOpenAI(max_retries=0)
    return _client


def available() -> bool:
    return bool(os.environ.get("OPENAI_API_KEY"))


async def compile_with(model: str, text: str, timeout: float, feedback: str | None = None,
                       candidates: list[dict] | None = None) -> dict:
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Text: {json.dumps(text, ensure_ascii=False)}"}]
    if feedback:
        messages.append({"role": "user", "content": f"Your previous answer was wrong: {feedback}. Fix it."})
    if candidates:
        listing = "\n".join(f"Candidate {chr(65 + i)}: {json.dumps(c, ensure_ascii=False)}" for i, c in enumerate(candidates))
        messages.append({"role": "user", "content":
                         "Two independent compilers disagree on this text:\n" + listing +
                         "\nRe-read the text phrase by phrase against the conventions and the keyword table "
                         "(window minutes, which events, same account/customer/card/device/payee, whether this "
                         "event counts, operator boundaries, grouping). Output the single correct AST; it may "
                         "equal one candidate or neither."})
    resp = await asyncio.wait_for(
        _get_client().chat.completions.create(
            model=model,
            messages=messages,
            temperature=0,
            seed=7,
            response_format={"type": "json_schema",
                             "json_schema": {"name": "rule", "strict": True, "schema": SCHEMA}},
        ),
        timeout=timeout,
    )
    out = json.loads(resp.choices[0].message.content)
    return {"when": out["when"],
            "then": {"decision": out["decision"], "reason": out["reason"], "freeze": out["freeze"]},
            "stop": out["stop"]}
