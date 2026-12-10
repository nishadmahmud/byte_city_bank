"""Validate a compiled rule and sanity-check it against its source text."""
from __future__ import annotations

import json
import re

from ..keywords import ALL_KEYWORDS, DECISIONS, OPERATORS, REASONS, UNDEFINED
from ..util import is_int

_KW = frozenset(ALL_KEYWORDS) | {UNDEFINED}
_SCALAR = (str, int, bool, type(None))


class Bad(Exception):
    pass


def _cond(c, depth: int) -> None:
    if depth > 8:
        raise Bad("nesting too deep")
    if not isinstance(c, dict):
        raise Bad("condition is not an object")
    if "all" in c or "any" in c:
        kids = c.get("all", c.get("any"))
        if not isinstance(kids, list):
            raise Bad("all/any needs a list")
        for k in kids:
            _cond(k, depth + 1)
        return
    if "not" in c:
        _cond(c["not"], depth + 1)
        return
    fact, op, val = c.get("fact"), c.get("op"), c.get("value")
    if val == "__undefined__" or (isinstance(val, list) and "__undefined__" in val):
        raise Bad("'__undefined__' is a fact, never a value")
    if fact not in _KW:
        raise Bad(f"unknown keyword {fact!r}")
    if op not in OPERATORS:
        raise Bad(f"unknown operator {op!r}")
    if op in ("gt", "gte", "lt", "lte") and not is_int(val):
        raise Bad(f"{op} needs an integer, got {val!r}")
    if op in ("in", "not_in", "contains_any"):
        if not isinstance(val, list) or not all(isinstance(e, _SCALAR) for e in val):
            raise Bad(f"{op} needs a list of scalars")
        if op == "contains_any" and not all(isinstance(e, str) for e in val):
            raise Bad("contains_any needs strings")
    if op in ("eq", "neq") and not isinstance(val, _SCALAR):
        raise Bad(f"{op} needs a scalar")


def validate_rule(r: dict) -> None:
    _cond(r.get("when"), 1)
    then = r.get("then") or {}
    if then.get("decision") not in DECISIONS:
        raise Bad("bad decision")
    if then.get("reason") not in REASONS:
        raise Bad("bad reason")
    if not isinstance(then.get("freeze"), bool) or not isinstance(r.get("stop"), bool):
        raise Bad("freeze/stop must be booleans")
    if then["freeze"] and then["decision"] != "DECLINE":
        raise Bad("freeze only on DECLINE")


# ------------------------------------------------------------------ sanity
_QUOTED = re.compile(r"\"([^\"]*)\"|“([^”]*)”")
_NUM = re.compile(r"(?<![\w.])-?\d+(?![\w.]*[A-Za-z_])")


_WINDOW = re.compile(r"_(\d+)m(?:_inc)?$")
# Numbers that are part of a feature's own meaning, so the text says them without a value.
_IMPLICIT = {"f.dev_big_60m": {10000}, "f.small_card_10m": {100}}


def _facts(c, out: list):
    if "all" in c or "any" in c:
        for k in c.get("all", c.get("any", [])):
            _facts(k, out)
    elif "not" in c:
        _facts(c["not"], out)
    else:
        out.append(c.get("fact"))
    return out


def _leaves(c, out: list):
    if "all" in c or "any" in c:
        for k in c.get("all", c.get("any", [])):
            _leaves(k, out)
    elif "not" in c:
        _leaves(c["not"], out)
    else:
        out.append(c)
    return out


def _enum_fields():
    from ..keywords import EVENT_TYPES
    return {"event.type": set(EVENT_TYPES), "event.rail": {"NPSB", "BEFTN", "RTGS", "INTERNAL"},
            "event.entry_mode": {"ONLINE", "POS"}, "event.verdict": {"FRAUD", "LEGIT"},
            "event.customer.segment": {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"},
            "event.customer.age_band": {"18-25", "26-35", "36-45", "46-59", "60+"}}


_ENUM_FIELDS = _enum_fields()


def _values(c, nums: list, strs: list):
    if "all" in c or "any" in c:
        for k in c.get("all", c.get("any", [])):
            _values(k, nums, strs)
    elif "not" in c:
        _values(c["not"], nums, strs)
    else:
        vals = c.get("value") if isinstance(c.get("value"), list) else [c.get("value")]
        for v in vals:
            if is_int(v):
                nums.append(v)
            elif isinstance(v, str):
                strs.append(v)


def sanity_problems(text: str, rule: dict) -> list[str]:
    """Cheap cross-checks: every number in the AST appears in the text, and every
    quoted string in the text appears in the AST."""
    nums, strs = [], []
    _values(rule["when"], nums, strs)
    unquoted = _QUOTED.sub(" ", text)
    text_nums = {int(n) for n in _NUM.findall(unquoted)}
    quoted = [a or b for a, b in _QUOTED.findall(text)]
    problems = [f"number {n} not in text" for n in nums if n not in text_nums and n not in {int(x) for x in _NUM.findall(text)}]
    problems += [f"quoted {q!r} not used" for q in quoted if q not in strs]
    problems += [f"string {s!r} is neither quoted in the text nor a code value" for s in strs
                 if s not in quoted and not re.fullmatch(r"[A-Z0-9_+\-]+", s)]
    for leaf in _leaves(rule["when"], []):
        allowed = _ENUM_FIELDS.get(leaf.get("fact"))
        vals = leaf.get("value") if isinstance(leaf.get("value"), list) else [leaf.get("value")]
        if allowed and leaf.get("op") in ("eq", "neq", "in", "not_in"):
            problems += [f"{leaf['fact']} has no value {v!r}; allowed: {sorted(allowed)}" for v in vals
                         if isinstance(v, str) and v not in allowed and v not in quoted]

    facts = _facts(rule["when"], [])
    windows, implicit = set(), set()
    for f in facts:
        m = _WINDOW.search(f or "")
        if m:
            windows.add(int(m.group(1)))
            if int(m.group(1)) not in text_nums:
                problems.append(f"{f} is a {m.group(1)}-minute feature but the text never says {m.group(1)}")
        implicit |= _IMPLICIT.get(f, set())
    in_strings = {int(n) for s in strs for n in re.findall(r"\d+", s)}
    used = set(nums) | windows | implicit | in_strings
    problems += [f"the text's number {n} is not used anywhere in the rule" for n in sorted(text_nums - used)]
    return problems


def canon(c):
    """Order-insensitive form of a condition (all/any children and list values sorted)."""
    if isinstance(c, dict) and ("all" in c or "any" in c):
        k = "all" if "all" in c else "any"
        return {k: sorted((canon(x) for x in c[k]), key=lambda x: json.dumps(x, sort_keys=True))}
    if isinstance(c, dict) and "not" in c:
        return {"not": canon(c["not"])}
    if isinstance(c, dict) and isinstance(c.get("value"), list) and c.get("op") in ("in", "not_in", "contains_any"):
        return dict(c, value=sorted(c["value"], key=lambda v: (type(v).__name__, str(v))))
    return c


def same_rule(a, b) -> bool:
    return (isinstance(a, dict) and isinstance(b, dict) and canon(a["when"]) == canon(b["when"])
            and a["then"] == b["then"] and a["stop"] == b["stop"])


# ------------------------------------------------------------------ repair
_INC = re.compile(r"including (this|the current)|includ\w* (this|the current) (one|event|transfer|payment|cash-out)"
                  r"|counting this|this one (also|too|as well)|also counts?|counts? (this one )?too"
                  r"|this (one|transfer|payment|cash-out|card payment|event) (also )?counts|up to and including"
                  r"|this one included|along with this one|together with this one", re.I)


def _sibling_key(f):
    return (f.kind, f.types, f.key, f.field, f.filt.__code__.co_code if f.filt else None)


def repair_rule(text: str, rule: dict) -> dict:
    """Deterministic fixes for the model's commonest slip: right kind of feature, wrong
    window or wrong 'current event counts' flag. A swap happens only when exactly one
    sibling (same kind, events, key, value and filter) matches what the text says."""
    from ..keywords import FEATURES

    plain = _QUOTED.sub(" ", text)
    nums = {int(n) for n in _NUM.findall(plain)}

    stripped = re.sub(r"\b(not|without|excluding)\s+(counting|including)\b[^,.;]*|n't count\w*[^,.;]*", " ",
                      plain, flags=re.I)
    any_inc = bool(_INC.search(stripped))
    n_windowed = sum(1 for f in _facts(rule["when"], []) if f in FEATURES and FEATURES[f].window)

    def wanted_inc():
        """True/False when the text settles it for this leaf, None when it can't be told."""
        if not any_inc:
            return False  # nothing says this event counts
        return True if n_windowed == 1 else None

    def fix(c):
        if "all" in c or "any" in c:
            k = "all" if "all" in c else "any"
            return {k: [fix(x) for x in c[k]]}
        if "not" in c:
            return {"not": fix(c["not"])}
        name = c.get("fact")
        f = FEATURES.get(name)
        if f is None or not f.window:
            return c
        sibs = {n: g for n, g in FEATURES.items() if g.window and _sibling_key(g) == _sibling_key(f)}
        if f.window not in nums:  # wrong window: same inc flag, a window the text does say
            cands = [n for n, g in sibs.items() if g.window in nums and g.inc == f.inc]
            return dict(c, fact=cands[0]) if len(cands) == 1 else c
        twins = [n for n, g in sibs.items() if g.window == f.window and g.inc != f.inc]
        if twins and len(twins) == 1:  # right window: check 'current event counts' locally
            inc = wanted_inc()
            if inc is not None and inc != f.inc:
                return dict(c, fact=twins[0])
        return c

    return dict(rule, when=_null_vs_missing(text, _exact_quotes(text, fix(rule["when"]))))


def _null_vs_missing(text: str, cond):
    """is_missing is only ever said as "is missing or null". When the unquoted text never says that,
    an is_missing leaf is a misread: either a quoted value that merely reads like the operator
    (memo equals "is missing or null") or a plain comparison with null (memo equals null)."""
    plain = _QUOTED.sub(" ", text)
    if re.search(r"\bmissing\b", plain, re.I):
        return cond
    quoted = [a or b for a, b in _QUOTED.findall(text)]
    used = set()

    def collect(c):
        if "all" in c or "any" in c:
            for x in c.get("all", c.get("any", [])):
                collect(x)
        elif "not" in c:
            collect(c["not"])
        else:
            v = c.get("value")
            used.update(v if isinstance(v, list) else [v])
    collect(cond)
    unused = [q for q in quoted if q not in used]
    says_null = re.search(r"\b(equals?|is equal to|is)\s+null\b", plain, re.I)
    says_not_null = re.search(r"\b(is not equal to|is something other than)\s+null\b", plain, re.I)

    def walk(c):
        if "all" in c or "any" in c:
            k = "all" if "all" in c else "any"
            return {k: [walk(x) for x in c[k]]}
        if "not" in c:
            return {"not": walk(c["not"])}
        if c.get("op") != "is_missing":
            return c
        if len(unused) == 1 and re.search(r"missing", unused[0], re.I):
            return dict(c, op="eq", value=unused[0])
        if says_not_null:
            return dict(c, op="neq", value=None)
        if says_null:
            return dict(c, op="eq", value=None)
        return c

    return walk(cond)


def _exact_quotes(text: str, cond):
    """Quoted values are exact (case, spacing, Bangla kept). If the model 'corrected' one, e.g. "elderly"
    -> "ELDERLY", put back the text's own spelling: a quoted value that matches nothing is intended."""
    quoted = [a or b for a, b in _QUOTED.findall(text)]

    def exact(v):
        if not isinstance(v, str) or v in quoted:
            return v
        hits = [q for q in quoted if q.casefold().strip() == v.casefold().strip()]
        return hits[0] if len(set(hits)) == 1 else v

    def walk(c):
        if "all" in c or "any" in c:
            k = "all" if "all" in c else "any"
            return {k: [walk(x) for x in c[k]]}
        if "not" in c:
            return {"not": walk(c["not"])}
        v = c.get("value")
        return dict(c, value=[exact(x) for x in v] if isinstance(v, list) else exact(v))

    return walk(cond)


_THOUSANDS = re.compile(r"(?<![\d,])(\d{1,3})((?:,\d{3})+)(?![\d,])")


def normalize_text(text: str) -> str:
    """'39,936' -> '39936' (the desk shouldn't use separators, but never be thrown by one)."""
    return _THOUSANDS.sub(lambda m: m.group(1) + m.group(2).replace(",", ""), text)
