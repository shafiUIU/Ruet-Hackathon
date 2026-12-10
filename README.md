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
                    ├─► SESSION_START / RULES_UPDATE ──────► LLM Rule Compiler + Guardrails + §1.7 Fallback
                    ├─► ANALYST_VERDICT / BENEFICIARY_ADD ─► Hold release/capture, confirmed fraud, beneficiary index
                    └─► Money events ──────────────────────► 7-step Bank Pipeline + Deterministic Engine (app/engine.py)
```

### Key Components

1. **Strict Input Validation (`app/validation.py`)**
   - Parses raw request bytes with strict JSON checks: rejects malformed syntax, duplicate JSON keys, non-finite numbers (`NaN`/`Infinity`), lone UTF-16 surrogates (`\ud800`), and non-objects as `400 MALFORMED_JSON`.
   - Enforces exact envelope, strict `+06:00` timestamp (`YYYY-MM-DDTHH:MM:SS+06:00`), enum, strict integer (`bool != int`), non-whitespace ID, duplicate `rule.id`/`account_id`, and nested-block rules (including `counterparty.first_seen` key presence with nullable value).
   - Strips `received_at` and all unlisted extra fields via `sanitize_event()` before storage, history recording, or rule evaluation (§7.2).
   - Emits exact `400` error codes (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`) without mutating state or consuming a `seq` slot.

2. **Per-Session Sequencer, Concurrency & Ledger (`app/session.py`)**
   - Each `session_id` owns completely isolated state and a lazy async worker that processes events in strict `seq` order, eliminating race conditions and double-spends under rush-hour bursts.
   - Buffers out-of-order waves and drains them immediately once earlier `seq`s arrive; skips dropped slots after `min(config.gap_timeout_ms / 1000.0, 5.5)` seconds and returns `409 STALE_SEQ` to late copies.
   - Deduplicates both completed and in-flight events using the raw payload excluding `received_at` (returning the exact original response even after rule/balance changes) and returns `409 PAYLOAD_MISMATCH` on any payload difference (including omitted `"memo"` vs `"memo": null`).
   - Retains ended sessions in memory (`MAX_SESSIONS=0` disables eviction) so late duplicates after `SESSION_END` always return their stored responses, and advances the cursor safely if an unexpected worker error occurs.
   - Implements the complete 7-step decision pipeline: money-in crediting (even on frozen accounts), freeze checks, balance checks, rule engine, per-Dhaka-hour analyst hold capacity (`HOLD_CAPACITY_EXCEEDED`), irreversible `FREEZE` actions, `INTERNAL` transfer receiver crediting, and `ANALYST_VERDICT` hold releases/captures + `counterparty.confirmed_fraud` tracking.

3. **Deterministic Keyword Table, Feature Engine & AST Evaluator (`app/keywords.py`, `app/engine.py`)**
   - Single source of truth for all **36 `event.*` fields**, **8 built-in facts**, and **49 windowed/history features** (including inclusive `[t - W, t]` window boundaries, `include_current` flags, `last` latest-event semantics, and missing-key handling).
   - Strict JSON-type operator engine (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any` with Unicode NFC normalization and lower-casing, `is_missing`, `all`, `any`, `not`) where `bool != int`, missing facts evaluate `false` for all operators except `is_missing`, and arbitrary-precision integers are preserved.
   - Evaluates enabled rules in ascending `(priority, id)` code-point order, obeys `stop`, combines matched decisions by severity (`DECLINE > HOLD > APPROVE`), collects deduplicated `reason_codes` **only from matched rules whose decision equals the winning rule-engine decision**, and reports `facts` strictly for built-ins and features referenced by enabled rules.

4. **LLM Rule Compiler with Guardrails, Dynamic Failover & §1.7 Fallback (`app/compiler.py`, `app/llm.py`, `app/fallback_parser.py`)**
   - Compiles enabled English rules into exact JSON ASTs in a single `temperature=0`, JSON-mode call using a compact pipe-delimited keyword table and rule-text cache (avoiding redundant LLM calls across sessions/updates).
   - **Deterministic guardrails** check every compiled rule before accepting: exact keyword names (with close-match suggestions), explicit `unknown.<slug>` handling for intentionally undefined concepts, strict 5-level AST nesting limit, outcome cross-checks (`decision`, `reason`, `freeze`, `stop`), verbatim quoted literals (including Bangla), grounded integers, enum typing, fact-as-value prevention, and explicit type-mismatch preservation (`"the number N"`, `"the boolean X"`, `'the string "X"'`).
   - **Partial-success repair** preserves valid rules and retries only failing rule(s) once within the `5.4 s` compilation budget.
   - **Dynamic multi-key & multi-model failover**: supports rotating multiple Groq and Gemini API keys (`GROQ_API_KEY1`/`2`, `GEMINI_API_KEY1`/`2`) across `PROVIDER_ORDER`, pre-discovers live available models from both Groq (`/openai/v1/models`) and Google Gemini (`/v1beta/models`) at startup (disabling thinking overhead on Gemini 3.x Flash models), tracks per-model cooldowns on `404`/`429`/`5xx`, and fails over automatically.
   - **Emergency deterministic §1.7 fallback (`app/fallback_parser.py`)**: if all LLM providers rate-limit or hit the timeout budget, compiles standard §1.7 English rules deterministically (with smart-quote/NBSP normalization) and validates them through the same guardrails, avoiding unnecessary `422` errors while still returning `422 COMPILATION_FAILED` on genuinely uncompilable/nonsense text.

## Environment Variables

Copy `.env.example` to `.env` for local runs (or configure in Render's **Environment** tab; never commit `.env`):

| Variable | Current / Default | Description |
|---|---|---|
| `PROVIDER_ORDER` | `groq,groq,groq,gemini,gemini,gemini` *(default: `groq,groq,gemini`)* | Comma-separated failover chain. Repeating a provider cycles through its configured keys and models. |
| `GROQ_API_KEY` | *(fallback key)* | Single-key fallback if `GROQ_API_KEY1`/`2`/`3` are unset. |
| `GROQ_API_KEY1` / `GROQ_API_KEY2` | *(multi-account keys)* | Multiple Groq API keys rotated across `groq` slots in `PROVIDER_ORDER` for higher rate-limit headroom. |
| `GROQ_MODEL1` / `2` / `3` | `openai/gpt-oss-120b`, `llama-3.3-70b-versatile` / `openai/gpt-oss-20b` | Preferred Groq models per slot; live models are also discovered dynamically via `/models` (filtering out unavailable models). |
| `GROQ_REASONING_EFFORT` | `low` | Keeps `gpt-oss` reasoning compact and fast. |
| `GEMINI_API_KEY` | *(fallback key)* | Single-key fallback if `GEMINI_API_KEY1`/`2`/`3` are unset. |
| `GEMINI_API_KEY1` / `GEMINI_API_KEY2` | *(multi-account keys)* | Multiple Gemini API keys rotated across `gemini` slots in `PROVIDER_ORDER`. |
| `GEMINI_MODEL` | `auto` | Dynamically selects and fails over across live Gemini models (`gemini-3.5-flash`, `gemini-3.6-flash`, etc.). |
| `COMPILE_BUDGET_SECONDS` | `5.4` | Total compilation budget per `SESSION_START` / `RULES_UPDATE` (leaves headroom under the 8 s grader timeout). |
| `LLM_ATTEMPT_TIMEOUT_SECONDS` | `3.6` | Per-provider-call timeout before failing over. |
| `LLM_CONNECT_TIMEOUT_SECONDS` | `2.0` | Connection timeout per provider call. |
| `MAX_SESSIONS` | `0` | `0` disables session eviction so late duplicates after `SESSION_END` always return their stored responses. |

## Setup & Local Run

Requires Python 3.11+.

```powershell
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
# Fill in GROQ_API_KEY / GROQ_API_KEY1..2 and GEMINI_API_KEY / GEMINI_API_KEY1..2 in .env
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Testing & Operations

Run the automated test suite (covers Night 0 with OOO wave `[4, 3]`, all 8 built-ins, all 49 features, strict operators, 30-request concurrency rush, gap timeout + `STALE_SEQ`, `PAYLOAD_MISMATCH`, session isolation, all `400` codes, lone surrogates, unlisted-field stripping, compiler guardrails, partial repair, 5-level nesting cap, `422` preservation, emergency §1.7 fallback, and dynamic Gemini model discovery/failover):

```powershell
python -m pytest -v
```

Replay the official Night 0 practice file against a local or deployed server:

```powershell
python tools/replay_night.py http://127.0.0.1:8000
python tools/replay_night.py https://ruet-hackathon-u437.onrender.com
```

Verify Section 6.2 & Section 12 timing and 30-request rush-hour concurrency:

```powershell
python tools/test_timing_rush.py https://ruet-hackathon-u437.onrender.com
```

Keep Render free-tier hosting warm during the 48-hour evaluation window:

```powershell
python tools/keep_warm.py https://ruet-hackathon-u437.onrender.com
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
  - [Groq Cloud API](https://groq.com/) (multi-key rotation & dynamic model discovery across live models including `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`)
  - [Google Gemini API](https://ai.google.dev/) (multi-key rotation & dynamic model discovery/failover across live Gemini 3.x Flash / Flash-Lite models)
- **AI Coding Assistants Used** *(per Byte City Rulebook §4.1)*: Google Antigravity (Claude and Gemini models) was used during the live build window to assist with architecture design, implementation, guardrail validation, and test authoring. All submitted code was written and verified during the event.
