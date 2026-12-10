"""Deterministic fallback compiler, used only when OpenAI is down, rate limited or invalid.

It understands the desk's conventions (Rule Language §1.7): fixed boundary phrases,
fixed grouping words, quoted open values, and facts named by meaning. Each leaf is
matched to a keyword by a *signature* (what is measured, which events, keyed on what,
window, whether this event counts, filter). If any part does not resolve to exactly
one keyword it returns None (-> 422), never a guess.
"""
from __future__ import annotations

import json
import re

from ..keywords import FEATURES

# ------------------------------------------------------------------ text preparation
_Q = re.compile(r"\"([^\"]*)\"|“([^”]*)”")


def _mask(text: str):
    quoted: list[str] = []

    def q(m):
        quoted.append(m.group(1) if m.group(1) is not None else m.group(2))
        return f" QQ{len(quoted) - 1} "

    s = _Q.sub(q, text)
    s = s.replace("’", "'").replace("—", ", ").replace("–", ", ")
    s = re.sub(r"\s+", " ", s)
    low = s.lower()
    # event-kind lists that contain 'or' / commas: mask before splitting on connectors
    low = re.sub(r"\(?\s*(?:a |an |meaning |including |which means |whether )?(?:a |an )?transfers?, (?:an? )?mfs cash-?outs?, "
                 r"(?:a )?card payments?,? (?:or|and) (?:a )?bill payments?\s*\)?", " outpaykinds ", low)
    low = re.sub(r"\btransfers? or (?:mfs )?cash-?outs?\b", "xferorcash", low)
    low = re.sub(r"\btransfers? or logins?\b|\blogins? or transfers?\b", "loginorxfer", low)
    # boundary phrases that contain 'or'
    low = re.sub(r"(-?\d+)((?: taka| minutes?| days?| percent| times)?(?: ago)?) or more\b", r"GTE \1\2", low)
    low = re.sub(r"(-?\d+)((?: taka| minutes?| days?| percent| times)?(?: ago)?) or less\b", r"LTE \1\2", low)
    # value lists: "qq0, qq1 or qq2" -> "qq0 qq1 qq2" so list commas/ors are not connectors
    for _ in range(6):
        low = re.sub(r"(qq\d+)\s*(?:,\s*)?(?:\b(?:or|and)\b\s*)?(?=qq\d+)", r"\1 ", low)
    low = re.sub(r"\b(?:first|second|third|fourth),\s*", " ", low)
    # feature filters said as amounts: keep them out of the comparison
    low = re.sub(r"(card payments?.{0,60}?)\b(?:of|with|each with|each of|for)\b(?: an amount of| amounts? of)?\s*"
                 r"(?:LTE 100|at most 100|no more than 100)(?: taka)?(?: each)?", r"\1 smallamt ", low)
    low = re.sub(r"((?:xferorcash|transfers?|cash-?outs?).{0,60}?)\b(?:of|with|each with|each of|for)\b(?: an amount of| amounts? of)?\s*"
                 r"(?:GTE 10000|at least 10000)(?: taka)?(?: each)?", r"\1 bigamt ", low)
    low = re.sub(r"\bis missing or null\b", " ISMISSING ", low)
    # filler phrases
    low = re.sub(r"\bon top of (?:both of )?(?:those|these|that)\b|\bin addition\b|\bas well as that\b", " ", low)
    return low, quoted


# ------------------------------------------------------------------ outcome stripping
_OUT_VERB = re.compile(r"\b(?:then\s+)?(?:decline|hold|approve)\s+(?:it|this|the (?:transaction|payment|event))\b")


def _condition_span(low: str) -> str | None:
    sentences = [s.strip() for s in re.split(r"(?<=[.!])\s+", low) if s.strip()]
    conds = []
    for s in sentences:
        s = s.rstrip(". ")
        m = _OUT_VERB.search(s)
        if not m:
            if re.search(r"\b(further rules|checking the rest|check the rest)\b", s):
                continue
            conds.append(s)
            continue
        before, after = s[:m.start()], s[m.end():]
        b = re.sub(r"^\s*(?:if|when|whenever|in case)\b", "", before).strip(" ,")
        b = re.sub(r",?\s*then$", "", b).strip(" ,")
        if b:
            conds.append(b)
        else:
            w = re.search(r"\b(?:when|if|whenever|in case)\b(.*)$", after)
            if w:
                conds.append(w.group(1))
    if len(conds) != 1:
        return None
    c = conds[0]
    c = re.sub(r"\b(?:three|two|four|five|\d+) things (?:come together|are true|all hold|hold)\s*:", " all of these: ", c)
    c = re.sub(r"\b(?:all|both) of (?:these|the following)(?: conditions| things)?(?: are true| are met| hold| apply)?\s*:", " all of these: ", c)
    c = re.sub(r"\bany (?:one )?of (?:these|the following)(?: conditions)?(?: is met| holds| applies)?\s*:", " any of these: ", c)
    c = re.sub(r",?\s*(?:and )?(?:freeze the account|keep checking the rest|don't check any further rules|do not check any further rules)\b.*$", "", c)
    return c.strip(" ,.")


# ------------------------------------------------------------------ boolean structure
_TOK = re.compile(r"\bit is not the case that\b|\bboth\b|\beither\b|\ball of these:|\bany of these:|,?\s*\band\b|,?\s*\bor\b|,")


def _tokens(c: str):
    out, pos = [], 0
    for m in _TOK.finditer(c):
        chunk = c[pos:m.start()].strip(" ,")
        if chunk:
            out.append(("LEAF", chunk))
        t = m.group(0).strip(" ,")
        kind = {"it is not the case that": "NOT", "both": "BOTH", "either": "EITHER", "all of these:": "ALL",
                "any of these:": "ANY", "and": "AND", "or": "OR", "": "COMMA"}[t]
        out.append((kind, None))
        pos = m.end()
    tail = c[pos:].strip(" ,")
    if tail:
        out.append(("LEAF", tail))
    return out


class _P:
    def __init__(self, toks, leaf):
        self.t, self.i, self.leaf = toks, 0, leaf

    def peek(self):
        return self.t[self.i][0] if self.i < len(self.t) else None

    def take(self):
        self.i += 1
        return self.t[self.i - 1]

    def skip_commas(self):
        while self.peek() == "COMMA":
            self.i += 1

    def unit(self):
        self.skip_commas()
        k = self.peek()
        if k == "NOT":
            self.take()
            return {"not": self.unit()}
        if k == "BOTH":
            self.take()
            a = self.unit()
            self.skip_commas()
            if self.peek() != "AND":
                raise ValueError("both without and")
            self.take()
            return {"all": [a, self.unit()]}
        if k == "EITHER":
            self.take()
            a = self.unit()
            self.skip_commas()
            if self.peek() != "OR":
                raise ValueError("either without or")
            self.take()
            return {"any": [a, self.unit()]}
        if k in ("ALL", "ANY"):
            self.take()
            joiner = "AND" if k == "ALL" else "OR"
            items = [self.unit()]
            while self.peek() in ("COMMA", joiner):
                while self.peek() in ("COMMA", joiner):
                    self.take()
                if self.peek() is None:
                    break
                items.append(self.unit())
            return {"all" if k == "ALL" else "any": items}
        if k == "LEAF":
            # A condition may contain commas ("..., including this one, is 60000 or more"):
            # merge comma fragments until it has its comparison, then absorb trailing
            # modifier fragments that have none of their own.
            text = self.take()[1]
            while not _complete(text) and self._comma_leaf():
                text += ", " + self._eat_comma_leaf()
            while self._comma_leaf() and not _complete(self.t[self.i + 1][1]) \
                    and _MODIFIER.match(self.t[self.i + 1][1]):
                text += ", " + self._eat_comma_leaf()
            return self.leaf(text)
        raise ValueError(f"unexpected {k}")

    def _comma_leaf(self):
        return (self.i + 1 < len(self.t) and self.t[self.i][0] == "COMMA" and self.t[self.i + 1][0] == "LEAF")

    def _eat_comma_leaf(self):
        self.i += 2
        return self.t[self.i - 1][1]

    def expr(self):
        items, joins = [self.unit()], set()
        while self.peek() is not None:
            self.skip_commas()
            k = self.peek()
            if k not in ("AND", "OR"):
                if k is None:
                    break
                joins.add("AND")  # a bare comma list joins with 'and'
            else:
                joins.add(self.take()[0])
            items.append(self.unit())
        if len(items) == 1:
            return items[0]
        if len(joins) != 1:
            raise ValueError("mixed and/or without grouping words")
        return {"all" if joins == {"AND"} else "any": items}


# ------------------------------------------------------------------ leaves
_OPS = re.compile(r"\bISMISSING\b|\bGTE -?\d|\bLTE -?\d|\bat least -?\d|\bno more than -?\d|\b(?:more|greater|higher|less|fewer|lower) than -?\d"
                  r"|\bis (?:none|one) of\b|\bcontains? any\b|\bis not equal to\b|\bsomething other than\b|\bequals?\b|\bis equal to\b"
                  r"|\bnever (?:been )?paid\b|\bconfirmed\b|\b(?:usual|home) (?:city|district)\b|\bsent by\b"
                  r"|\b(?:student|salaried|business|elderly|expat|online|point of sale)\b|\bis qq\d|\bis (?:true|false|null)\b")


_MODIFIER = re.compile(r"\s*(?:including|counting|not counting|not including|excluding|which|meaning|be it|each|made|"
                       r"using|on the same|from the same|with the same|to the same|ignoring case|qq\d|smallamt|bigamt|"
                       r"outpaykinds|this one|the current)\b")


def _complete(s: str) -> bool:
    return bool(_OPS.search(s))
_TYPES = [
    ("outpaykinds", ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")),
    ("outgoing payment", ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")),
    ("xferorcash", ("TRANSFER", "MFS_CASHOUT")),
    ("loginorxfer", ("LOGIN", "TRANSFER")),
    ("cash-out", ("MFS_CASHOUT",)), ("cashout", ("MFS_CASHOUT",)), ("cash out", ("MFS_CASHOUT",)),
    ("card payment", ("CARD_TXN",)), ("bill payment", ("BILL_PAY",)), ("bill", ("BILL_PAY",)),
    ("log in", ("LOGIN",)), ("login", ("LOGIN",)), ("logged in", ("LOGIN",)),
    ("sim", ("SIM_SWAP",)), ("device change", ("DEVICE_CHANGE",)), ("changed device", ("DEVICE_CHANGE",)),
    ("moved the account", ("DEVICE_CHANGE",)), ("new device", ("DEVICE_CHANGE",)),
    ("password", ("PASSWORD_RESET",)), ("reset", ("PASSWORD_RESET",)),
    ("transfer", ("TRANSFER",)),
]
_INC = re.compile(r"including (this|the current)|counting this|this one (also|too|as well)|also counts?|counts? too"
                  r"|this (one|transfer|payment|cash-out|card payment|event) (also )?counts|up to and including|this one included")


def _types(s: str):
    for w, t in _TYPES:
        if w in s:
            return t
    return None


def _key(s: str, types):
    if re.search(r"\b(same|this) card\b", s):
        return "card_id"
    if re.search(r"\b(same|this) device\b", s):
        return "device_id"
    if re.search(r"\b(same|this) payee|\bto (this|the same) (payee|account)|\bpayee account\b", s):
        return "counterparty.account_id"
    if re.search(r"\b(same|this|the) customer\b|\bcustomer's\b|\bthey\b|\btheir\b", s) and "account" not in s:
        return "customer.id"
    if re.search(r"\baccount\b", s):
        return "account_id"
    if re.search(r"\bcustomer\b", s):
        return "customer.id"
    return None


def _feature(s: str):
    win = re.search(r"\b(?:in |within |during |over )?the (?:last |past )?(\d+) minutes? (?:before|up to|including|leading)", s)
    window = int(win.group(1)) if win else None
    types = _types(s)
    if types is None:
        return None
    if re.search(r"\bminutes? (?:since|ago)|\bago\b|\bhow long since\b", s) and window is None:
        kind = "since"
    elif re.search(r"\b(memo|method)\b", s) or (re.search(r"\bnew device\b", s) and "latest" in s):
        kind = "latest"
    elif re.search(r"\bdifferent\b|\bunique\b|\bdistinct\b", s):
        kind = "distinct"
    elif re.search(r"\b(largest|biggest|highest|maximum|max)\b", s):
        kind = "max"
    elif re.search(r"\b(total|sum|combined|altogether|in total|added up)\b", s):
        kind = "sum"
    else:
        kind = "count"
    if kind == "latest" and not re.search(r"\b(latest|last|previous|earlier|most recent|prior|before)\b", s):
        return None  # "the transfer memo" with no recency word is this event's memo, not a feature
    key = _key(s, types)
    inc = bool(_INC.search(re.sub(r"\b(not|without|excluding)\s+(counting|including)\b[^,]*", " ", s)))
    cands = []
    for name, f in FEATURES.items():
        if f.kind != kind or set(f.types) != set(types):
            continue
        if f.window != window:
            continue
        if key and f.key != key:
            continue
        if f.window and f.inc != inc and any(g.inc == inc and g.window == f.window and g.kind == f.kind
                                             and g.types == f.types and g.key == f.key for g in FEATURES.values()):
            continue
        if kind == "distinct":
            fld = {"agent": "agent_id", "account": "account_id", "device": "device_id", "customer": "customer.id",
                   "people": "customer.id", "sender": "account_id"}
            want = [v for k2, v in fld.items() if re.search(rf"\bdifferent {k2}|\b{k2}s? (?:sending|paying)|unique {k2}", s)]
            if want and f.field not in want:
                continue
        if kind == "latest":
            if "memo" in s and f.field != "memo":
                continue
            if "method" in s and f.field != "method":
                continue
        filt = {"f.dev_fail_30m", "f.failed_25m", "f.failed_logins_20m", "f.failed_logins_30m", "f.failed_logins_45m",
                "f.failed_logins_60m", "f.mins_since_fail"}
        if (name in filt) != bool(re.search(r"\bfail", s)) and "LOGIN" in types and name != "f.mins_since_login" \
                and name not in ("f.devices_60m", "f.dev_people_60m", "f.cust_amt_60m"):
            continue
        if name == "f.mins_since_login" and not re.search(r"\bsuccess", s):
            continue
        if name == "f.small_card_10m" and "smallamt" not in s:
            continue
        if name == "f.dev_big_60m" and "bigamt" not in s:
            continue
        if name == "f.out_new_sum_90m" and not re.search(r"never paid|never been paid|new payee", s):
            continue
        cands.append(name)
    if len(cands) > 1:  # filter words said -> the filtered feature; none said -> the plain one
        evid = {"f.small_card_10m": "smallamt", "f.dev_big_60m": "bigamt"}
        filtered = [c for c in cands if c in evid and evid[c] in s]
        plain = [c for c in cands if FEATURES[c].filt is None]
        cands = filtered if len(filtered) == 1 else plain if len(plain) == 1 else cands
    return cands[0] if len(cands) == 1 else None


_EVENT = [
    (r"\bmerchant's country\b|\bmerchant country\b|\bcountry of the merchant\b", "event.merchant.country"),
    (r"\bmerchant's category\b|\bmerchant category\b|\bmerchant sells\b", "event.merchant.category"),
    (r"\bbiller\b|\bkind of bill\b", "event.biller_category"),
    (r"\bremittance came from\b|\bsource country\b", "event.source_country"),
    (r"\bpayee's bank\b|\bbank of the payee\b", "event.counterparty.bank"),
    (r"\bpayee's name\b|\bname of the payee\b", "event.counterparty.name"),
    (r"\bagent\b", "event.agent_id"),
    (r"\blast active\b", "event.customer.last_active_days"),
    (r"\baccount (?:was |has been )?open(?:ed)?\b|\baccount age\b", "event.customer.account_age_days"),
    (r"\bthis (?:card payment|transfer|payment|cash-out|bill payment|transaction|outgoing payment) is\b", "event.amount"),
    (r"\baverage monthly\b", "event.customer.avg_monthly_out"),
    (r"\bage band\b|\baged\b", "event.customer.age_band"),
    (r"\bsegment\b|\b(student|salaried|business|elderly|expat)", "event.customer.segment"),
    (r"\brail\b|\bsent by\b|\bvia (npsb|beftn|rtgs|internal)\b", "event.rail"),
    (r"\bentry mode\b|\bonline\b|\bpoint of sale\b|\bpos\b", "event.entry_mode"),
    (r"\bmemo\b", "event.memo"),
    (r"\bhome (city|geo)\b|\busual city\b", "event.customer.home_geo"),
    (r"\b(geo|made from|made in|place)\b", "event.geo"),
    (r"\bamount\b", "event.amount"),
]

_NUMERIC_EVENT = {"event.amount", "event.customer.account_age_days", "event.customer.last_active_days",
                  "event.customer.avg_monthly_out", "event.ref_seq"}

_ENUMS = {"student": "STUDENT", "salaried": "SALARIED", "business": "BUSINESS", "elderly": "ELDERLY",
          "expat": "EXPAT_FAMILY", "general": "GENERAL", "npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS",
          "internal": "INTERNAL", "online": "ONLINE", "point of sale": "POS", "pos": "POS"}


def _values(s: str, quoted: list[str]):
    out = []
    for m in re.finditer(r"QQ(\d+)|qq(\d+)|(?<![\w.])(-?\d+)(?![\w])|\b(true|false|null)\b", s):
        if m.group(1) or m.group(2):
            out.append(quoted[int(m.group(1) or m.group(2))])
        elif m.group(3):
            out.append(int(m.group(3)))
        else:
            out.append({"true": True, "false": False, "null": None}[m.group(4)])
    return out


def _leaf_factory(quoted):
    def leaf(s: str):
        s = s.strip()
        # literal type phrases: "the number 1", "the string "7000""
        s2 = re.sub(r"\bthe number (-?\d+)", r"\1", s)
        s2 = re.sub(r"\bthe string (qq\d+)", r"\1", s2)

        op, rest = None, s2
        for pat, o in ((r"\bISMISSING\b", "is_missing"), (r"\bGTE (-?\d+)", "gte"), (r"\bLTE (-?\d+)", "lte"),
                       (r"\bat least (-?\d+)", "gte"), (r"\bno more than (-?\d+)", "lte"),
                       (r"\b(?:more|greater|higher) than (-?\d+)", "gt"), (r"\b(?:less|fewer|lower) than (-?\d+)", "lt"),
                       (r"\bis none of\b", "not_in"), (r"\bis one of\b", "in"),
                       (r"\bcontains? any of these, ignoring case\b", "contains_any"),
                       (r"\bis not equal to\b|\bis something other than\b", "neq"),
                       (r"\bequals?\b|\bis equal to\b", "eq")):
            if re.search(pat, s2):
                op = o
                break

        # value
        vals = _values(s2, quoted)
        if op in ("in", "not_in", "contains_any"):
            tail = re.split(r"\bis none of\b|\bis one of\b|ignoring case", s2, maxsplit=1)[-1]
            if re.search(r"empty list", tail):
                value = []
            else:
                value = _values(tail, quoted) or [_ENUMS[w] for w in _ENUMS if re.search(rf"\b{w}\b", tail)]
        elif op in ("gte", "lte", "gt", "lt"):
            m = re.search(r"(?:GTE|LTE|at least|no more than|than) (-?\d+)", s2)
            value = int(m.group(1))
        elif op == "is_missing":
            value = None
        else:
            value = None

        # fact
        fact = None
        if re.search(r"\b(could still spend|still available|available to spend|available balance|balance)\b", s2):
            fact = "account.balance"
        elif re.search(r"\bhour\b", s2):
            fact = "txn.hour"
        elif re.search(r"percent of|percentage of|% of", s2) and "average" in s2:
            fact = "txn.amount_pct_of_monthly_avg"
        elif re.search(r"\bconfirmed\b.*\bfraud", s2):
            if op not in (None, "eq", "neq"):
                raise ValueError("comparison on a boolean fact: leaf boundary is wrong")
            fact, op, value = "counterparty.confirmed_fraud", op or "eq", value if op in ("eq", "neq") and value is not None else True
            if re.search(r"\bnot (been )?confirmed|\bnever (been )?confirmed", s2):
                value = False
        elif re.search(r"\bbeneficiary\b", s2) and re.search(r"\bminutes?\b", s2):
            fact = "counterparty.mins_since_beneficiary_add"
        elif re.search(r"\bfirst paid\b", s2) and re.search(r"\bdays?\b", s2):
            fact = "counterparty.first_seen_days"
        elif re.search(r"\bnever paid\b|\bnever (?:been )?paid before\b|\bnew payee\b", s2) and not re.search(r"\b(total|sum)\b", s2):
            fact, op, value = "counterparty.is_new", "eq", True
        elif re.search(r"\b(usual|home) (city|district|geo|place)\b", s2) and re.search(r"\b(made|from|in)\b", s2) \
                and not re.search(r"\bis QQ|qq\d", s2):
            fact = "txn.geo_is_home"
            if op is None:
                op, value = "eq", not re.search(r"\b(not|other than|outside|away from)\b", s2)
        if fact is None:
            fact = _feature(s2)
        if fact is None:
            for pat, name in _EVENT:
                if re.search(pat, s2):
                    fact = name
                    break
        if fact is None:
            raise ValueError(f"no keyword for: {s!r}")
        if op in ("gte", "lte", "gt", "lt") and fact.startswith("event.") and fact not in _NUMERIC_EVENT:
            raise ValueError(f"numeric comparison on text field {fact}")

        if op is None:
            if fact == "event.customer.segment" or fact in ("event.rail", "event.entry_mode"):
                hit = [v for w, v in _ENUMS.items() if re.search(rf"\b{w}\b", s2)]
                if len(hit) != 1:
                    raise ValueError(f"enum? {s!r}")
                op, value = "eq", hit[0]
            elif fact == "event.customer.age_band":
                m = re.search(r"(\d+)-(\d+)|(\d+)\+|aged (\d+) or more|GTE (\d+)", s2)
                if not m:
                    raise ValueError("age band?")
                value = m.group(0) if (m.group(1) or m.group(3)) else f"{m.group(4) or m.group(5)}+"
                op = "eq"
            elif vals and len(vals) == 1 and re.search(r"\bis\b", s2):
                op, value = "eq", vals[0]
            else:
                raise ValueError(f"no operator in: {s!r}")
        elif op in ("eq", "neq") and value is None:
            if not vals:
                raise ValueError("eq without value")
            value = vals[-1]
        if op == "eq" and fact == "event.customer.segment" and isinstance(value, str) and value.lower() in _ENUMS:
            value = _ENUMS[value.lower()]
        return {"fact": fact, "op": op, "value": value}

    return leaf


# ------------------------------------------------------------------ entry point
def _outcome(low: str):
    from .outcome import read_outcome
    o = read_outcome(low)
    if o["decision"] is None or o["reason"] is None or o["stop"] is None:
        return None
    return {"decision": o["decision"], "reason": o["reason"], "freeze": bool(o["freeze"]) and o["decision"] == "DECLINE"}, o["stop"]


def parse_rule(text: str):
    try:
        low, quoted = _mask(text)
        oc = _outcome(_Q.sub(" ", text))
        if oc is None:
            return None
        cond = _condition_span(low)
        if cond is None:
            return None
        # "..., which is never true" / "which is true for a present memo" only explain; they add no condition
        cond = re.sub(r",?\s*which is (?:never |always )?(?:true|false)\b[^,;]*", " ", cond)
        if re.search(r"empty list of conditions", cond):
            when = {"all": []} if "always true" in cond or "all of" in cond else {"any": []}
        else:
            p = _P(_tokens(cond), _leaf_factory(quoted))
            when = p.expr()
            if p.peek() is not None:
                return None
        rule = {"when": when, "then": oc[0], "stop": oc[1]}
        return rule if _trustworthy(text, rule) else None
    except (ValueError, IndexError, KeyError, AttributeError):
        return None


_NEG_TEXT = re.compile(r"\b(not|isn't|wasn't|other than|none of|missing)\b", re.I)
_NEG_IGNORE = re.compile(r"\b(not counting|not including|no fraud reason|don't check|do not check)\b", re.I)


def _contradictory(c) -> bool:
    """An all-group that requires the same fact to equal two different values can never match."""
    if "all" in c:
        eqs = {}
        for x in c["all"]:
            if "fact" in x and x.get("op") in ("eq", "in"):
                vals = x["value"] if isinstance(x["value"], list) else [x["value"]]
                key = json.dumps(sorted(map(str, vals)))
                if eqs.setdefault(x["fact"], key) != key:
                    return True
        return any(_contradictory(x) for x in c["all"])
    if "any" in c:
        return any(_contradictory(x) for x in c["any"])
    if "not" in c:
        return _contradictory(c["not"])
    return False


def _trustworthy(text: str, rule: dict) -> bool:
    """The parser is a fallback: refuse (None) rather than risk a wrong rule."""
    from .check import normalize_text, sanity_problems, _leaves
    t = normalize_text(text)
    if sanity_problems(t, rule):          # a number, window or quoted value was dropped or invented
        return False
    blob = json.dumps(rule["when"])
    neg_rule = len(re.findall(r'"not"|"op": "neq"|"op": "not_in"|"op": "is_missing"|"value": false', blob))
    neg_text = len(_NEG_TEXT.findall(_NEG_IGNORE.sub(" ", _Q.sub(" ", t))))
    if neg_text > neg_rule:
        return False                      # the text negates more things than the rule does
    leaves = _leaves(rule["when"], [])
    bool_facts = {"counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home", "event.success"}
    if any(isinstance(l.get("value"), bool) and l["fact"] not in bool_facts for l in leaves):
        return False                      # true/false compared with a fact that is not a yes/no fact
    if _contradictory(rule["when"]):
        return False                      # e.g. a list split into "segment in [A]" and "segment eq B"
    # every compared number in the text needs its own numeric leaf (windows and filter amounts excluded)
    plain = _Q.sub(" ", t)
    nums = len(re.findall(r"(?<![\w-])\d+(?![\w-])", plain))
    windows = len(re.findall(r"\b\d+ minutes? (?:before|leading|up to)", plain))
    filters = len(re.findall(r"\b(?:100|10000) taka (?:or less|each)|at least 10000 taka|of 100 taka", plain, re.I))
    num_leaves = sum(1 for l in leaves if isinstance(l.get("value"), (int, float)) and not isinstance(l.get("value"), bool))
    if nums - windows - filters > num_leaves:
        return False
    if any(l["fact"] == "event.memo" for l in leaves) and re.search(
            r"\b(latest|last|previous|earlier|prior)\b[^.;]{0,60}\bmemo|\bmemo\b[^.;]{0,40}\b(latest|last|previous|earlier|prior)\b", t, re.I):
        return False                      # "memo of the latest payment" is a feature, not this event's memo
    return True
