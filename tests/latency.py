"""Latency report against a running server.

  python -m tests.latency --url http://127.0.0.1:8000
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import statistics
import time
import uuid
from collections import defaultdict

import httpx

NIGHT0 = "../BYTECITY_AIHackathon_RUET_CSEFEST_2K27/Night_Watch_Night_0.json"


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def row(name, xs):
    return (f"{name:<34} n={len(xs):>4}  p50={statistics.median(xs):7.1f}  p90={pct(xs, 90):7.1f}  p95={pct(xs, 95):7.1f}  "
            f"max={max(xs):7.1f} ms")


async def timed(client, ev):
    t0 = time.perf_counter()
    r = await client.post("/decide", json=ev)
    return (time.perf_counter() - t0) * 1000, r


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--nights", type=int, default=30)
    a = ap.parse_args()
    night = json.load(open(NIGHT0, encoding="utf-8"))
    paras = json.load(open("tests/paraphrases.json", encoding="utf-8"))
    lines = []

    async with httpx.AsyncClient(base_url=a.url, timeout=15, limits=httpx.Limits(max_connections=200)) as c:
        # 1. health
        hs = []
        for _ in range(20):
            t0 = time.perf_counter()
            await c.get("/health")
            hs.append((time.perf_counter() - t0) * 1000)
        lines.append(row("GET /health", hs))

        # 2. many Night-0 nights at once (rules cached), out-of-order wave included
        by_type = defaultdict(list)
        wrong = 0

        async def one_night(i):
            nonlocal wrong
            tag = f"-{uuid.uuid4().hex[:6]}"
            dl = night["deliveries"]
            for d in dl:
                if d["wave"] == "ooo" and d["event"]["seq"] == 3:
                    continue  # sent together with seq 4 below, in the wave's order [4, 3]
                if d["wave"] == "ooo" and d["event"]["seq"] == 4:
                    group = [x for x in dl if x["wave"] == "ooo"]
                    group.sort(key=lambda x: [4, 3].index(x["event"]["seq"]))
                    async def send(x, delay):
                        await asyncio.sleep(delay)
                        ev = copy.deepcopy(x["event"]); ev["session_id"] += tag
                        return x, await timed(c, ev)
                    res = await asyncio.gather(*(send(x, k * 0.05) for k, x in enumerate(group)))
                else:
                    ev = copy.deepcopy(d["event"]); ev["session_id"] += tag
                    res = [(d, await timed(c, ev))]
                for x, (ms, r) in res:
                    by_type[x["event"]["type"]].append(ms)
                    exp = x["body"]; got = r.json()
                    if r.status_code != x["status"] or any(exp.get(k) != got.get(k) for k in
                                                           ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts")):
                        wrong += 1

        t0 = time.perf_counter()
        await asyncio.gather(*(one_night(i) for i in range(a.nights)))
        wall = time.perf_counter() - t0
        lines.append(f"\n{a.nights} concurrent Night-0 nights (rules cached): {wall:.2f}s wall, {wrong} wrong answers")
        for t in ("SESSION_START", "LOGIN", "SIM_SWAP", "RULES_UPDATE", "TRANSFER", "SESSION_END"):
            lines.append("  " + row(t, by_type[t]))
        lines.append("  (LOGIN includes seq 3/4: seq 4 waits for seq 3 in the out-of-order wave)")

        # 3. gap timeout: seq 2 never arrives, seq 3 must wait gap_timeout_ms
        sid = "LAT-GAP-" + uuid.uuid4().hex[:6]
        start = copy.deepcopy(night["deliveries"][0]["event"]); start["session_id"] = sid
        await c.post("/decide", json=start)
        ev3 = copy.deepcopy(night["deliveries"][2]["event"]); ev3["session_id"] = sid
        ms, _ = await timed(c, ev3)
        lines.append(f"\nmissing-seq wait (gap_timeout_ms=1500): seq 3 answered after {ms:.0f} ms")

        # 4. uncached compile through HTTP: SESSION_START with 6 new rule texts, then RULES_UPDATE with 6 more
        sid = "LAT-CMP-" + uuid.uuid4().hex[:6]
        start = copy.deepcopy(night["deliveries"][0]["event"]); start["session_id"] = sid
        start["config"]["rules"]["rules"] = [
            {"id": f"P-{i}", "priority": i, "enabled": True, "text": p["text"]} for i, p in enumerate(paras[:6])]
        ms, r = await timed(c, start)
        lines.append(f"SESSION_START, 6 NEW rule texts (OpenAI, parallel): {ms:.0f} ms  -> {r.status_code} {r.json().get('decision', r.json())}")
        upd = copy.deepcopy(night["deliveries"][4]["event"]); upd["session_id"] = sid; upd["seq"] = 2
        upd["rules"]["rules"] = [
            {"id": f"Q-{i}", "priority": i, "enabled": True, "text": p["text"]} for i, p in enumerate(paras[6:])]
        ms, r = await timed(c, upd)
        lines.append(f"RULES_UPDATE, {len(paras[6:])} NEW rule texts:               {ms:.0f} ms  -> {r.status_code} {r.json().get('decision', r.json())}")
        start2 = copy.deepcopy(start); start2["session_id"] = sid + "-again"
        ms, r = await timed(c, start2)
        lines.append(f"Same 6 texts again (cache hit):              {ms:.0f} ms  -> {r.status_code}")

    print("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main())
