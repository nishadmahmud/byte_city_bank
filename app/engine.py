"""Rule evaluation (Rule Language §1.2-1.4)."""
from __future__ import annotations

import os
import unicodedata

from .keywords import ECHOED
from .util import MISSING, is_int, jtype, same

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}

# How several matching (non-stop) rules combine is not stated in the PDFs. These switches
# make it a config change on Render, not a code change, once the organisers confirm.
AGGREGATION = os.environ.get("NW_AGGREGATION", "severity")  # severity | first | last
REASONS_FROM = os.environ.get("NW_REASONS_FROM", "decisive")  # decisive (organisers, 10 Dec) | matched
KEEP_NONE = os.environ.get("NW_KEEP_NONE_REASON", "0") == "1"


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(v, op: str, val) -> bool:
    if op == "is_missing":
        return v is MISSING or v is None
    if v is MISSING or v is None:
        return False
    if op == "eq":
        return same(v, val)
    if op == "neq":
        return jtype(v) == jtype(val) and v != val
    if op in ("gt", "gte", "lt", "lte"):
        if not (is_int(v) and is_int(val)):
            return False
        return {"gt": v > val, "gte": v >= val, "lt": v < val, "lte": v <= val}[op]
    if op in ("in", "not_in"):
        if not isinstance(val, list):
            return False
        hit = any(same(v, e) for e in val)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(v, str) or not isinstance(val, list):
            return False
        nv = _norm(v)
        return any(isinstance(e, str) and _norm(e) in nv for e in val)
    return False


def eval_cond(c: dict, get) -> bool:
    if "all" in c:
        return all(eval_cond(x, get) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, get) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], get)
    return eval_leaf(get(c["fact"]), c["op"], c.get("value"))


def facts_read(c: dict, out: list) -> list:
    """Keywords a condition reads, in first-seen order."""
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any", [])):
            facts_read(x, out)
    elif "not" in c:
        facts_read(c["not"], out)
    elif c.get("fact") not in out:
        out.append(c.get("fact"))
    return out


def evaluate(ruleset: dict, get) -> dict:
    """ruleset = {"default": {...}, "rules": [compiled rules sorted, enabled only]}."""
    matched = []
    for r in ruleset["rules"]:
        if eval_cond(r["when"], get):
            matched.append(r)
            if r["stop"]:
                break

    if matched:
        if AGGREGATION == "first":  # first matching rule decides
            decision = matched[0]["then"]["decision"]
        elif AGGREGATION == "last":  # last matching rule decides
            decision = matched[-1]["then"]["decision"]
        else:  # "severity": DECLINE > HOLD > APPROVE
            decision = max((r["then"]["decision"] for r in matched), key=SEVERITY.__getitem__)
        reasons = []
        for r in matched:
            if REASONS_FROM == "decisive" and r["then"]["decision"] != decision:
                continue
            rc = r["then"]["reason"]
            if (rc != "NONE" or KEEP_NONE) and rc not in reasons:
                reasons.append(rc)
        reasons = reasons or ["NONE"]
        freeze = decision == "DECLINE" and any(
            r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched)
    else:
        decision = ruleset["default"]["decision"]
        reasons = [ruleset["default"].get("reason") or "NONE"]
        freeze = False

    facts = {}
    for r in ruleset["rules"]:
        for name in facts_read(r["when"], []):
            if name in ECHOED and name not in facts:
                v = get(name)
                facts[name] = None if v is MISSING else v

    return {
        "decision": decision,
        "reason_codes": reasons,
        "matched_rules": [r["id"] for r in matched],
        "freeze": freeze,
        "facts": facts,
    }
