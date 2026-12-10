"""Deterministic reading of a rule's outcome (decision, reason, freeze, stop).

The desk always uses fixed outcome words (Rule Language §1.7), so plain
pattern matching is reliable here. Returns None for any part it cannot pin
down unambiguously; the LLM's answer is used for that part instead.
"""
from __future__ import annotations

import re

_QUOTED = re.compile(r"\"[^\"]*\"|“[^”]*”")

_DECISION = {
    "APPROVE": re.compile(r"\bapprov\w*"),
    "HOLD": re.compile(r"\bhold(s|ing)?\b"),
    "DECLINE": re.compile(r"\bdeclin\w*"),
}
_REASON = {
    "ACCOUNT_TAKEOVER": re.compile(r"\baccount takeover\b"),
    "MULE_ACTIVITY": re.compile(r"\bmule activity\b"),
    "SOCIAL_ENGINEERING_SCAM": re.compile(r"\bsocial engineering scam\b"),
    "CARD_TESTING": re.compile(r"\bcard testing\b"),
    "DORMANT_REACTIVATION": re.compile(r"\bdormant reactivation\b"),
    "NONE": re.compile(r"\bno fraud reason\b"),
}
_FREEZE = re.compile(r"\bfreez\w*\b|\bfroze\w*\b")
_STOP = re.compile(r"(do not|don't|don’t|never|not)\s+check\w*\s+any\s+further\s+rules?|no further rules?")
_CONTINUE = re.compile(r"keep\w*\s+checking\s+the\s+rest|check\w*\s+the\s+rest")


def read_outcome(text: str) -> dict:
    t = _QUOTED.sub(" ", text).lower()
    out: dict = {"decision": None, "reason": None, "freeze": None, "stop": None}

    hits = [d for d, rx in _DECISION.items() if rx.search(t)]
    if len(hits) == 1:
        out["decision"] = hits[0]

    hits = [r for r, rx in _REASON.items() if rx.search(t)]
    if len(hits) == 1:
        out["reason"] = hits[0]

    out["freeze"] = bool(_FREEZE.search(t))

    stop, cont = bool(_STOP.search(t)), bool(_CONTINUE.search(t))
    if stop != cont:
        out["stop"] = stop
    return out
