# Night Watch — BYTE CITY AI Hackathon (RUET CSE Fest 2K27)

A real-time bank rule engine. `GET /health`, `POST /decide`.

## How it works
- **Ordering** (`app/session.py`): one worker per night processes events strictly in `seq` order. A missing seq is given up after `gap_timeout_ms`; a late copy then gets `409 STALE_SEQ`. Duplicates return the stored answer; a changed payload gets `409 PAYLOAD_MISMATCH` (`received_at` is ignored in that comparison).
- **Ledger + pipeline** (`app/session.py`): money in, frozen, funds, rules, hold capacity per Dhaka hour, freeze, apply. Holds reserve; analyst verdicts release (FRAUD) or capture (LEGIT, crediting INTERNAL payees). A FRAUD verdict on a transfer marks its payee as confirmed fraud.
- **Facts** (`app/keywords.py`, `app/features.py`): the whole keyword table as data. One generic engine computes count / sum / max / distinct / latest / minutes-since features over inclusive `[t-W, t]` windows using `ts`.
- **Rules** (`app/engine.py`): strict JSON typing, missing is false except for `is_missing`, NFC + lowercase `contains_any`, priority then id order, stop flag. When several rules match, the most severe decision wins (DECLINE > HOLD > APPROVE), and reasons are kept in evaluation order.
- **Compiler** (`app/compiler/`): English rule text goes to an OpenAI strong model and a fast model in parallel, using Structured Outputs with a schema that only allows real keywords. Each result is validated and checked against the numbers and quoted strings in the text, with one repair retry. The outcome words (decision, reason, freeze, stop) are read deterministically and override the model. Results are cached by text hash; `compiled_cache.json` is a seed cache. Customer data is never sent to OpenAI, only rule text.

## Run locally
```
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --workers 1
python -m tests.replay ../BYTECITY_AIHackathon_RUET_CSEFEST_2K27/Night_Watch_Night_0.json
python -m tests.test_edges
python -m tests.compile_check      # needs OPENAI_API_KEY
```

## Compiler safety net
- gpt-4.1 and gpt-4.1-mini translate every new rule text in parallel. If both answers are clean and equal, the rule is accepted. If they differ, one tie-break call sees both candidates and decides. If only one is clean (the other failed, was rate limited (429, then skipped for `retry-after`) or wasn't back within `COMPILE_AGREE_S` = 4 s), that one is used.
- Deterministic checks on every answer: every number in the text is used, every window in a feature name is said in the text, quoted strings are copied, no invented values. A deterministic **repair** swaps a feature for its one sibling when the window or the "this event counts" flag disagrees with the text.
- If OpenAI is down or both models are rate limited, `app/compiler/parser.py` compiles the convention-following phrasings itself (about 55% of 364 test texts exact; a final trust check (every number used, every negation kept, no dropped bounds) makes it refuse rather than guess).
- OpenAI is re-warmed after 4 idle minutes, so the prompt cache stays hot for the whole 48 h.

## Aggregation switches (env)
How several matching non-stop rules combine is not stated in the PDFs. Defaults: `NW_AGGREGATION=severity` (DECLINE > HOLD > APPROVE), `NW_REASONS_FROM=matched` (reasons of all matched rules, in order), `NW_KEEP_NONE_REASON=0`. Alternatives: `first` | `last`, `decisive` (only reasons of rules with the final decision), `1`. Change them in the Render dashboard; no code change is needed.

## Tests
```
python -m tests.test_edges                    # 46 ledger / ordering / validation / 422 checks
python -m tests.replay <night.json> [--url]   # Night 0 replay
python -m tests.compile_check compiled_cache.json tests/paraphrases.json   # live OpenAI, 15 cases
python -m tests.stress run | parser           # 60 generated paraphrases (LLM path / fallback parser)
python -m tests.latency --url http://127.0.0.1:8000
```

## Deploy (Render)
`render.yaml`: Singapore, Starter plan, one instance, one worker, health check `/health`. Set `OPENAI_API_KEY` in the dashboard.
Env: `OPENAI_MODEL` (default gpt-4.1), `OPENAI_MODEL_FAST` (default gpt-4.1-mini), `COMPILE_BUDGET_S` (default 6.5).
