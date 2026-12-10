"""Stateless request validation (Problem Statement §7, §8.4)."""
from __future__ import annotations

from .keywords import EVENT_TYPES
from .util import is_int, parse_date, parse_ts


class Invalid(Exception):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


def _missing():
    raise Invalid(400, "MISSING_FIELD")


def _invalid():
    raise Invalid(400, "INVALID_FIELD")


def _req(obj: dict, key: str):
    if not isinstance(obj, dict) or key not in obj or obj[key] is None:
        _missing()
    return obj[key]


def _str(obj, key):
    v = _req(obj, key)
    if not isinstance(v, str):
        _invalid()
    return v


def _int(obj, key, minimum=None):
    v = _req(obj, key)
    if not is_int(v) or (minimum is not None and v < minimum):
        _invalid()
    return v


def _bool(obj, key):
    v = _req(obj, key)
    if not isinstance(v, bool):
        _invalid()
    return v


def _enum(obj, key, allowed):
    v = _req(obj, key)
    if not isinstance(v, str) or v not in allowed:
        _invalid()
    return v


def _obj(obj, key):
    v = _req(obj, key)
    if not isinstance(v, dict):
        _invalid()
    return v


def _ts(obj, key):
    v = _req(obj, key)
    if parse_ts(v) is None:
        _invalid()
    return v


def _customer(ev):
    c = _obj(ev, "customer")
    _str(c, "id")
    _enum(c, "segment", SEGMENTS)
    _enum(c, "age_band", AGE_BANDS)
    _int(c, "account_age_days", 0)
    _int(c, "last_active_days", 0)
    _int(c, "avg_monthly_out", 0)
    _str(c, "home_geo")


def _memo(ev):
    if ev.get("memo") is not None and not isinstance(ev["memo"], str):
        _invalid()


def _ruleset(rs):
    if not isinstance(rs, dict):
        _invalid()
    _str(rs, "version")
    d = _obj(rs, "default")
    _enum(d, "decision", {"APPROVE", "HOLD", "DECLINE"})
    _str(d, "reason")
    rules = _req(rs, "rules")
    if not isinstance(rules, list):
        _invalid()
    for r in rules:
        if not isinstance(r, dict):
            _invalid()
        _str(r, "id")
        _int(r, "priority")
        _bool(r, "enabled")
        _str(r, "text")


def validate_envelope(ev) -> None:
    if not isinstance(ev, dict):
        raise Invalid(400, "MALFORMED_JSON")
    _str(ev, "session_id")
    _int(ev, "seq", 1)
    t = _req(ev, "type")
    if not isinstance(t, str):
        _invalid()
    _ts(ev, "ts")
    _ts(ev, "received_at")
    if t not in EVENT_TYPES:
        raise Invalid(400, "UNKNOWN_TYPE")


def validate_body(ev: dict) -> None:
    t = ev["type"]
    if t == "SESSION_START":
        cfg = _obj(ev, "config")
        _ts(cfg, "night_start")
        _ts(cfg, "night_end")
        _int(cfg, "hold_capacity_per_hour", 0)
        _int(cfg, "gap_timeout_ms", 0)
        accts = _req(cfg, "accounts")
        if not isinstance(accts, list):
            _invalid()
        for a in accts:
            if not isinstance(a, dict):
                _invalid()
            _str(a, "account_id")
            _str(a, "customer_id")
            _int(a, "balance")
        _ruleset(_req(cfg, "rules"))
    elif t == "RULES_UPDATE":
        _ruleset(_req(ev, "rules"))
    elif t == "SESSION_END":
        pass
    elif t == "ANALYST_VERDICT":
        _int(ev, "ref_seq", 1)  # seqs start at 1; anything lower is an impossible value
        _enum(ev, "verdict", VERDICTS)
    elif t == "BENEFICIARY_ADD":
        _customer(ev)
        b = _obj(ev, "beneficiary")
        _str(b, "account_id")
        _str(b, "bank")
        _str(b, "name")
    elif t == "SIM_SWAP":
        _customer(ev)
    elif t == "LOGIN":
        _customer(ev)
        _str(ev, "device_id")
        _str(ev, "geo")
        _bool(ev, "success")
    elif t == "DEVICE_CHANGE":
        _customer(ev)
        _str(ev, "old_device_id")
        _str(ev, "new_device_id")
    elif t == "PASSWORD_RESET":
        _customer(ev)
        _str(ev, "device_id")
        _str(ev, "method")
    else:  # money events
        _customer(ev)
        _str(ev, "account_id")
        _int(ev, "amount", 1)
        if t == "BILL_PAY":
            _str(ev, "biller_category")
        elif t == "CARD_TXN":
            _str(ev, "card_id")
            m = _obj(ev, "merchant")
            _str(m, "id")
            _str(m, "category")
            _str(m, "country")
            _enum(ev, "entry_mode", ENTRY_MODES)
        elif t == "MFS_CASHOUT":
            _str(ev, "agent_id")
            _str(ev, "geo")
            _memo(ev)
        elif t == "REMITTANCE_IN":
            _str(ev, "source_country")
        elif t == "SALARY_CREDIT":
            _str(ev, "source")
        elif t == "TRANSFER":
            _enum(ev, "rail", RAILS)
            _str(ev, "device_id")
            _str(ev, "geo")
            cp = _obj(ev, "counterparty")
            _str(cp, "account_id")
            _str(cp, "bank")
            _str(cp, "name")
            if "first_seen" not in cp:
                _missing()
            fs = cp["first_seen"]
            if fs is not None and parse_date(fs) is None:  # format AND a real calendar date
                _invalid()
            _memo(ev)


def validate_accounts(ev: dict, accounts: dict) -> None:
    t = ev["type"]
    if t in ("SALARY_CREDIT", "REMITTANCE_IN", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
        if ev["account_id"] not in accounts:
            raise Invalid(400, "UNKNOWN_ACCOUNT")
        if t == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in accounts:
            raise Invalid(400, "UNKNOWN_ACCOUNT")
