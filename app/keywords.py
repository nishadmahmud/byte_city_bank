"""The keyword table (Rule Language §2) as data.

Every feature is one row of FEATURES: a generic spec the feature engine runs.
DESCRIPTIONS feeds the compiler prompt, so wording here matters.
"""
from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Callable

from .util import MISSING, get_path, is_int

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
OUT4_WORDS = "transfers, MFS cash-outs, card payments or bill payments (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY)"

EVENT_TYPES = (
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
)
MONEY_IN = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_OUT = OUT4
MONEY = MONEY_IN + MONEY_OUT

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = (
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
)
OPERATORS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")
UNDEFINED = "__undefined__"

# ---------------------------------------------------------------- event fields
EVENT_FIELDS: dict[str, str] = {
    "event.type": "The event type (LOGIN, TRANSFER, ...).",
    "event.amount": "The amount in whole Taka (money events).",
    "event.account_id": "The customer's own account at the bank (money events).",
    "event.customer.id": "The customer.",
    "event.customer.segment": "Customer segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL.",
    "event.customer.age_band": "Customer age band: 18-25, 26-35, 36-45, 46-59 or 60+.",
    "event.customer.account_age_days": "Days since the customer's account was opened.",
    "event.customer.last_active_days": "Days since the customer was last active before tonight.",
    "event.customer.avg_monthly_out": "The customer's average monthly outgoing amount in Taka.",
    "event.customer.home_geo": "The customer's usual city or district.",
    "event.geo": "Where this event was made (transfer, MFS cash-out, login).",
    "event.device_id": "The device used (transfer, login, password reset).",
    "event.rail": "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL.",
    "event.memo": "Free text the customer wrote on a transfer or MFS cash-out; may be absent or null.",
    "event.counterparty.account_id": "The payee's account (transfer).",
    "event.counterparty.bank": "The payee's bank (transfer).",
    "event.counterparty.name": "The payee's name (transfer).",
    "event.counterparty.first_seen": "The date this customer first paid this payee, or null if never (transfer).",
    "event.agent_id": "The MFS agent who paid the cash out.",
    "event.card_id": "The card used (card payment).",
    "event.merchant.id": "The merchant (card payment).",
    "event.merchant.category": "What the merchant sells, e.g. GROCERY (card payment).",
    "event.merchant.country": "The merchant's country, e.g. BD (card payment).",
    "event.entry_mode": "How the card was used: ONLINE or POS.",
    "event.biller_category": "What kind of bill, e.g. ELECTRICITY (bill payment).",
    "event.source": "Who paid the salary (salary credit).",
    "event.source_country": "Where the remittance came from (incoming remittance).",
    "event.success": "Whether the login worked (login).",
    "event.old_device_id": "The device before the change (device change).",
    "event.new_device_id": "The device after the change (device change).",
    "event.method": "How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset).",
    "event.beneficiary.account_id": "The account saved as a payee (beneficiary add).",
    "event.beneficiary.bank": "The saved payee's bank (beneficiary add).",
    "event.beneficiary.name": "The saved payee's name (beneficiary add).",
    "event.ref_seq": "The seq of the earlier event the verdict is about (analyst verdict).",
    "event.verdict": "FRAUD or LEGIT (analyst verdict).",
}

# ---------------------------------------------------------------- built-in facts
BUILTIN_FACTS: dict[str, str] = {
    "account.balance": "What the customer could still spend from account_id just before this event (available balance). Money-out events only.",
    "txn.hour": "The hour a clock in Dhaka showed when the event happened, 0-23. Money-out events only.",
    "txn.geo_is_home": "Whether geo is exactly customer.home_geo (the event was made in the customer's home city). Money-out events that carry a geo.",
    "txn.amount_pct_of_monthly_avg": "floor(amount x 100 / max(1, avg_monthly_out)): the amount as a whole percentage of the customer's average monthly outgoing. Money-out events only.",
    "counterparty.is_new": "Whether this is a transfer to a payee this customer has never paid before (first_seen is null). Transfers only.",
    "counterparty.first_seen_days": "How many days ago (Dhaka calendar) the customer first paid this payee. Missing if never. Transfers only.",
    "counterparty.confirmed_fraud": "Whether the bank's analysts have confirmed this payee as a fraudster (a FRAUD verdict on an earlier transfer to it). Transfers only.",
    "counterparty.mins_since_beneficiary_add": "Full minutes since this customer last added this payee as a beneficiary. Missing if never. Transfers only.",
}


# ---------------------------------------------------------------- features
def _success_false(e) -> bool:
    return e.get("success") is False


def _amount_gte_10000(e) -> bool:
    a = e.get("amount")
    return is_int(a) and a >= 10000


def _amount_lte_100(e) -> bool:
    a = e.get("amount")
    return is_int(a) and a <= 100


def _first_seen_missing(e) -> bool:
    return get_path(e, "counterparty.first_seen") is MISSING


@dataclass(frozen=True)
class Feature:
    kind: str  # count | sum | max | distinct | latest | since
    types: tuple
    key: str  # dotted path shared with the current event
    window: int | None = None  # minutes, None for latest/since
    inc: bool = False  # the current event also counts if it qualifies
    field: str | None = None  # distinct / latest: which value
    filt: Callable | None = dc_field(default=None, compare=False)
    desc: str = ""


def _win(n):
    return f"whose time is in the {n} minutes before this event (both ends included)"


def _cur(inc):
    return "The current event ALSO counts if it qualifies." if inc else "The current event does NOT count."


FEATURES: dict[str, Feature] = {}


def _add(name, f: Feature):
    FEATURES[name] = f


_add("f.agents_90m", Feature("distinct", ("MFS_CASHOUT",), "account_id", 90, True, "agent_id",
     desc=f"Number of different MFS agents (agent_id) among earlier MFS cash-outs of the same account, {_win(90)}. {_cur(True)} 0 if none."))
_add("f.bills_20m", Feature("count", ("BILL_PAY",), "account_id", 20,
     desc=f"Number of earlier bill payments of the same account, {_win(20)}. {_cur(False)} 0 if none."))
_add("f.card_30m", Feature("count", ("CARD_TXN",), "card_id", 30,
     desc=f"Number of earlier card payments of the same card, {_win(30)}. {_cur(False)} 0 if none."))
_add("f.card_cnt_5m", Feature("count", ("CARD_TXN",), "card_id", 5,
     desc=f"Number of earlier card payments of the same card, {_win(5)}. {_cur(False)} 0 if none."))
_add("f.card_count_10m", Feature("count", ("CARD_TXN",), "card_id", 10,
     desc=f"Number of earlier card payments of the same card, {_win(10)}. {_cur(False)} 0 if none."))
_add("f.card_max_120m", Feature("max", ("CARD_TXN",), "card_id", 120, True,
     desc=f"Largest amount among earlier card payments of the same card, {_win(120)}. {_cur(True)} Missing if none."))
_add("f.card_max_30m", Feature("max", ("CARD_TXN",), "card_id", 30,
     desc=f"Largest amount among earlier card payments of the same card, {_win(30)}. {_cur(False)} Missing if none."))
_add("f.card_txn_15m", Feature("count", ("CARD_TXN",), "card_id", 15,
     desc=f"Number of earlier card payments of the same card, {_win(15)}. {_cur(False)} 0 if none."))
_add("f.cash_count_60m", Feature("count", ("MFS_CASHOUT",), "customer.id", 60,
     desc=f"Number of earlier MFS cash-outs of the same CUSTOMER, {_win(60)}. {_cur(False)} 0 if none."))
_add("f.cash_max_45m", Feature("max", ("MFS_CASHOUT",), "account_id", 45,
     desc=f"Largest amount among earlier MFS cash-outs of the same account, {_win(45)}. {_cur(False)} Missing if none."))
_add("f.cashouts_10m", Feature("count", ("MFS_CASHOUT",), "account_id", 10,
     desc=f"Number of earlier MFS cash-outs of the same ACCOUNT, {_win(10)}. {_cur(False)} 0 if none."))
_add("f.cp_senders_30m", Feature("distinct", ("TRANSFER",), "counterparty.account_id", 30, True, "account_id",
     desc=f"Number of different sending accounts among earlier transfers to the same payee account, {_win(30)}. {_cur(True)} 0 if none."))
_add("f.cust_amt_60m", Feature("sum", ("TRANSFER", "LOGIN"), "customer.id", 60,
     desc=f"Sum of amount over earlier transfers or logins of the same customer (events without amount skipped), {_win(60)}. {_cur(False)} 0 if none."))
_add("f.dev_big_60m", Feature("count", ("TRANSFER", "MFS_CASHOUT"), "device_id", 60, filt=_amount_gte_10000,
     desc=f"Number of earlier transfers or MFS cash-outs from the same device whose amount is at least 10000, {_win(60)}. {_cur(False)} 0 if none."))
_add("f.dev_fail_30m", Feature("count", ("LOGIN",), "device_id", 30, filt=_success_false,
     desc=f"Number of earlier FAILED logins from the same DEVICE, {_win(30)}. {_cur(False)} 0 if none."))
_add("f.dev_people_60m", Feature("distinct", ("LOGIN", "TRANSFER"), "device_id", 60, False, "customer.id",
     desc=f"Number of different customers among earlier logins or transfers from the same device, {_win(60)}. {_cur(False)} 0 if none."))
_add("f.devices_60m", Feature("distinct", ("LOGIN",), "customer.id", 60, False, "device_id",
     desc=f"Number of different devices among earlier logins of the same customer, {_win(60)}. {_cur(False)} 0 if none."))
_add("f.failed_25m", Feature("count", ("LOGIN",), "customer.id", 25, filt=_success_false,
     desc=f"Number of earlier failed logins of the same customer, {_win(25)}. {_cur(False)} 0 if none."))
for _n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{_n}m", Feature("count", ("LOGIN",), "customer.id", _n, filt=_success_false,
         desc=f"Number of earlier failed logins of the same customer, {_win(_n)}. {_cur(False)} 0 if none. (Defined only for 20, 30, 45, 60 minutes; 25 minutes is f.failed_25m.)"))
_add("f.last_memo", Feature("latest", ("TRANSFER",), "account_id", field="memo",
     desc="The memo of the latest earlier TRANSFER of the same account. Missing if none or it has no memo."))
_add("f.last_out_memo", Feature("latest", ("TRANSFER", "MFS_CASHOUT"), "account_id", field="memo",
     desc="The memo of the latest earlier transfer or MFS cash-out of the same account. Missing if none or it has no memo."))
_add("f.last_reset_method", Feature("latest", ("PASSWORD_RESET",), "customer.id", field="method",
     desc="The method of the latest earlier password reset of the same customer. Missing if none."))
_add("f.mins_since_device_change", Feature("since", ("DEVICE_CHANGE",), "customer.id",
     desc="Whole minutes since the customer's latest earlier device change. Missing if none."))
_add("f.mins_since_fail", Feature("since", ("LOGIN",), "customer.id", filt=_success_false,
     desc="Whole minutes since the customer's latest earlier FAILED login. Missing if none."))
_add("f.mins_since_login", Feature("since", ("LOGIN",), "customer.id", filt=lambda e: e.get("success") is True,
     desc="Whole minutes since the customer's latest earlier SUCCESSFUL login. Missing if none."))
_add("f.mins_since_out", Feature("since", OUT4, "account_id",
     desc=f"Whole minutes since the latest earlier outgoing payment ({OUT4_WORDS}) of the same account. Missing if none."))
_add("f.mins_since_reset", Feature("since", ("PASSWORD_RESET",), "customer.id",
     desc="Whole minutes since the customer's latest earlier password reset. Missing if none."))
_add("f.mins_since_sim_swap", Feature("since", ("SIM_SWAP",), "customer.id",
     desc="Whole minutes since the customer's latest earlier SIM swap. Missing if none."))
_add("f.new_device", Feature("latest", ("DEVICE_CHANGE",), "customer.id", field="new_device_id",
     desc="The new_device_id of the customer's latest earlier device change. Missing if none."))
_add("f.out_cnt_60m", Feature("count", OUT4, "account_id", 60,
     desc=f"Number of earlier outgoing payments ({OUT4_WORDS}) of the same account, {_win(60)}. {_cur(False)} 0 if none."))
for _n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{_n}m", Feature("count", OUT4, "account_id", _n,
         desc=f"Number of earlier outgoing payments ({OUT4_WORDS}) of the same account, {_win(_n)}. {_cur(False)} 0 if none. (Defined only for 10, 15, 20, 25, 30 minutes; 60 minutes is f.out_cnt_60m.)"))
_add("f.out_new_sum_90m", Feature("sum", ("TRANSFER",), "account_id", 90, filt=_first_seen_missing,
     desc=f"Sum of amount over earlier transfers of the same account to payees never paid before (first_seen missing or null), {_win(90)}. {_cur(False)} 0 if none."))
_add("f.out_sum_30m_inc", Feature("sum", OUT4, "account_id", 30, True,
     desc=f"Sum of amount over earlier outgoing payments ({OUT4_WORDS}) of the same account, {_win(30)}. {_cur(True)} 0 if none."))
for _n in (15, 30, 60, 90):
    _add(f"f.out_sum_{_n}m", Feature("sum", OUT4, "account_id", _n,
         desc=f"Sum of amount over earlier outgoing payments ({OUT4_WORDS}) of the same account, {_win(_n)}. {_cur(False)} 0 if none. (Defined only for 15, 30, 60, 90 minutes.)"))
_add("f.payers_60m", Feature("distinct", ("TRANSFER",), "counterparty.account_id", 60, False, "account_id",
     desc=f"Number of different sending accounts among earlier transfers to the same payee account, {_win(60)}. {_cur(False)} 0 if none."))
_add("f.senders_15m", Feature("distinct", ("TRANSFER",), "counterparty.account_id", 15, True, "account_id",
     desc=f"Number of different sending accounts among earlier transfers to the same payee account, {_win(15)}. {_cur(True)} 0 if none."))
_add("f.senders_to_cp_60m", Feature("distinct", ("TRANSFER",), "counterparty.account_id", 60, True, "account_id",
     desc=f"Number of different sending accounts among earlier transfers to the same payee account, {_win(60)}. {_cur(True)} 0 if none."))
_add("f.small_card_10m", Feature("count", ("CARD_TXN",), "card_id", 10, filt=_amount_lte_100,
     desc=f"Number of earlier card payments of the same card whose amount is at most 100, {_win(10)}. {_cur(False)} 0 if none."))
_add("f.tr_max_60m", Feature("max", ("TRANSFER",), "account_id", 60,
     desc=f"Largest amount among earlier transfers of the same account, {_win(60)}. {_cur(False)} Missing if none."))

ALL_KEYWORDS: tuple[str, ...] = tuple(EVENT_FIELDS) + tuple(BUILTIN_FACTS) + tuple(FEATURES)
# Facts echoed in responses: built-in facts and features, never event.* fields.
ECHOED = frozenset(BUILTIN_FACTS) | frozenset(FEATURES)


PLAIN = {"TRANSFER": "transfers", "MFS_CASHOUT": "MFS cash-outs", "CARD_TXN": "card payments",
         "BILL_PAY": "bill payments", "LOGIN": "logins", "SIM_SWAP": "SIM swaps",
         "DEVICE_CHANGE": "device changes", "PASSWORD_RESET": "password resets"}
KEY_PLAIN = {"account_id": "same account", "customer.id": "same customer", "card_id": "same card",
             "device_id": "same device", "counterparty.account_id": "same payee account"}
FILTER_PLAIN = {"f.dev_big_60m": "amount >= 10000", "f.dev_fail_30m": "failed (success=false)",
                "f.failed_25m": "failed (success=false)", "f.mins_since_fail": "failed (success=false)",
                "f.mins_since_login": "successful (success=true)", "f.small_card_10m": "amount <= 100",
                "f.out_new_sum_90m": "payee never paid before (first_seen null)"}
for _n in (20, 30, 45, 60):
    FILTER_PLAIN[f"f.failed_logins_{_n}m"] = "failed (success=false)"


def _feature_line(name: str, f: Feature) -> str:
    what = {"count": "count", "sum": "sum of amount", "max": "largest amount",
            "distinct": f"number of different {f.field}", "latest": f"{f.field} of the latest",
            "since": "whole minutes since the latest"}[f.kind]
    parts = [what, " or ".join(PLAIN[t] for t in f.types), KEY_PLAIN[f.key]]
    if name in FILTER_PLAIN:
        parts.append("only " + FILTER_PLAIN[name])
    if f.window:
        parts.append(f"last {f.window} min")
        parts.append("INCLUDES current" if f.inc else "excludes current")
    empty = "missing if none" if f.kind in ("max", "latest", "since") else "0 if none"
    return f"- {name}: " + " | ".join(parts) + f" | {empty}"


def keyword_table_text() -> str:
    lines = ["EVENT FIELDS (current event; absent/null = missing):"]
    lines += [f"- {k}: {v}" for k, v in EVENT_FIELDS.items()]
    lines.append("\nBUILT-IN FACTS:")
    lines += [f"- {k}: {v}" for k, v in BUILTIN_FACTS.items()]
    lines.append("\nFEATURES over tonight's earlier events (windows include both ends). "
                 "'outgoing payments' = transfers or MFS cash-outs or card payments or bill payments. "
                 "Only these windows exist: failed_logins 20/30/45/60, out_count 10/15/20/25/30, "
                 "out_sum 15/30/60/90; anything else is undefined:")
    lines += [_feature_line(k, f) for k, f in FEATURES.items()]
    return "\n".join(lines)
