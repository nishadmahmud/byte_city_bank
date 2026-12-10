"""Live OpenAI check: compile rule texts WITHOUT the cache and compare to known ASTs.

  set OPENAI_API_KEY first, then:
  python -m tests.compile_check                 # the Night 0 texts in compiled_cache.json
  python -m tests.compile_check more_cases.json # [{"text": ..., "rule": {...}}, ...]
"""
from __future__ import annotations

import asyncio
import json
import sys
import time

from app import compiler


async def main():
    paths = sys.argv[1:] or [str(compiler.SEED_FILE)]
    cases = [c for p in paths for c in json.load(open(p, encoding="utf-8"))]
    print(f"warm-up (one-time, at server start): {await compiler.warmup():.1f}s\n")
    ok = 0
    for c in cases:
        t0 = time.monotonic()
        try:
            got, info = await compiler._compile_text(c["text"])
            got = got if got is not None else f"failed: {info.get('problems')}"
        except Exception as e:  # noqa: BLE001
            got = repr(e)
        good = got == c["rule"]
        ok += good
        print(f"{'OK  ' if good else 'DIFF'} {time.monotonic()-t0:4.1f}s  {c['text'][:90]}...")
        if not good:
            print("   expected:", json.dumps(c["rule"]))
            print("   got:     ", json.dumps(got) if isinstance(got, dict) else got)
    print(f"\n{ok}/{len(cases)} match")


if __name__ == "__main__":
    asyncio.run(main())
