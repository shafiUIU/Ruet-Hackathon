# Night Watch — Byte City AI Hackathon (RUET CSE Fest 2K27, Mission 01)

Real-time bank fraud rule engine implementing the Night Watch HTTP API specification (`GET /health` and `POST /decide`).

- **Deployed Service URL:** `https://ruet-hackathon-u437.onrender.com`
- **Health Check:** `GET https://ruet-hackathon-u437.onrender.com/health` → `{"status":"ok"}`

## Architecture

The language model handles only spoken-English rule compilation; every request validation, sequencing step, ledger update, feature calculation, and condition evaluation is 100% deterministic code.

```text
POST /decide
  └─► Strict JSON & schema validator (app/validation.py) ──► 400 (no state change, seq untouched)
        └─► Per-session sequencer (app/session.py)
              ├─► Processed/in-flight duplicate ───────────► Exact cached response
              ├─► Conflicting payload for existing seq ────► 409 PAYLOAD_MISMATCH
              ├─► Late event past gap timeout ─────────────► 409 STALE_SEQ
              └─► Strict seq-order worker
                    ├─► SESSION_START / RULES_UPDATE ──────► LLM Rule Compiler + Guardrails (app/compiler.py, app/llm.py)
                    ├─► ANALYST_VERDICT / BENEFICIARY_ADD ─► Hold release/capture, confirmed fraud, beneficiary index
                    └─► Money events ──────────────────────► 7-step Bank Pipeline + Deterministic Engine (app/engine.py)
```

### Key Components

1. **Strict Input Validation (`app/validation.py`)**
   - Parses raw request bytes (rejecting malformed JSON, non-finite numbers, and non-objects).
   - Enforces exact envelope, timestamp (`YYYY-MM-DDTHH:MM:SS+06:00`), enum, strict integer (`bool != int`), and nested-block rules (including `counterparty.first_seen` key presence with nullable value, while ignoring unlisted extra fields).
   - Emits exact `400` error codes (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`) without mutating state or consuming a `seq` slot.

2. **Per-Session Sequencer, Concurrency & Ledger (`app/session.py`)**
   - Each `session_id` owns completely isolated state and a lazy async worker that processes events in strict `seq` order, eliminating race conditions and double-spends under rush-hour bursts.
   - Buffers out-of-order waves and drains them immediately once earlier `seq`s arrive; skips dropped slots after `config.gap_timeout_ms` and returns `409 STALE_SEQ` to late copies.
   - Deduplicates both completed and in-flight events (returning the exact original response even after rule/balance changes) and returns `409 PAYLOAD_MISMATCH` on conflicting payloads.
   - Implements the complete 7-step decision pipeline: money-in crediting (even on frozen accounts), freeze checks, balance checks, rule engine, per-Dhaka-hour analyst hold capacity (`HOLD_CAPACITY_EXCEEDED`), irreversible `FREEZE` actions, `INTERNAL` transfer receiver crediting, and `ANALYST_VERDICT` hold releases/captures + `counterparty.confirmed_fraud` tracking.

3. **Deterministic Keyword Table, Feature Engine & AST Evaluator (`app/keywords.py`, `app/engine.py`)**
   - Single source of truth for all **36 `event.*` fields**, **8 built-in facts**, and **49 windowed/history features** (including inclusive `[t - W, t]` window boundaries, `include_current` flags, `last` latest-event semantics, and missing-key handling).
   - Strict JSON-type operator engine (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any` with Unicode NFC normalization and lower-casing, `is_missing`, `all`, `any`, `not`) where `bool != int`, missing facts evaluate `false` for all operators except `is_missing`, and arbitrary-precision integers are preserved.
   - Evaluates enabled rules in ascending `(priority, id)` code-point order, obeys `stop`, combines matched decisions by severity (`DECLINE > HOLD > APPROVE`), collects deduplicated `reason_codes` in evaluation order, and reports `facts` strictly for built-ins and features referenced by enabled rules.

4. **LLM Rule Compiler with Guardrails & Dynamic Model Failover (`app/compiler.py`, `app/llm.py`)**
   - Compiles enabled English rules into exact JSON ASTs in a single `temperature=0`, JSON-mode call using a compact pipe-delimited keyword table and rule-text cache (avoiding redundant LLM calls across sessions/updates).
   - **Deterministic guardrails** check every compiled rule against Rule Language §1.7 before accepting: exact keyword names (with close-match suggestions), explicit `unknown.<slug>` handling for intentionally undefined concepts, outcome cross-checks (`decision`, `reason`, `freeze`, `stop`), verbatim quoted literals (including Bangla), grounded integers, enum typing, fact-as-value prevention, and explicit type-mismatch preservation (`"the number N"`, `"the boolean X"`).
   - **Partial-success repair** preserves valid rules and retries only failing rule(s) once within the 6.8 s compilation budget.
   - **Dynamic provider & model failover**: pre-discovers live available models from both Groq (`/openai/v1/models`) and Google Gemini (`/v1beta/models`) at startup, ranks fast JSON-capable models first (with `thinkingBudget: 0` on Gemini 3.x Flash models), tracks per-model cooldowns on `404`/`429`/`5xx`, and automatically fails over across available models and providers.

## Environment Variables

Copy `.env.example` to `.env` for local runs (or configure in Render's **Environment** tab; never commit `.env`):

| Variable | Default | Description |
|---|---|---|
| `PROVIDER_ORDER` | `groq,groq,gemini` | Comma-separated failover order (repeating a provider tries its next slot/key). |
| `GROQ_API_KEY` | *(required)* | Primary Groq API key (or use `GROQ_API_KEY1` / `GROQ_API_KEY2` / `GROQ_API_KEY3` for multi-account headroom). |
| `GROQ_MODEL1` / `2` / `3` | `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b` | Preferred Groq models; live models are also discovered dynamically via `/models`. |
| `GROQ_REASONING_EFFORT` | `low` | Keeps `gpt-oss` reasoning compact and fast. |
| `GEMINI_API_KEY` | *(optional fallback)* | Google Gemini API key (or `GEMINI_API_KEY1` / `2` / `3`). |
| `GEMINI_MODEL` | `auto` | Dynamically selects and fails over across live Gemini models (`gemini-3.5-flash`, `gemini-3.6-flash`, etc.). |
| `COMPILE_BUDGET_SECONDS` | `6.8` | Total compilation budget per `SESSION_START` / `RULES_UPDATE` (under the 8 s grader timeout). |
| `LLM_ATTEMPT_TIMEOUT_SECONDS` | `4.5` | Per-provider-call timeout before failover. |
| `LLM_CONNECT_TIMEOUT_SECONDS` | `2.0` | Connection timeout per provider call. |
| `MAX_SESSIONS` | `2000` | Cap on completed sessions retained in memory before oldest-ended eviction. |

## Setup & Local Run

Requires Python 3.11+.

```powershell
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
# Fill in GROQ_API_KEY (and optionally GEMINI_API_KEY) in .env
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Testing

Run the automated test suite (**19 tests** covering Night 0 with OOO wave `[4, 3]`, all 8 built-ins, all 49 features, strict operators, 30-request concurrency rush, gap timeout + `STALE_SEQ`, `PAYLOAD_MISMATCH`, session isolation, all `400` codes, compiler guardrails, partial repair, `422` preservation, and dynamic Gemini model discovery/failover):

```powershell
python -m pytest -v
```

Replay the official Night 0 practice file against a local or deployed server:

```powershell
python tools/replay_night.py http://127.0.0.1:8000
python tools/replay_night.py https://ruet-hackathon-u437.onrender.com
```

## Docker & Render Deployment

```powershell
docker build -t night-watch .
docker run --rm --env-file .env -p 8000:8000 night-watch
```

On **Render**:
1. Connect this GitHub repository as a **Docker Web Service** (or Blueprint using `render.yaml`), single instance (`--workers 1` is enforced in `Dockerfile` so per-session memory stays consistent).
2. Add your API keys and environment variables in Render's **Environment** tab (`PORT` is injected automatically by Render).
3. Verify `GET /health` returns `{"status":"ok"}` and run `python tools/replay_night.py https://<your-service>.onrender.com`.

## Tech Stack, Credits & AI Tools Disclosure

- **Language & Libraries**: Python 3.12+, [FastAPI](https://fastapi.tiangolo.com/), [Uvicorn](https://www.uvicorn.org/), [HTTPX](https://www.python-httpx.org/), [Pytest](https://pytest.org/).
- **Hosting**: [Render](https://render.com/) (Docker web service).
- **LLM APIs & Models**:
  - [Groq Cloud API](https://groq.com/) (`openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`, discovered dynamically)
  - [Google Gemini API](https://ai.google.dev/) (dynamic model discovery & failover across live Gemini 3.x Flash / Flash-Lite models)
- **AI Coding Assistants Used** *(per Byte City Rulebook §4.1)*: Google Antigravity (Claude and Gemini models) was used during the live build window to assist with architecture design, implementation, guardrail validation, and test authoring. All submitted code was written and verified during the event.
