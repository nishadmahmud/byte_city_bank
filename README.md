# Night Watch

A real-time rule engine for Byte City Bank, built for the BYTE CITY AI Hackathon (RUET CSE Fest 2K27).

The service receives every event of many simulated banking nights, puts each night back in order, keeps the
night's balances, holds and freezes, turns the risk desk's English fraud rules into exact rules, and returns
one correct decision for every event within 8 seconds.

It exposes two endpoints:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Returns `{"status":"ok"}` |
| `POST` | `/decide` | Takes one event, returns one decision |

## Architecture

```mermaid
flowchart LR
    G["Grader<br/>many nights at once"] -->|"POST /decide"| API

    subgraph Render["Render web service: 1 instance, 1 worker"]
        API["main.py<br/>parse, validate, route"] --> SESS["session.py<br/>one ordered queue per night"]
        SESS --> PIPE["Decision pipeline<br/>ledger, holds, freezes"]
        PIPE --> ENG["engine.py<br/>evaluate compiled rules"]
        ENG --> FEAT["features.py + keywords.py<br/>facts and features from history"]
        SESS -->|"rule text on SESSION_START<br/>and RULES_UPDATE"| COMP["compiler/<br/>English to exact rule"]
        COMP --> CACHE[("Cache<br/>memory, seed file, disk")]
    end

    COMP -->|"rule text only"| OAI["OpenAI<br/>gpt-4.1 and gpt-4.1-mini"]
```

All state for a night lives in memory inside one process. That is why the service runs exactly one worker and
one instance: a second copy would split a night's state.

Only the English text of the rules is ever sent to OpenAI. Customer data, memos and balances never leave the
service.

## How one event is handled

```mermaid
sequenceDiagram
    participant G as Grader
    participant M as main.py
    participant S as Night queue
    participant C as Compiler
    participant P as Pipeline

    G->>M: POST /decide
    M->>M: JSON and field checks (400 on error)
    M->>S: submit(seq)
    alt duplicate seq, same payload
        S-->>M: stored response
    else duplicate seq, other payload
        S-->>M: 409 PAYLOAD_MISMATCH
    else seq already given up
        S-->>M: 409 STALE_SEQ
    else new seq
        Note over S: waits until every lower seq is done,<br/>or gives a missing seq up after gap_timeout_ms
        opt SESSION_START or RULES_UPDATE
            C-->>S: compiled ruleset (started on arrival)
        end
        S->>P: process in seq order
        P-->>S: response, stored under its seq
        S-->>M: response
    end
    M-->>G: JSON response (within 7.6 s)
```

Rule translation starts as soon as a `SESSION_START` or `RULES_UPDATE` arrives, even if it is waiting for an
earlier seq, so its translation time overlaps the wait.

The gap timeout counts from the arrival of the earliest event that is waiting, so a run of several missing seqs is
given up together after one gap instead of one gap after another. A copy of an event that is still being processed
waits for the same answer. A money event that could not be answered before the request deadline is dropped, so it
never changes a balance after the reply.

## Decision pipeline for money events

```mermaid
flowchart TD
    E["New money event"] --> IN{"Money in?<br/>salary or remittance"}
    IN -->|yes| CR["Credit, APPROVE, NONE"]
    IN -->|no| FR{"Account frozen?"}
    FR -->|yes| DF["DECLINE, ACCOUNT_FROZEN"]
    FR -->|no| FU{"Available balance<br/>lower than amount?"}
    FU -->|yes| DI["DECLINE, INSUFFICIENT_FUNDS"]
    FU -->|no| RU["Rule engine:<br/>enabled rules by priority, then id"]
    RU --> HC{"HOLD and this hour's<br/>capacity used up?"}
    HC -->|yes| AP["APPROVE, HOLD_CAPACITY_EXCEEDED"]
    HC -->|no| FZ{"DECLINE and a matched<br/>DECLINE rule freezes?"}
    AP --> FZ
    FZ -->|yes| FA["FREEZE action, account frozen"]
    FZ -->|no| AY["No action"]
    FA --> AM["Apply money effect,<br/>set balance_after, store response"]
    AY --> AM
    CR --> AM
    DF --> AM
    DI --> AM
```

- APPROVE debits, HOLD reserves, DECLINE changes nothing.
- An analyst verdict on an open hold either releases it (FRAUD) or captures it (LEGIT). LEGIT on an INTERNAL
  transfer also credits the receiving account.
- A FRAUD verdict on any transfer marks its payee as confirmed fraud for the rest of the night.
- Non-money events always get the plain ACK.

## Rule compiler

```mermaid
flowchart TD
    T["Rule text"] --> K{"In cache?"}
    K -->|yes| OUT["Compiled rule"]
    K -->|no| BOTH["gpt-4.1 and gpt-4.1-mini in parallel<br/>strict schema: only real keywords"]
    BOTH --> FIX["Each answer:<br/>outcome words read by code, deterministic repair, checks"]
    FIX --> AG{"Both clean<br/>and equal?"}
    AG -->|yes| OUT
    AG -->|"both clean, different"| JD["One tie-break call<br/>that sees both answers"]
    JD --> OUT
    AG -->|"only one clean"| OUT
    AG -->|"none clean"| RT["One retry with the problems listed"]
    RT -->|"valid"| OUT
    RT -->|"nothing valid, OpenAI down<br/>or rate limited"| PA["Deterministic parser"]
    PA -->|"sure"| OUT
    PA -->|"not sure"| F["422 COMPILATION_FAILED"]
    OUT --> SAVE["Saved to cache"]
```

What keeps translations correct:

- **Strict schema.** The model can only name facts that exist in the keyword table. Anything the table does not
  define becomes a fact that is always missing, as the spec requires.
- **Outcome by code.** Decision, reason, freeze and stop are read from the fixed outcome words with regular
  expressions and override the model.
- **Checks on every answer.** Every number in the text must be used and no other number may appear. Every
  window in a feature name must be said in the text. Quoted values must be copied exactly. Values of fixed lists
  (event types, rails, segments) must be real codes.
- **Deterministic repair.** If the model picks a feature with the wrong window, or the wrong "this event counts"
  flag, and exactly one sibling feature fits the text, the sibling is used. If the model changes the case of a
  quoted value, the text's exact spelling is put back.
- **Two models must agree.** When they disagree, a third call compares both answers.
- **Fallback parser.** `app/compiler/parser.py` handles the desk's conventional phrasings in about 1 ms. It runs
  only when OpenAI cannot answer, and it refuses rather than guesses: it rejects its own answer if a number, a
  bound or a negation from the text is missing.

Rate limits: a model that returns HTTP 429 is skipped for the wait time OpenAI gives (at most 20 s), and the
other model takes over. If both are limited, the parser answers. At most 48 OpenAI calls run at once, the same
text is never translated twice at the same time, and every result is cached. Incoming requests are never
throttled.

Speed: a background call keeps OpenAI's prompt cache warm, every 4 idle minutes, for the whole evaluation
window. A new ruleset usually compiles in 1.5 to 3 s. A ruleset seen before takes a few milliseconds.

## Facts and features

`app/keywords.py` holds the whole keyword table as data: every event field, every built-in fact and every
feature, with its event types, filter, key, window and whether the current event counts. `app/features.py`
computes any feature from that description, so there is no hand-written code per feature.

- History is every valid, non-duplicate event already processed in the night, in seq order.
- A window of W minutes covers `[t - W, t]` on the event's `ts`, both ends included.
- A past event counts only if it shares the feature's key (account, customer, card, device or payee).
- Facts are computed lazily, only for keywords an enabled rule reads, and echoed in `facts` with `null` for a
  missing value.

## Rule evaluation

`app/engine.py`:

- Rules run by priority, then by id in code-point order. Disabled rules are skipped completely.
- A matching rule with stop ends evaluation.
- Types are strict: booleans are not numbers, and strings compare exactly.
- A missing fact, or one of the wrong type, makes a leaf false. `is_missing` is the only exception.
- `contains_any` compares after Unicode NFC normalization and lower-casing.

When several rules match and none of them stops evaluation, the organisers confirmed (10 December) how they
combine:

- The strictest decision wins: DECLINE, then HOLD, then APPROVE.
- `reason_codes` holds the reasons of only the matched rules whose decision is the winning one, in evaluation
  order.
- `matched_rules` still lists every matched rule, in evaluation order.

These are the defaults. Three environment variables can change them without a code change:

| Variable | Default | Options |
|---|---|---|
| `NW_AGGREGATION` | `severity` | `severity`, `first`, `last` |
| `NW_REASONS_FROM` | `decisive` | `decisive` (rules with the winning decision), `matched` (all matched rules) |
| `NW_KEEP_NONE_REASON` | `0` | `1` keeps `NONE` next to other reasons |

## Project layout

```
app/
  main.py          HTTP endpoints, request deadline
  validate.py      400 checks: JSON, fields, types, enums, dates, accounts
  session.py       per-night ordering, gap timeout, duplicates, ledger, pipeline, verdicts
  engine.py        rule evaluation and aggregation
  features.py      facts and features from the night's history
  keywords.py      the keyword table as data
  util.py          timestamps, Dhaka clock, strict JSON typing
  compiler/
    __init__.py    cache, model calls, agreement, rate limits, keep-warm
    llm.py         OpenAI prompt and strict JSON schema
    check.py       validation, sanity checks, deterministic repair
    outcome.py     decision, reason, freeze and stop from the outcome words
    parser.py      deterministic fallback parser
compiled_cache.json  seed translations (Night 0 rules)
render.yaml          Render deployment
tests/               test tools and data (below)
```

## Run locally

```
pip install -r requirements.txt
uvicorn app.main:app --port 8000 --workers 1
```

Put `OPENAI_API_KEY=...` in a `.env` file in this folder (it is ignored by git), or set it in the environment.

## Tests

| Command | What it checks |
|---|---|
| `python -m tests.test_edges` | 74 checks: validation, ordering, duplicates, ledger, holds, verdicts, freezes, 422 handling |
| `python -m tests.replay <night.json> [--url URL] [--sessions N]` | Replays a night file and compares every response |
| `python -m tests.cases [--url URL]` | Runs a case file of nights with expected responses |
| `python -m tests.compile_check compiled_cache.json tests/paraphrases.json` | Live translation of known rules |
| `python -m tests.stress run` | Translation of generated rule texts (`STRESS_FILE` picks the set) |
| `python -m tests.stress parser` | The fallback parser on the same texts |
| `python -m tests.latency --url URL` | Latency report: p50, p90, p95, max |

Current results:

- Night 0: every response exact, alone and as 30 nights at once.
- Edge checks: 74 of 74.
- Translation of known rules: 15 of 15.
- Generated texts: 142 of 152 in eight wording styles. The remaining 10 are generator mistakes or rules that
  behave the same.

The stress and latency tests call OpenAI heavily and share its rate limits with the live service. Do not run
them during the evaluation window.

## Deploy on Render

`render.yaml` describes the service: Singapore region, Starter plan, one instance, one worker, health check on
`/health`, auto-deploy off.

| Variable | Value |
|---|---|
| `OPENAI_API_KEY` | your key, set in the Render dashboard only |
| `PYTHON_VERSION` | `3.12.7` |
| `OPENAI_MODEL` | `gpt-4.1` |
| `OPENAI_MODEL_FAST` | `gpt-4.1-mini` |
| `COMPILE_BUDGET_S` | `6.5` (most time spent translating one ruleset) |
| `COMPILE_AGREE_S` | `4.0` (how long to wait for both models) |
