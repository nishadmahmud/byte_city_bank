"""Run tests/test_cases.json (id, deliveries[event|raw, status, body, group, wait_after_ms], group_assertions).

  python -m tests.cases                       # in-process, no server needed (uses OpenAI for new rule texts)
  python -m tests.cases --url https://byte-city-watch.onrender.com
  python -m tests.cases --only CONC-01 --verbose
Deliveries sharing a `group` are sent at the same time; their bodies depend on arrival order, so they are
checked through the case's group_assertions (decision counts) instead of one by one.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import copy
import json
import os
import sys
import time
import uuid

import httpx

from tests.replay import diff

FILE = os.path.join(os.path.dirname(__file__), "test_cases.json")


def blocks(deliveries):
    cur, key = [], object()
    for d in deliveries:
        g = d.get("group")
        if cur and (g is None or g != key):
            yield cur
            cur = []
        cur.append(d)
        key = g
        if g is None:
            yield cur
            cur, key = [], object()
    if cur:
        yield cur


async def run_case(client, case, tag, verbose):
    problems, decisions, times = [], collections.defaultdict(list), []

    async def send(d):
        ev = copy.deepcopy(d.get("event") or {})
        if "session_id" in ev:
            ev["session_id"] = f"{ev['session_id']}-{tag}"
        t0 = time.monotonic()
        if "raw" in d:
            r = await client.post("/decide", content=d["raw"], headers={"content-type": "application/json"})
        else:
            r = await client.post("/decide", json=ev)
        times.append(((time.monotonic() - t0) * 1000, case["id"], ev.get("seq"), ev.get("type") or "raw"))
        try:
            body = r.json()
        except ValueError:
            body = {"_raw": r.text}
        return d, r.status_code, body

    for blk in blocks(case["deliveries"]):
        results = await asyncio.gather(*(send(d) for d in blk))
        for d, status, body in results:
            seq = (d.get("event") or {}).get("seq")
            if d.get("group"):
                decisions[d["group"]].append(body.get("decision", body.get("error")))
                if status != d["status"]:
                    problems.append(f"seq {seq}: status {status} != {d['status']}")
            else:
                for p in diff(d["status"], d["body"], status, body):
                    problems.append(f"seq {seq} {(d.get('event') or {}).get('type')}: {p}")
            if verbose:
                print(f"   seq={seq} -> {status} {json.dumps(body, ensure_ascii=False)[:300]}")
        wait = max((d.get("wait_after_ms") or 0) for d in blk)
        if wait:
            await asyncio.sleep(wait / 1000)

    for ga in case.get("group_assertions", []):
        got = collections.Counter(decisions[ga["group"]])
        for k, v in ga.get("counts", {}).items():
            if got.get(k, 0) != v:
                problems.append(f"group {ga['group']}: {k} x{got.get(k, 0)} != {v} (got {dict(got)})")
    return problems, times


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url")
    ap.add_argument("--file", default=FILE)
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--conc", type=int, default=20)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    cases = json.load(open(a.file, encoding="utf-8"))["cases"]
    if a.only:
        cases = [c for c in cases if c["id"] in a.only]

    if a.url:
        client = httpx.AsyncClient(base_url=a.url, timeout=15)
    else:
        from app import compiler
        from app.main import app
        compiler.load_seed()
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=15)

    if not a.url:
        from app import compiler
        await compiler.warmup()  # the real server does this at startup (lifespan)
    tag = uuid.uuid4().hex[:6]
    sem = asyncio.Semaphore(a.conc)
    fails, by_dim, all_times = [], collections.Counter(), []

    async def one(c):
        async with sem:
            try:
                probs, times = await run_case(client, c, tag, a.verbose)
            except Exception as e:  # noqa: BLE001
                probs, times = [f"crashed: {e!r}"], []
            all_times.extend(times)
            by_dim[(c["dimension"], not probs)] += 1
            if probs:
                fails.append((c, probs))

    t0 = time.monotonic()
    async with client:
        await asyncio.gather(*(one(c) for c in cases))
    for c, probs in sorted(fails, key=lambda x: x[0]["id"]):
        print(f"\nFAIL {c['id']} [{c['dimension']}] {c['name']}")
        for p in probs[:6]:
            print("     ", p)
    print("\nby dimension:")
    for dim in sorted({d for d, _ in by_dim}):
        ok, bad = by_dim[(dim, True)], by_dim[(dim, False)]
        print(f"  {dim:<24} {ok:>4}/{ok + bad}")
    for t, cid, seq, typ in sorted(all_times, reverse=True)[:5]:
        print(f"  slow: {t:6.0f} ms  {cid} seq={seq} {typ}")
    ms = sorted(t[0] for t in all_times)
    if ms:
        p = lambda q: ms[min(len(ms) - 1, round(q / 100 * (len(ms) - 1)))]  # noqa: E731
        print(f"\nper request: n={len(ms)} p50={p(50):.0f} p90={p(90):.0f} p95={p(95):.0f} p99={p(99):.0f} "
              f"max={ms[-1]:.0f} ms")
    print(f"{len(cases) - len(fails)}/{len(cases)} cases pass in {time.monotonic() - t0:.1f}s")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    asyncio.run(main())
