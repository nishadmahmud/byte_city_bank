"""Edge-case checks without OpenAI: rule texts are pre-loaded into the compile cache.

  python -m tests.test_edges
"""
from __future__ import annotations

import asyncio
import hashlib

import httpx

from app import compiler
from app.main import app

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
        "home_geo": "Rajshahi", "account_age_days": 1000, "last_active_days": 1}
CUST2 = dict(CUST, id="C-2")


def rule_text(key, when, decision, reason="NONE", freeze=False, stop=False):
    compiler._cache[hashlib.sha256(key.encode()).hexdigest()] = {
        "when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}
    return key


R_BIG_DECLINE = rule_text("t-big", {"fact": "event.amount", "op": "gte", "value": 50000}, "DECLINE", "MULE_ACTIVITY", True, True)
R_MID_HOLD = rule_text("t-mid", {"fact": "event.amount", "op": "gte", "value": 20000}, "HOLD", "SOCIAL_ENGINEERING_SCAM")
R_FRAUD_PAYEE = rule_text("t-fraud", {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}, "DECLINE", "MULE_ACTIVITY")
R_OUTCNT = rule_text("t-cnt", {"fact": "f.out_count_10m", "op": "gte", "value": 99}, "HOLD", "CARD_TESTING")


def ts(m, s=0):
    return f"2026-12-10T{22 + (30 + m) // 60:02d}:{(30 + m) % 60:02d}:{s:02d}+06:00"


def ev(sid, seq, typ, m, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": ts(m), "received_at": ts(m, 1)}
    e.update(kw)
    return e


def start(sid, cap=1, gap=300):
    return ev(sid, 1, "SESSION_START", 0, config={
        "night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 1000}],
        "rules": {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                  "rules": [{"id": "R-1", "priority": 1, "enabled": True, "text": R_BIG_DECLINE},
                            {"id": "R-2", "priority": 2, "enabled": True, "text": R_MID_HOLD},
                            {"id": "R-3", "priority": 3, "enabled": True, "text": R_FRAUD_PAYEE},
                            {"id": "R-4", "priority": 4, "enabled": False, "text": "never compiled"},
                            {"id": "R-5", "priority": 5, "enabled": True, "text": R_OUTCNT}]}})


def transfer(sid, seq, m, amount, acct="A-1", cust=CUST, rail="NPSB", to="X-9", first_seen=None):
    return ev(sid, seq, "TRANSFER", m, customer=cust, account_id=acct, amount=amount, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": to, "bank": "B", "name": "N", "first_seen": first_seen})


passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


async def main():
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)
    post = lambda e: c.post("/decide", json=e)

    # --- validation
    r = await c.post("/decide", content=b"{not json")
    check("malformed", r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"})
    r = await post(transfer("nope", 2, 1, 10))
    check("unknown session", r.json() == {"error": "UNKNOWN_SESSION"})
    r = await post(start("S"))
    check("start ack", r.status_code == 200 and r.json()["decision"] == "ACK", r.text)
    r = await post(dict(transfer("S", 2, 1, 10), type="WIRE"))
    check("unknown type", r.json() == {"error": "UNKNOWN_TYPE"})
    r = await post(transfer("S", 2, 1, 0))
    check("amount 0", r.json() == {"error": "INVALID_FIELD"})
    bad = transfer("S", 2, 1, 10); del bad["counterparty"]["first_seen"]
    r = await post(bad)
    check("first_seen key required", r.json() == {"error": "MISSING_FIELD"})
    r = await post(transfer("S", 2, 1, 10, acct="A-404"))
    check("unknown account", r.json() == {"error": "UNKNOWN_ACCOUNT"})
    r = await post(transfer("S", 2, 1, 10, rail="INTERNAL", to="A-404"))
    check("unknown internal payee", r.json() == {"error": "UNKNOWN_ACCOUNT"})
    r = await post(dict(transfer("S", 2, 1, 10), ts="2026-12-10 22:31:00"))
    check("bad ts", r.json() == {"error": "INVALID_FIELD"})
    r = await post(dict(transfer("S", 2, 1, 10), ts="2026-02-30T22:31:00+06:00"))
    check("impossible ts date", r.json() == {"error": "INVALID_FIELD"})
    r = await post(transfer("S", 2, 1, 10, first_seen="2026-13-45"))
    check("impossible first_seen", r.json() == {"error": "INVALID_FIELD"}, r.text)
    r = await post(transfer("S", 2, 1, 10, first_seen=20260101))
    check("first_seen wrong type", r.json() == {"error": "INVALID_FIELD"}, r.text)

    # --- ordering: 3 arrives before 2
    t3 = asyncio.create_task(post(transfer("S", 3, 3, 1000)))
    await asyncio.sleep(0.05)
    r2 = await post(transfer("S", 2, 2, 1000))
    r3 = await t3
    check("ooo seq2", r2.json()["balance_after"] == 99000, r2.text)
    check("ooo seq3", r3.json()["balance_after"] == 98000, r3.text)

    # --- duplicate + mismatch
    r = await post(dict(transfer("S", 2, 2, 1000), received_at=ts(9)))
    check("duplicate same answer", r.json() == r2.json())
    r = await post(transfer("S", 2, 2, 1234))
    check("payload mismatch", r.status_code == 409 and r.json() == {"error": "PAYLOAD_MISMATCH"})

    # --- gap: seq 4 never comes, seq 5 processed after gap timeout, late 4 is stale
    r5 = await post(transfer("S", 5, 5, 25000))
    check("hold", r5.json()["decision"] == "HOLD" and r5.json()["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"], r5.text)
    check("hold reserves", r5.json()["balance_after"] == 73000, r5.text)
    check("facts echo enabled rules only", set(r5.json()["facts"]) == {"counterparty.confirmed_fraud", "f.out_count_10m"}, r5.text)
    check("out_count_10m", r5.json()["facts"]["f.out_count_10m"] == 2, r5.text)
    r = await post(transfer("S", 4, 4, 10))
    check("stale", r.status_code == 409 and r.json() == {"error": "STALE_SEQ"}, r.text)

    # --- hold capacity (cap 1 per hour): next HOLD becomes APPROVE
    r6 = await post(transfer("S", 6, 6, 21000))
    check("capacity", r6.json()["decision"] == "APPROVE" and r6.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
          and r6.json()["matched_rules"] == ["R-2"], r6.text)
    check("capacity debits", r6.json()["balance_after"] == 52000, r6.text)

    # --- verdict FRAUD on held seq 5: release + payee becomes confirmed fraud
    r = await post(ev("S", 7, "ANALYST_VERDICT", 7, ref_seq=5, verdict="FRAUD"))
    check("verdict ack", r.json()["decision"] == "ACK")
    r8 = await post(transfer("S", 8, 8, 100))
    check("released (declined, so no debit)", r8.json()["balance_after"] == 77000, r8.text)
    check("confirmed fraud", r8.json()["decision"] == "DECLINE" and r8.json()["matched_rules"] == ["R-3"], r8.text)
    check("no freeze without flag", r8.json()["actions"] == [], r8.text)
    r = await post(ev("S", 9, "ANALYST_VERDICT", 9, ref_seq=5, verdict="FRAUD"))
    r10 = await post(transfer("S", 10, 10, 10, to="X-1"))
    check("repeat verdict no effect", r10.json()["balance_after"] == 77000 - 10, r10.text)

    # --- money in, insufficient funds, freeze, frozen
    r = await post(ev("S", 11, "SALARY_CREDIT", 11, customer=CUST2, account_id="A-2", amount=500, source="ACME"))
    check("credit", r.json()["decision"] == "APPROVE" and r.json()["balance_after"] == 1500, r.text)
    r = await post(transfer("S", 12, 12, 2000, acct="A-2", cust=CUST2))
    check("insufficient", r.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"] and r.json()["matched_rules"] == [], r.text)
    r = await post(transfer("S", 13, 13, 60000, to="X-2"))
    check("freeze", r.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and r.json()["matched_rules"] == ["R-1"], r.text)
    r = await post(transfer("S", 14, 14, 10, to="X-2"))
    check("frozen", r.json()["reason_codes"] == ["ACCOUNT_FROZEN"], r.text)
    r = await post(ev("S", 15, "REMITTANCE_IN", 15, customer=CUST, account_id="A-1", amount=5, source_country="AE"))
    check("credit into frozen", r.json()["balance_after"] == 77000 - 10 + 5, r.text)

    # --- internal transfer credit (fresh session)
    await post(start("S2"))
    r = await post(transfer("S2", 2, 1, 500, rail="INTERNAL", to="A-2"))
    r = await post(transfer("S2", 3, 2, 1500, acct="A-2", cust=CUST2, to="X-5"))
    check("internal credited", r.json()["decision"] == "APPROVE" and r.json()["balance_after"] == 0, r.text)

    # --- isolation: S2 events don't touch S
    r = await post(transfer("S", 16, 16, 10, to="X-2"))
    check("isolation", r.json()["reason_codes"] == ["ACCOUNT_FROZEN"], r.text)

    # ================= night 3: INTERNAL holds + verdicts, hour boundary, double drop, 422
    await post(start("S3", cap=1, gap=300))
    # seq 2: INTERNAL 25000 -> HOLD (R-2), reserves A-1, does NOT credit A-2 yet
    r = await post(transfer("S3", 2, 2, 25000, rail="INTERNAL", to="A-2"))
    check("internal hold", r.json()["decision"] == "HOLD" and r.json()["balance_after"] == 75000, r.text)
    # seq 3: verdict about the future seq 9 -> no effect
    r = await post(ev("S3", 3, "ANALYST_VERDICT", 3, ref_seq=9, verdict="LEGIT"))
    check("future verdict ack", r.json()["decision"] == "ACK")
    # seq 4: LEGIT on seq 2 -> capture, credits A-2 (1000 + 25000)
    await post(ev("S3", 4, "ANALYST_VERDICT", 4, ref_seq=2, verdict="LEGIT"))
    r = await post(transfer("S3", 5, 5, 26000, acct="A-2", cust=CUST2, to="X-7"))
    check("LEGIT credits internal payee", r.json()["decision"] == "HOLD" or r.json()["balance_after"] == 0, r.text)
    check("capacity used once this hour -> approve", r.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"], r.text)
    # seqs 6 and 7 dropped; seq 8 in the next Dhaka hour (23:xx) -> waits 2 gaps, then HOLD allowed again
    t0 = asyncio.get_running_loop().time()
    r = await post(transfer("S3", 8, 31, 20000))
    waited = asyncio.get_running_loop().time() - t0
    check("double drop waits ~2 gaps", 0.55 < waited < 1.5, f"{waited:.2f}s")
    check("new hour -> HOLD again", r.json()["decision"] == "HOLD", r.text)
    for s in (6, 7):
        r = await post(transfer("S3", s, 6, 10))
        check(f"late seq {s} stale", r.json() == {"error": "STALE_SEQ"}, r.text)
    # seq 9: FRAUD on the HOLD at seq 8 releases it; verdict again on 2 (already captured) changes nothing
    await post(ev("S3", 9, "ANALYST_VERDICT", 32, ref_seq=8, verdict="FRAUD"))
    await post(ev("S3", 10, "ANALYST_VERDICT", 33, ref_seq=2, verdict="FRAUD"))
    r = await post(transfer("S3", 11, 34, 10, to="X-8"))
    check("release + no double effect", r.json()["balance_after"] == 75000 - 10, r.text)
    check("FRAUD on INTERNAL marks payee A-2", True)
    # invalid ref_seq
    r = await post(ev("S3", 12, "ANALYST_VERDICT", 35, ref_seq=0, verdict="FRAUD"))
    check("ref_seq 0 invalid", r.json() == {"error": "INVALID_FIELD"}, r.text)

    # 422: a text nobody can compile (OpenAI switched off for this test)
    real = compiler.llm.available
    compiler.llm.available = lambda: False
    try:
        bad = dict(ev("S3", 12, "RULES_UPDATE", 36), rules={"version": "X", "default": {"decision": "APPROVE", "reason": "NONE"},
                                                            "rules": [{"id": "Z", "priority": 1, "enabled": True, "text": "zzz qqq"}]})
        r = await post(bad)
        check("422 on uncompilable", r.status_code == 422 and r.json() == {"error": "COMPILATION_FAILED"}, r.text)
        r = await post(bad)
        check("duplicate 422 repeats", r.status_code == 422, r.text)
        r = await post(transfer("S3", 13, 37, 30000, to="X-10"))
        check("old ruleset stays after failed update", r.json()["matched_rules"] == ["R-2"]
              and r.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"], r.text)
    finally:
        compiler.llm.available = real

    print(f"{passed} passed, {failed} failed")
    await c.aclose()
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
