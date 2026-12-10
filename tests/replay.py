"""Replay a Night file (e.g. Night_Watch_Night_0.json) and diff every response.

  python -m tests.replay NIGHT.json                 # in-process, no server needed
  python -m tests.replay NIGHT.json --url https://night-watch.onrender.com
  python -m tests.replay NIGHT.json --sessions 20   # same night as 20 concurrent sessions
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
import time

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def diff(expected_status, expected, status, got) -> list[str]:
    out = []
    if status != expected_status:
        out.append(f"status {status} != {expected_status}")
    if "error" in expected or "error" in got:
        if expected.get("error") != got.get("error"):
            out.append(f"error {got.get('error')} != {expected.get('error')}")
        return out
    for k in GRADED:
        if expected.get(k) != got.get(k):
            out.append(f"{k}: got {got.get(k)!r} expected {expected.get(k)!r}")
    if "facts" in expected and not isinstance(got.get("facts"), dict):
        out.append(f"facts: got {got.get('facts')!r} expected an object")
    for k, v in (expected.get("facts") or {}).items():
        if (got.get("facts") or {}).get(k, None) != v:
            out.append(f"facts[{k}]: got {(got.get('facts') or {}).get(k)!r} expected {v!r}")
    return out


def groups(deliveries):
    """Consecutive ooo deliveries of the same block are sent together."""
    cur, key = [], None
    for d in deliveries:
        k = ("ooo", d.get("block")) if d["wave"] == "ooo" else None
        if cur and (k is None or k != key):
            yield cur
            cur = []
        cur.append(d)
        key = k
        if k is None:
            yield cur
            cur, key = [], None
    if cur:
        yield cur


async def run_night(client, night, sid_suffix=""):
    failures = 0

    async def send(d, delay=0.0):
        await asyncio.sleep(delay)
        ev = copy.deepcopy(d["event"])
        ev["session_id"] += sid_suffix
        t0 = time.monotonic()
        r = await client.post("/decide", json=ev)
        return d, r.status_code, r.json(), time.monotonic() - t0

    for g in groups(night["deliveries"]):
        results = await asyncio.gather(*(send(d, i * 0.05) for i, d in enumerate(g)))
        for d, status, body, dt in results:
            problems = diff(d["status"], d["body"], status, body)
            mark = "OK  " if not problems else "FAIL"
            failures += bool(problems)
            print(f"{mark} seq={d['event']['seq']:>3} {d['event']['type']:<15} {dt*1000:6.0f} ms  {body.get('decision', body.get('error'))}")
            for p in problems:
                print("       ", p)
    return failures


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("night")
    ap.add_argument("--url")
    ap.add_argument("--sessions", type=int, default=1)
    a = ap.parse_args()
    night = json.load(open(a.night, encoding="utf-8"))

    if a.url:
        client = httpx.AsyncClient(base_url=a.url, timeout=10)
    else:
        from app import compiler
        from app.main import app
        compiler.load_seed()
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=10)

    async with client:
        t0 = time.monotonic()
        fails = await asyncio.gather(*(run_night(client, night, f"#{i}" if a.sessions > 1 else "")
                                       for i in range(a.sessions)))
        print(f"\n{sum(fails)} failing responses across {a.sessions} session(s) in {time.monotonic()-t0:.1f}s")
    sys.exit(1 if sum(fails) else 0)


if __name__ == "__main__":
    asyncio.run(main())
