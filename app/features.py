"""Facts: event fields, built-in facts and history features (Rule Language §1.5-1.6)."""
from __future__ import annotations

from .keywords import BUILTIN_FACTS, FEATURES, MONEY_OUT, Feature
from .util import MISSING, dhaka_date, dhaka_hour, get_path, is_int, jtype, parse_date, same


class Hist:
    """One processed, valid, non-duplicate event of the night."""
    __slots__ = ("seq", "t", "ev")

    def __init__(self, seq: int, t: int, ev: dict):
        self.seq, self.t, self.ev = seq, t, ev


def _qualifies(spec: Feature, e: dict, key_value) -> bool:
    if e.get("type") not in spec.types:
        return False
    if not same(get_path(e, spec.key), key_value):
        return False
    return spec.filt is None or bool(spec.filt(e))


def compute_feature(spec: Feature, ev: dict, t: int, history: list[Hist]):
    key_value = get_path(ev, spec.key)
    if key_value is MISSING:
        return MISSING

    if spec.kind in ("latest", "since"):
        for h in reversed(history):
            if _qualifies(spec, h.ev, key_value):
                if spec.kind == "since":
                    return (t - h.t) // 60
                return get_path(h.ev, spec.field)
        return MISSING

    lo = t - spec.window * 60
    picked = [h.ev for h in history if lo <= h.t <= t and _qualifies(spec, h.ev, key_value)]
    if spec.inc and _qualifies(spec, ev, key_value):
        picked.append(ev)

    if spec.kind == "count":
        return len(picked)
    if spec.kind == "sum":
        return sum(e["amount"] for e in picked if is_int(e.get("amount")))
    if spec.kind == "max":
        amounts = [e["amount"] for e in picked if is_int(e.get("amount"))]
        return max(amounts) if amounts else MISSING
    if spec.kind == "distinct":
        vals = set()
        for e in picked:
            v = get_path(e, spec.field)
            if v is not MISSING:
                vals.add((jtype(v), v if not isinstance(v, (list, dict)) else repr(v)))
        return len(vals)
    raise ValueError(spec.kind)


class FactContext:
    """Everything a rule may read for one money-out event, computed lazily and memoised."""

    def __init__(self, ev: dict, t: int, history: list[Hist], available: int,
                 fraud_payees: set, beneficiary_adds: list[Hist]):
        self.ev, self.t, self.history = ev, t, history
        self.available = available
        self.fraud_payees = fraud_payees
        self.beneficiary_adds = beneficiary_adds
        self._memo: dict = {}

    def get(self, name: str):
        if name in self._memo:
            return self._memo[name]
        v = self._compute(name)
        self._memo[name] = v
        return v

    def _compute(self, name: str):
        ev = self.ev
        if name.startswith("event."):
            return get_path(ev, name[6:])
        if name in FEATURES:
            return compute_feature(FEATURES[name], ev, self.t, self.history)
        if name not in BUILTIN_FACTS:
            return MISSING  # anything the table does not define reads as missing

        etype = ev.get("type")
        if name.startswith("counterparty.") and etype != "TRANSFER":
            return MISSING
        if etype not in MONEY_OUT:
            return MISSING

        if name == "account.balance":
            return self.available
        if name == "txn.hour":
            return dhaka_hour(ev["ts"])
        if name == "txn.geo_is_home":
            geo = get_path(ev, "geo")
            if geo is MISSING:
                return MISSING
            home = get_path(ev, "customer.home_geo")
            return same(geo, home)
        if name == "txn.amount_pct_of_monthly_avg":
            avg = get_path(ev, "customer.avg_monthly_out")
            avg = avg if is_int(avg) else 0
            return (ev["amount"] * 100) // max(1, avg)
        if name == "counterparty.is_new":
            return get_path(ev, "counterparty.first_seen") is MISSING
        if name == "counterparty.first_seen_days":
            d = parse_date(get_path(ev, "counterparty.first_seen"))
            if d is None:
                return MISSING
            return (dhaka_date(ev["ts"]) - d).days
        if name == "counterparty.confirmed_fraud":
            return get_path(ev, "counterparty.account_id") in self.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cp = get_path(ev, "counterparty.account_id")
            cust = get_path(ev, "customer.id")
            for h in reversed(self.beneficiary_adds):
                if same(get_path(h.ev, "beneficiary.account_id"), cp) and same(get_path(h.ev, "customer.id"), cust):
                    return (self.t - h.t) // 60
            return MISSING
        return MISSING
