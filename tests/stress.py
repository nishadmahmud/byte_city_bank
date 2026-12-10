"""Paraphrase stress test.

  python -m tests.stress gen 60      # random ASTs over the whole keyword table, said in English by gpt-4.1
  python -m tests.stress run         # compile every saved case (no cache) and diff
  python -m tests.stress parser      # same, with the deterministic fallback parser only

Cases are saved to tests/stress_cases.json. A diff can be the generator's fault (a bad
sentence), so read the text of every miss before changing the compiler.
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import time
from pathlib import Path

import app  # noqa: F401  (loads .env)
from app.compiler import _compile_text, warmup
from app.compiler.check import normalize_text
from app.compiler.llm import _get_client
from app.keywords import BUILTIN_FACTS, FEATURES, keyword_table_text

CASES = Path(__file__).with_name("stress_cases.json")
R = random.Random(2027)


def num_leaf(fact, lo, hi):
    return {"fact": fact, "op": R.choice(["gte", "lte", "gt", "lt"]), "value": R.randint(lo, hi)}


def random_leaf():
    f = R.choice(list(FEATURES) + list(BUILTIN_FACTS) + ["event"] * 6)
    if f == "event":
        return R.choice([
            num_leaf("event.amount", 100, 90000),
            {"fact": "event.customer.segment", "op": "eq", "value": R.choice(["ELDERLY", "STUDENT", "EXPAT_FAMILY"])},
            {"fact": "event.customer.age_band", "op": "in", "value": R.sample(["18-25", "46-59", "60+"], 2)},
            {"fact": "event.memo", "op": "contains_any", "value": R.sample(["gift", "Customs", "invest", "বিকাশ", "lottery"], 2)},
            {"fact": "event.rail", "op": R.choice(["eq", "neq"]), "value": R.choice(["RTGS", "NPSB", "INTERNAL"])},
            {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
            {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"},
            {"fact": "event.geo", "op": "eq", "value": R.choice(["Dhaka", "Chattogram"])},
            num_leaf("event.customer.last_active_days", 30, 900),
            num_leaf("event.customer.account_age_days", 5, 400),
            {"fact": "event.memo", "op": "is_missing", "value": None},
        ])
    if f in ("counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home"):
        return {"fact": f, "op": "eq", "value": R.choice([True, False])}
    if f in ("f.last_memo", "f.last_out_memo"):
        return R.choice([{"fact": f, "op": "is_missing", "value": None},
                         {"fact": f, "op": "contains_any", "value": ["urgent", "help"]}])
    if f == "f.last_reset_method":
        return {"fact": f, "op": "eq", "value": R.choice(["CALL_CENTER", "SMS_OTP"])}
    if f == "f.new_device":
        return {"fact": f, "op": "neq", "value": "D-1"}
    if f.startswith("f.mins_since") or f == "counterparty.mins_since_beneficiary_add":
        return num_leaf(f, 5, 120)
    if f == "txn.hour":
        return num_leaf(f, 0, 5)
    if f in ("account.balance",) or "sum" in f or "max" in f or "amt" in f:
        return num_leaf(f, 1000, 80000)
    if f == "txn.amount_pct_of_monthly_avg":
        return num_leaf(f, 150, 600)
    return num_leaf(f, 1, 6)


def random_rule():
    n = R.choice([1, 2, 2, 3])
    leaves = [random_leaf() for _ in range(n)]
    if n == 1:
        when = leaves[0]
    elif n == 2:
        when = {R.choice(["all", "any"]): leaves}
    else:
        shape = R.choice(["all3", "all+any", "any+not"])
        if shape == "all3":
            when = {"all": leaves}
        elif shape == "all+any":
            when = {"all": [leaves[0], {"any": leaves[1:]}]}
        else:
            when = {"any": [leaves[0], {"not": {"all": leaves[1:]}}]}
    decision = R.choice(["DECLINE", "HOLD", "APPROVE"])
    reason = "NONE" if decision == "APPROVE" else R.choice(
        ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING", "DORMANT_REACTIVATION"])
    return {"when": when, "then": {"decision": decision, "reason": reason,
                                   "freeze": decision == "DECLINE" and R.random() < 0.4},
            "stop": R.random() < 0.5}


SAY = """You are the bank's risk desk. Say the given compiled fraud rule out loud as ONE piece of natural English, the way a risk officer would. Follow these conventions exactly:
- Never use code names (no keyword, field or event-type names, no f.xxx). Name every fact by its meaning with enough detail that exactly one keyword of the table fits: say the window in minutes ("in the 30 minutes before this one"), which events ("outgoing payments (transfers, MFS cash-outs, card payments or bill payments)" - always list the four kinds), what is shared (same account / same customer / same card / same device / same payee account), and whether the current event also counts ("including this one") or not ("before this one").
- Numbers in digits exactly. gte="X or more"/"at least X"; lte="X or less"/"no more than X"; gt="more than X"; lt="less than X".
- Open text values in double quotes exactly. Enum values may be said in plain words that fit exactly one value.
- neq: "is not equal to"/"is something other than". not: "it is not the case that ...". is_missing: "is missing or null". in: "is one of"; not_in: "is none of"; contains_any: "contains any of these, ignoring case: ...".
- Grouping: never a bare "A and B or C"; use "both ... and ...", "either ... or ...", "all of these: ...", "any one of these: ...".
- Outcome said once with these words: approve it / hold it / decline it; "as an account takeover" / "as mule activity" / "as a social engineering scam" / "as card testing" / "as a dormant reactivation" / "with no fraud reason"; "and freeze the account" only if freeze is true; "and don't check any further rules" if stop is true, else "and keep checking the rest".
- Vary the wording: outcome first or last, one sentence or two. Say every part of the condition and nothing else.
Return JSON {"text": "..."}.

KEYWORD TABLE:
""" + keyword_table_text()


async def say(rule, sem):
    async with sem:
        r = await _get_client().chat.completions.create(
            model="gpt-4.1", temperature=0.9, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": SAY}, {"role": "user", "content": json.dumps(rule)}])
        return json.loads(r.choices[0].message.content)["text"]


def canon(c):
    if isinstance(c, dict) and ("all" in c or "any" in c):
        k = "all" if "all" in c else "any"
        return {k: sorted((canon(x) for x in c[k]), key=lambda x: json.dumps(x, sort_keys=True))}
    if isinstance(c, dict) and "not" in c:
        return {"not": canon(c["not"])}
    if isinstance(c, dict) and isinstance(c.get("value"), list) and c.get("op") in ("in", "not_in", "contains_any"):
        return dict(c, value=sorted(c["value"], key=str))
    return c


def same_rule(a, b):
    return (isinstance(a, dict) and canon(a["when"]) == canon(b["when"]) and a["then"] == b["then"]
            and a["stop"] == b["stop"])


async def gen(n):
    rules = [random_rule() for _ in range(n)]
    sem = asyncio.Semaphore(12)
    texts = await asyncio.gather(*(say(r, sem) for r in rules))
    CASES.write_text(json.dumps([{"text": t, "rule": r} for t, r in zip(texts, rules)], ensure_ascii=False, indent=1),
                     encoding="utf-8")
    print(f"saved {n} cases to {CASES}")


async def run(mode):
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    if mode == "llm":
        await warmup()
    sem = asyncio.Semaphore(8)

    async def one(c):
        async with sem:
            t0 = time.monotonic()
            if mode == "parser":
                from app.compiler import _apply_outcome
                from app.compiler.parser import parse_rule
                got = parse_rule(c["text"])
                got = _apply_outcome(c["text"], got) if got else None
            else:
                got, _ = await _compile_text(normalize_text(c["text"]))
            return got, time.monotonic() - t0

    res = await asyncio.gather(*(one(c) for c in cases))
    ok = refused = 0
    for c, (got, dt) in zip(cases, res):
        if same_rule(got, c["rule"]):
            ok += 1
            continue
        refused += got is None
        print(f"\nMISS ({dt:.1f}s): {c['text']}")
        print("  want:", json.dumps(c["rule"], ensure_ascii=False))
        print("  got: ", json.dumps(got, ensure_ascii=False))
    print(f"\n{mode}: {ok}/{len(cases)} exact" + (f", {refused} refused (no rule)" if mode == "parser" else ""))


if __name__ == "__main__":
    cmd = sys.argv[1]
    asyncio.run(gen(int(sys.argv[2])) if cmd == "gen" else run("parser" if cmd == "parser" else "llm"))
