"""Ruleset compiler.

cache hit (memory, seed file, disk store)                 -> ~0 ms
else gpt-4.1 and gpt-4.1-mini start together and we wait for both (up to COMPILE_AGREE_S):
    both valid + clean and equal                          -> accept (agreement)
    both clean but different                              -> one tie-break call that sees both -> accept if clean
    only one clean (other failed / 429 / late / unclean)  -> accept the clean one
    neither clean                                         -> best valid one after one repair retry
    OpenAI down / rate limited / nothing valid            -> deterministic parser (parser.py)
    nothing at all                                        -> CompileFailed (422)
Every model answer gets the deterministic outcome override and the window/inclusion repair.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path

from . import llm
from .check import Bad, normalize_text, repair_rule, same_rule, sanity_problems, validate_rule
from .outcome import read_outcome

log = logging.getLogger("nightwatch.compiler")

STRONG = os.environ.get("OPENAI_MODEL", "gpt-4.1")
FAST = os.environ.get("OPENAI_MODEL_FAST", "gpt-4.1-mini")
BUDGET_S = float(os.environ.get("COMPILE_BUDGET_S", "6.5"))
AGREE_S = float(os.environ.get("COMPILE_AGREE_S", "4.0"))  # wait this long for both models to answer
MAX_CONCURRENT = int(os.environ.get("OPENAI_MAX_CONCURRENT", "48"))
KEEP_WARM_S = float(os.environ.get("OPENAI_KEEP_WARM_S", "240"))
ROOT = Path(__file__).resolve().parent.parent.parent
SEED_FILE = ROOT / "compiled_cache.json"
STORE_FILE = Path(os.environ.get("COMPILE_STORE", str(ROOT / "compile_store.jsonl")))
LOG_FILE = Path(os.environ.get("COMPILE_LOG", str(ROOT / "compile_log.jsonl")))


class CompileFailed(Exception):
    pass


def _key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Future] = {}
_sem: asyncio.Semaphore | None = None
_blocked_until: dict[str, float] = {}  # model -> monotonic time; set on 429
_last_call = 0.0


def load_seed() -> int:
    for path, jsonl in ((SEED_FILE, False), (STORE_FILE, True)):
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
            items = [json.loads(l) for l in text.splitlines() if l.strip()] if jsonl else json.loads(text)
            for item in items:
                _cache[_key(item["text"])] = item["rule"]
        except (OSError, ValueError, KeyError) as e:
            log.warning("could not load %s: %r", path, e)
    return len(_cache)


def _store(text: str, rule: dict) -> None:
    try:
        with STORE_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"text": text, "rule": rule}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _apply_outcome(text: str, rule: dict) -> dict:
    """Deterministic outcome words override the model where they are unambiguous."""
    o = read_outcome(text)
    then = dict(rule["then"])
    for k in ("decision", "reason"):
        if o[k] is not None:
            then[k] = o[k]
    then["freeze"] = bool(o["freeze"]) and then["decision"] == "DECLINE"
    stop = rule["stop"] if o["stop"] is None else o["stop"]
    return {"when": rule["when"], "then": then, "stop": stop}


def _score(text: str, rule) -> tuple[int, list[str]]:
    """0 = invalid, 1 = valid but sanity problems, 2 = valid and clean."""
    if not isinstance(rule, dict):
        return 0, [repr(rule)]
    try:
        validate_rule(rule)
    except Bad as e:
        return 0, [str(e)]
    probs = sanity_problems(text, rule)
    return (1 if probs else 2), probs


def _is_rate_limit(e: BaseException) -> float | None:
    """Seconds to back off if e is a 429, else None."""
    if getattr(e, "status_code", None) != 429:
        return None
    try:
        return float(e.response.headers.get("retry-after", "2"))
    except Exception:  # noqa: BLE001
        return 2.0


async def _call(model: str, text: str, deadline: float, feedback: str | None = None,
                candidates: list[dict] | None = None):
    """One model call. Returns a rule dict or the exception (never raises)."""
    global _sem, _last_call
    if _sem is None:
        _sem = asyncio.Semaphore(MAX_CONCURRENT)
    if time.monotonic() < _blocked_until.get(model, 0):
        return RuntimeError(f"{model} rate limited")
    async with _sem:
        left = deadline - time.monotonic()
        if left <= 0.3:
            return asyncio.TimeoutError("no time left")
        try:
            _last_call = time.monotonic()
            return repair_rule(text, _apply_outcome(
                text, await llm.compile_with(model, text, left, feedback, candidates)))
        except Exception as e:  # noqa: BLE001
            back = _is_rate_limit(e)
            if back is not None:
                _blocked_until[model] = time.monotonic() + min(back, 20)
            log.warning("model %s failed: %r", model, e)
            return e


async def _compile_text(text: str) -> tuple[dict | None, dict]:
    """Returns (rule or None, log info)."""
    start = time.monotonic()
    deadline = start + BUDGET_S
    info: dict = {"text": text}
    if not llm.available():
        info["openai"] = "off"
        return None, info

    t_strong = asyncio.create_task(_call(STRONG, text, deadline))
    t_fast = asyncio.create_task(_call(FAST, text, deadline))

    best, best_score, best_probs, src = None, 0, ["no answer"], None

    def consider(res, name):
        nonlocal best, best_score, best_probs, src
        s, p = _score(text, res)
        info[name] = res if isinstance(res, dict) else repr(res)
        if s > best_score:
            best, best_score, best_probs, src = res, s, p, name
        return s

    def left(until):
        return max(0.0, until - time.monotonic())

    # 1. Both models, until both answer or the agreement point (whichever first).
    done, pending = await asyncio.wait({t_strong, t_fast}, timeout=left(start + AGREE_S))
    res = {t: t.result() for t in done}
    clean = {t: r for t, r in res.items() if _score(text, r)[0] == 2}
    # 2. Nothing clean yet: take the first clean answer that arrives before the deadline.
    while pending and not clean:
        d2, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED, timeout=left(deadline))
        if not d2:
            break
        for t in d2:
            res[t] = t.result()
            if _score(text, res[t])[0] == 2:
                clean[t] = res[t]
    for t in pending:
        t.cancel()
    for t, r in res.items():
        consider(r, "strong" if t is t_strong else "fast")

    # 3. Both clean but different: one tie-break call that sees both candidates.
    if len(clean) == 2:
        a, b = clean[t_strong], clean[t_fast]
        info["agree"] = same_rule(a, b)
        if info["agree"]:
            best, src = a, "agreed"
        else:
            model = STRONG if time.monotonic() >= _blocked_until.get(STRONG, 0) else FAST
            judged = await _call(model, text, deadline, candidates=[a, b])
            info["judge"] = judged if isinstance(judged, dict) else repr(judged)
            if _score(text, judged)[0] == 2:
                best, src = judged, "judge"
            else:
                best, src = a, "strong (judge failed)"

    # 4. one repair attempt
    if 0 < best_score < 2 or best_score == 0:
        model = STRONG if time.monotonic() >= _blocked_until.get(STRONG, 0) else FAST
        retry = await _call(model, text, deadline, "; ".join(best_probs))
        consider(retry, "retry")

    info.update(chosen=src, score=best_score, problems=best_probs, ms=int((time.monotonic() - start) * 1000))
    return (best if best_score > 0 else None), info


def _log(entry: dict) -> None:
    log.info("compiled: %s", json.dumps(entry, ensure_ascii=False, default=str)[:1500])
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


async def _compile_one(text: str) -> dict:
    text = normalize_text(text)
    rule, info = await _compile_text(text)
    if rule is None:
        from .parser import parse_rule  # deterministic fallback
        rule = parse_rule(text)
        info["fallback_parser"] = rule is not None
        if rule is not None:
            rule = _apply_outcome(text, rule)
            if _score(text, rule)[0] == 0:
                rule = None
    _log(info)
    if rule is None:
        raise CompileFailed("; ".join(info.get("problems", [])) or "no compiler produced a rule")
    return rule


async def compile_rule(text: str) -> dict:
    k = _key(text)
    if k in _cache:
        return _cache[k]
    if k in _inflight:  # many nights may push the same text at once
        return await asyncio.shield(_inflight[k])
    fut = asyncio.get_running_loop().create_future()
    _inflight[k] = fut
    try:
        rule = await _compile_one(text)
        _cache[k] = rule
        _store(text, rule)
        fut.set_result(rule)
        return rule
    except Exception as e:
        fut.set_exception(e)
        fut.exception()  # mark retrieved
        raise
    finally:
        _inflight.pop(k, None)


async def compile_ruleset(rs: dict) -> dict:
    """Returns {"default": ..., "rules": [enabled compiled rules in evaluation order]}."""
    enabled = [r for r in rs["rules"] if r["enabled"]]
    enabled.sort(key=lambda r: (r["priority"], r["id"]))
    compiled = await asyncio.gather(*(compile_rule(r["text"]) for r in enabled), return_exceptions=True)
    rules = []
    for r, c in zip(enabled, compiled):
        if isinstance(c, BaseException):
            raise CompileFailed(f"{r['id']}: {c}")
        rules.append({"id": r["id"], "when": c["when"], "then": c["then"], "stop": c["stop"]})
    return {"version": rs.get("version"), "default": rs["default"], "rules": rules}


# ------------------------------------------------------------------ warm-up
_PROBE = "If the amount is 1 or more, approve it with no fraud reason and keep checking the rest."


async def warmup(attempts: int = 3) -> float:
    """Pay one-time costs before the first night: SDK/client setup, TLS connection,
    OpenAI's first-use processing of our strict schema, and the prompt cache."""
    if not llm.available():
        return 0.0
    global _last_call
    t0 = time.monotonic()
    llm._get_client()
    for attempt in range(attempts):
        res = await asyncio.gather(*(llm.compile_with(m, _PROBE, 60) for m in (STRONG, FAST)),
                                   return_exceptions=True)
        bad = [r for r in res if isinstance(r, BaseException)]
        if not bad:
            break
        log.warning("warmup attempt %d failed: %r", attempt + 1, bad)
    _last_call = time.monotonic()
    dt = time.monotonic() - t0
    log.info("OpenAI warm-up done in %.1fs", dt)
    return dt


async def keep_warm() -> None:
    """Re-warm when OpenAI has been idle for KEEP_WARM_S, so the prompt cache and the
    connection stay hot through the whole evaluation window."""
    if not llm.available():
        return
    await warmup()
    while True:
        await asyncio.sleep(30)
        if time.monotonic() - _last_call >= KEEP_WARM_S:
            try:
                await warmup(attempts=1)
            except Exception as e:  # noqa: BLE001
                log.warning("keep-warm failed: %r", e)
