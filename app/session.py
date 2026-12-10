"""Per-night state, the reorder buffer and the decision pipeline (Problem Statement §6, §10)."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from . import compiler
from .engine import evaluate
from .features import FactContext, Hist
from .keywords import MONEY_IN, MONEY_OUT
from .util import parse_ts

log = logging.getLogger("nightwatch.session")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def fingerprint(ev: dict) -> str:
    """Payload identity for duplicate detection. received_at is network noise, so it is ignored."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True, ensure_ascii=False)


class Pending:
    __slots__ = ("ev", "fp", "fut", "t")

    def __init__(self, ev, fp, fut):
        self.ev, self.fp, self.fut = ev, fp, fut
        self.t = time.monotonic()  # arrival, for the gap timeout


class Session:
    def __init__(self, sid: str, start_event: dict):
        cfg = start_event["config"]
        self.sid = sid
        self.gap_s = cfg["gap_timeout_ms"] / 1000.0
        self.hold_cap = cfg["hold_capacity_per_hour"]
        self.available: dict[str, int] = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.ruleset = {"default": cfg["rules"]["default"], "rules": []}

        self.next_seq = 1
        self.pending: dict[int, Pending] = {}
        self.active: Pending | None = None  # the event being processed right now
        self.done: dict[int, tuple[str, int, dict]] = {}  # seq -> (fingerprint, status, body)
        self.given_up: set[int] = set()
        self.arrived = asyncio.Event()
        self.precompiled: dict[int, asyncio.Task] = {}

        self.history: list[Hist] = []
        self.events: dict[int, Hist] = {}
        self.beneficiary_adds: list[Hist] = []
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}  # seq -> {account, amount, internal_to, open}
        self.holds_per_hour: dict[str, int] = {}
        self.fraud_payees: set = set()
        self.last_touch = time.monotonic()
        self.worker = asyncio.get_running_loop().create_task(self._run())

    # ------------------------------------------------------------ ordering
    def submit(self, ev: dict) -> asyncio.Future | tuple[int, dict]:
        """Returns a ready (status, body) or a future that resolves to one."""
        self.last_touch = time.monotonic()
        seq, fp = ev["seq"], fingerprint(ev)
        if seq in self.done:
            dfp, status, body = self.done[seq]
            return (status, body) if dfp == fp else (409, {"error": "PAYLOAD_MISMATCH"})
        p = self.pending.get(seq) or (self.active if self.active and self.active.ev["seq"] == seq else None)
        if p is not None:  # a copy of an event that is waiting or being processed: share its answer
            return p.fut if p.fp == fp else (409, {"error": "PAYLOAD_MISMATCH"})
        if seq < self.next_seq or seq in self.given_up:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = Pending(ev, fp, fut)
        # Compiling depends only on the text: start now, overlapping any wait for earlier seqs.
        rs = ev["config"]["rules"] if ev["type"] == "SESSION_START" else ev.get("rules") if ev["type"] == "RULES_UPDATE" else None
        if rs is not None:
            task = asyncio.get_running_loop().create_task(compiler.compile_ruleset(rs))
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            self.precompiled[seq] = task
        self.arrived.set()
        return fut

    def abandon(self, seq: int, fut) -> None:
        """The HTTP deadline passed before this money event was processed. A request that could not be
        answered in time must have no effect on money, so it is dropped as if it had never arrived."""
        p = self.pending.get(seq)
        if p is not None and p.fut is fut:
            del self.pending[seq]
            self.given_up.add(seq)
            self.arrived.set()

    async def _run(self):
        while True:
            while self.next_seq in self.given_up:
                self.next_seq += 1
            if self.next_seq in self.pending:
                p = self.active = self.pending.pop(self.next_seq)
                try:
                    status, body = await self._process(p.ev)
                except Exception:  # never let one event kill the night
                    log.exception("processing failed sid=%s seq=%s", self.sid, p.ev.get("seq"))
                    status, body = 200, dict(ACK)
                self.done[self.next_seq] = (p.fp, status, body)
                self.active = None
                if not p.fut.done():
                    p.fut.set_result((status, body))
                self.next_seq += 1
                continue

            self.arrived.clear()
            if not self.pending:
                await self.arrived.wait()
                continue
            # A later seq is waiting: the missing one gets gap_timeout, counted from the arrival of the
            # earliest event that is waiting. A run of missing seqs is then given up together instead of
            # one gap after another (six gaps in a row would otherwise pass the 8 s request limit).
            waiting_for = self.next_seq
            deadline = min(p.t for p in self.pending.values()) + self.gap_s
            while waiting_for not in self.pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.arrived.clear()
                try:
                    await asyncio.wait_for(self.arrived.wait(), timeout=left)
                except asyncio.TimeoutError:
                    break
            if waiting_for not in self.pending:
                self.given_up.add(waiting_for)
                self.next_seq += 1

    # ------------------------------------------------------------ pipeline
    async def _process(self, ev: dict) -> tuple[int, dict]:
        t = ev["type"]
        seq = ev["seq"]
        ts = parse_ts(ev["ts"])

        if t in ("SESSION_START", "RULES_UPDATE"):
            rs = ev["config"]["rules"] if t == "SESSION_START" else ev["rules"]
            task = self.precompiled.pop(seq, None)
            try:
                self.ruleset = await (task if task is not None else compiler.compile_ruleset(rs))
            except compiler.CompileFailed as e:
                log.warning("%s compile failed sid=%s: %s", t, self.sid, e)
                self._record(seq, ts, ev)
                return 422, {"error": "COMPILATION_FAILED"}
            self._record(seq, ts, ev)
            return 200, dict(ACK)

        if t == "ANALYST_VERDICT":
            self._verdict(ev)
            self._record(seq, ts, ev)
            return 200, dict(ACK)

        if t in MONEY_IN:
            acct = ev["account_id"]
            self.available[acct] += ev["amount"]
            self._record(seq, ts, ev)
            return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                         "balance_after": self.available[acct], "facts": {},
                         "explanation": f"APPROVE: {ev['amount']} Taka credited to {acct}."}

        if t in MONEY_OUT:
            body = self._money_out(ev, ts)
            self._record(seq, ts, ev)
            return 200, body

        self._record(seq, ts, ev)  # LOGIN, SIM_SWAP, SESSION_END, ...
        return 200, dict(ACK)

    def _record(self, seq: int, ts: int, ev: dict) -> None:
        h = Hist(seq, ts, ev)
        self.history.append(h)
        self.events[seq] = h
        if ev["type"] == "BENEFICIARY_ADD":
            self.beneficiary_adds.append(h)

    def _money_out(self, ev: dict, ts: int) -> dict:
        acct, amount = ev["account_id"], ev["amount"]
        avail = self.available[acct]

        def simple(reason, why):
            return {"decision": "DECLINE", "reason_codes": [reason], "matched_rules": [], "actions": [],
                    "balance_after": avail, "facts": {}, "explanation": why}  # rules not reached: no facts

        if acct in self.frozen:
            return simple("ACCOUNT_FROZEN", f"DECLINE: account {acct} is frozen.")
        if avail < amount:
            return simple("INSUFFICIENT_FUNDS", f"DECLINE: available {avail} is lower than amount {amount}.")

        ctx = FactContext(ev, ts, self.history, avail, self.fraud_payees, self.beneficiary_adds)
        res = evaluate(self.ruleset, ctx.get)
        decision, reasons = res["decision"], res["reason_codes"]
        hour_key = ev["ts"][:13]

        if decision == "HOLD" and self.holds_per_hour.get(hour_key, 0) >= self.hold_cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]

        actions = []
        if decision == "DECLINE" and res["freeze"]:
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        internal_to = ev["counterparty"]["account_id"] if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL" else None
        if decision == "APPROVE":
            self.available[acct] -= amount
            if internal_to is not None:
                self.available[internal_to] += amount
        elif decision == "HOLD":
            self.available[acct] -= amount
            self.holds[ev["seq"]] = {"account": acct, "amount": amount, "internal_to": internal_to, "open": True}
            self.holds_per_hour[hour_key] = self.holds_per_hour.get(hour_key, 0) + 1

        facts = res["facts"]
        by = ", ".join(res["matched_rules"]) or f"default ({self.ruleset['default'].get('decision')})"
        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        explanation = f"{decision} by {by} ({', '.join(reasons)})" + (f"; facts: {fact_txt}." if fact_txt else ".")
        return {"decision": decision, "reason_codes": reasons, "matched_rules": res["matched_rules"],
                "actions": actions, "balance_after": self.available[acct], "facts": facts,
                "explanation": explanation}

    def _verdict(self, ev: dict) -> None:
        ref = ev["ref_seq"]
        h = self.events.get(ref)
        if h is None or ref >= ev["seq"]:
            return
        hold = self.holds.get(ref)
        if hold and hold["open"]:
            hold["open"] = False
            if ev["verdict"] == "FRAUD":
                self.available[hold["account"]] += hold["amount"]
            elif hold["internal_to"] is not None:
                self.available[hold["internal_to"]] += hold["amount"]
        if ev["verdict"] == "FRAUD" and h.ev.get("type") == "TRANSFER":
            self.fraud_payees.add(h.ev["counterparty"]["account_id"])


SESSIONS: dict[str, Session] = {}
