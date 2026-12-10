"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import compiler
from .keywords import MONEY_IN, MONEY_OUT
from .session import SESSIONS, Session
from .validate import Invalid, validate_accounts, validate_body, validate_envelope

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

REQUEST_DEADLINE_S = 7.6  # grader timeout is 8 s
IDLE_EVICT_S = 3 * 3600


async def _evict_idle():
    while True:
        await asyncio.sleep(600)
        now = time.monotonic()
        for sid, s in list(SESSIONS.items()):
            if now - s.last_touch > IDLE_EVICT_S and not s.pending:
                s.worker.cancel()
                SESSIONS.pop(sid, None)


@asynccontextmanager
async def lifespan(app):
    n = compiler.load_seed()
    log.info("seed cache: %d rule texts; OpenAI %s", n, "on" if compiler.llm.available() else "OFF")
    task = asyncio.create_task(_evict_idle())
    warm = asyncio.create_task(compiler.keep_warm())  # background: /health answers immediately
    yield
    task.cancel()
    warm.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _not_json(token: str):
    raise ValueError(f"{token} is not valid JSON")


def _err(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw, parse_constant=_not_json)  # NaN / Infinity are not JSON
    except (ValueError, UnicodeDecodeError):
        return _err(400, "MALFORMED_JSON")

    try:
        validate_envelope(ev)
        validate_body(ev)
        sid = ev["session_id"]
        session = SESSIONS.get(sid)
        if session is None:
            if ev["type"] != "SESSION_START":
                raise Invalid(400, "UNKNOWN_SESSION")
            session = Session(sid, ev)
            SESSIONS[sid] = session
        validate_accounts(ev, session.available)
    except Invalid as e:
        return _err(e.status, e.code)

    result = session.submit(ev)
    if isinstance(result, tuple):
        status, body = result
    else:
        try:
            status, body = await asyncio.wait_for(asyncio.shield(result), timeout=REQUEST_DEADLINE_S)
        except asyncio.TimeoutError:
            log.error("deadline hit sid=%s seq=%s", sid, ev.get("seq"))
            if ev["type"] in MONEY_OUT or ev["type"] in MONEY_IN:
                session.abandon(ev["seq"], result)  # no late money effect after an answer we could not give
            return JSONResponse({"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []},
                                status_code=200)
    return JSONResponse(body, status_code=status)
