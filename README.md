# Night Watch — Byte City AI Hackathon (RUET CSE Fest 2K27, Mission 01)

Real-time bank fraud rule engine implementing the Night Watch HTTP API specification (`GET /health` and `POST /decide`).

- **Deployed Service URL:** `https://ruet-hackathon-u437.onrender.com`
- **Health Check:** `GET https://ruet-hackathon-u437.onrender.com/health` → `{"status":"ok"}`
- **Endpoints:** `GET /health` (`HEAD /health`, `GET /`, `HEAD /`) and `POST /decide` (`POST /decide/`)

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
   - Preserves the raw payload excluding `received_at` (`canonical_payload()`) for exact duplicate vs `409 PAYLOAD_MISMATCH` checks, while stripping `received_at` and unlisted extra fields via `sanitize_event()` before storage, history recording, or rule evaluation (§7.2).
   - Emits exact `400` error codes (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`) without mutating state or consuming a `seq` slot.

2. **Per-Session Sequencer, Concurrency & Ledger (`app/session.py`)**
   - Each `session_id` owns completely isolated state and a lazy async worker that processes events in strict `seq` order, eliminating race conditions and double-spends under rush-hour bursts.
   - Buffers out-of-order waves and drains them immediately via `asyncio.Event` once earlier `seq`s arrive; skips dropped slots after `min(config.gap_timeout_ms / 1000.0, 5.5)` seconds and returns `409 STALE_SEQ` to late copies.
   - Deduplicates both completed and in-flight events (returning the exact original response even after rule/balance changes) and returns `409 PAYLOAD_MISMATCH` on any payload difference (including omitted `"memo"` vs `"memo": null`).
   - Retains ended sessions in memory by default (`MAX_SESSIONS=0` disables eviction) so late duplicates after `SESSION_END` always return their stored responses, and advances the cursor safely if an unexpected worker error occurs.
   - Implements the complete 7-step decision pipeline: money-in crediting (even on frozen accounts), freeze checks, balance checks, rule engine, per-Dhaka-hour analyst hold capacity (`HOLD_CAPACITY_EXCEEDED`), irreversible `FREEZE` actions, `INTERNAL` transfer receiver crediting, and `ANALYST_VERDICT` hold releases/captures + `counterparty.confirmed_fraud` tracking.

3. **Deterministic Keyword Table, Feature Engine & AST Evaluator (`app/keywords.py`, `app/engine.py`)**
   - Single source of truth for all **36 `event.*` fields**, **8 built-in facts**, and **49 windowed/history features** (including inclusive `[t - W, t]` window boundaries, `include_current` flags, `last` latest-event semantics, and missing-key handling).
   - Strict JSON-type operator engine (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any` with Unicode NFC normalization and lower-casing, `is_missing`, `all`, `any`, `not`) where `bool != int`, missing facts evaluate `false` for all operators except `is_missing`, and arbitrary-precision integers are preserved.
   - Evaluates enabled rules in ascending `(priority, id)` code-point order, obeys `stop`, combines matched decisions by severity (`DECLINE > HOLD > APPROVE`), collects deduplicated `reason_codes` **only from matched rules whose decision equals the winning rule-engine decision** (omitting `NONE` when non-`NONE` reasons exist), and reports `facts` strictly for built-ins and features referenced by enabled rules.

4. **LLM Rule Compiler with Guardrails, Dynamic Failover & §1.7 Fallback (`app/compiler.py`, `app/llm.py`, `app/fallback_parser.py`)**
   - Compiles enabled English rules into exact JSON ASTs in a single `temperature=0`, JSON-mode call using a compact pipe-delimited keyword table and rule-text cache (avoiding redundant LLM calls across sessions/updates).
   - **Deterministic guardrails** check every compiled rule before accepting: exact keyword names (with close-match suggestions), explicit `unknown.<slug>` validation (catching paraphrased existing keywords), strict 5-level AST nesting limit (`depth < 5`), outcome cross-checks (`decision`, `reason`, `freeze`, `stop`), `in`/`not_in` operator cross-checks, semicolon clause completeness checks, verbatim quoted literals (including Bangla), grounded integers, enum typing, fact-as-value prevention, and explicit type-mismatch preservation (`"the number N"`, `"the boolean X"`, `'the string "X"'`).
   - **Partial-success repair** preserves valid rules and retries only failing rule(s) once within the configured compilation budget (`5.4 s` default, clamped to `6.4 - wait_time` if preceded by an OOO gap wait).
   - **Dynamic multi-key & multi-model failover**: supports rotating multiple API keys per provider (`KEY`, `KEY1`..`KEY10`, or comma-separated `KEYS`) across `PROVIDER_ORDER`, pre-discovers live available models from Groq (`/openai/v1/models`) and Google Gemini (`/v1beta/models`) at startup (disabling thinking overhead on non-lite Gemini Flash models), tracks per-key SHA-256 tag cooldowns on `404`/`429`/`5xx`, tries up to 2 Groq models / 3 Gemini models per slot, and optionally fails over to OpenAI or OpenRouter.
   - **Emergency deterministic §1.7 fallback (`app/fallback_parser.py`)**: if all LLM providers rate-limit or hit the timeout budget, compiles standard §1.7 English rules deterministically (with smart-quote/NBSP normalization) and validates them through the same guardrails, avoiding unnecessary `422` errors while still failing fast with `422 COMPILATION_FAILED` on genuinely uncompilable/nonsense text.

## Setup & Local Run

Requires **Python 3.11+** (tested on Python 3.12 and 3.14; the Docker image uses `python:3.12-slim`) and at least one Groq or Gemini API key.

### 1. Clone the repository

```powershell
git clone https://github.com/shafiUIU/Ruet-Hackathon.git
cd Ruet-Hackathon
```

### 2. Create a virtual environment & install dependencies

**macOS / Linux:**
```bash
# Create virtual environment
python3 -m venv .venv

# Activate it
source .venv/bin/activate

# Install server dependencies
python -m pip install -r requirements.txt

# Install pytest
python -m pip install pytest

# Install httpx
python -m pip install httpx
```

**Windows (PowerShell):**
```powershell
# Create virtual environment
python -m venv .venv

# Activate it
.\.venv\Scripts\Activate.ps1

# Install server dependencies
python -m pip install -r requirements.txt

# Install pytest
python -m pip install pytest

# Install httpx
python -m pip install httpx
```

*(Alternatively, `python -m pip install -r requirements-dev.txt` installs `fastapi`, `uvicorn`, `httpx`, and `pytest` in one command, and `requirements.txt` is used for production-only installs.)*

### 3. Quick Test & Live Verification Commands

```bash
# Run tests
python -m pytest -v

# Health check
curl -i https://ruet-hackathon-u437.onrender.com/health

# Replay night test
python tools/replay_night.py https://ruet-hackathon-u437.onrender.com

# Timing rush test
python tools/test_timing_rush.py https://ruet-hackathon-u437.onrender.com
```

### 4. Configure environment variables (`.env`)

Copy `.env.example` to `.env` (git-ignored) and add your API key(s):

**Windows (PowerShell):**
```powershell
Copy-Item .env.example .env
```

**macOS / Linux:**
```bash
cp .env.example .env
```

Edit `.env` and fill in at least one provider key (`GROQ_API_KEY` / `GROQ_API_KEY1`..`2` / `GROQ_API_KEYS`, and optionally `GEMINI_API_KEY` / `GEMINI_API_KEY1`..`2` / `GEMINI_API_KEYS`). `app/config.py` loads `.env` automatically at startup without overwriting already-exported environment variables.

### 5. Start the local server

> **Important:** Always run with `--workers 1` because per-session night state (sequencer buffers, balances, holds, freezes, and cached responses) lives in process memory.

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```
*(Use `--host 0.0.0.0` if accessing the server from another machine or container.)*

### 6. Local smoke check

In a second terminal:

**Windows (PowerShell):**
```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

**macOS / Linux (or `curl.exe` on Windows):**
```bash
curl -i http://127.0.0.1:8000/health
```

Expected response: `HTTP 200` with `{"status":"ok"}`. Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

## Environment Variables

| Variable | Code Default (`app/config.py`) | Description |
|---|---|---|
| `PROVIDER_ORDER` | `groq,groq,groq,gemini,gemini,gemini,openai,openrouter` *(in `render.yaml`: `groq,groq,groq,gemini,gemini,gemini`)* | Comma-separated failover chain tried left-to-right. Repeating a provider cycles through its configured keys/models; any extra configured keys/providers are auto-appended. |
| `GROQ_API_KEY` / `GROQ_API_KEY1..10` / `GROQ_API_KEYS` | *(none)* | Single key, numbered keys, or comma-separated Groq API keys rotated across `groq` slots. |
| `GROQ_MODEL` / `GROQ_MODEL1..10` / `GROQ_FALLBACK_MODEL` | `auto` *(in `render.yaml` / `.env.example`: `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`)* | Preferred Groq models per slot; live models are also discovered dynamically via `/openai/v1/models`. |
| `GROQ_BASE_URL` | `https://api.groq.com/openai/v1` | Groq OpenAI-compatible API base URL. |
| `GROQ_REASONING_EFFORT` | `low` | Sets `reasoning_effort` on `gpt-oss` models to keep responses fast. |
| `GEMINI_API_KEY` / `GEMINI_API_KEY1..10` / `GEMINI_API_KEYS` | *(none)* | Single key, numbered keys, or comma-separated Gemini API keys rotated across `gemini` slots. |
| `GEMINI_MODEL` / `GEMINI_MODELS` | `auto` / *(empty)* | `auto` dynamically selects and fails over across live Gemini models via `/v1beta/models`; `GEMINI_MODELS` accepts optional comma-separated overrides. |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Google Gemini API base URL. |
| `OPENAI_API_KEY` / `OPENAI_API_KEY1..10` / `OPENAI_API_KEYS` | *(none)* | Optional OpenAI fallback keys. |
| `OPENAI_MODEL` / `OPENAI_BASE_URL` | `gpt-4.1-mini` / `https://api.openai.com/v1` | Optional OpenAI fallback model and base URL. |
| `OPENROUTER_API_KEY` / `OPENROUTER_API_KEY1..10` / `OPENROUTER_API_KEYS` | *(none)* | Optional OpenRouter fallback keys. |
| `OPENROUTER_MODEL` / `OPENROUTER_BASE_URL` | `openai/gpt-oss-120b` / `https://openrouter.ai/api/v1` | Optional OpenRouter fallback model and base URL. |
| `COMPILE_BUDGET_SECONDS` | `5.4` | Total compilation budget per `SESSION_START` / `RULES_UPDATE` (leaves safe headroom under the 8 s HTTP timeout). |
| `LLM_ATTEMPT_TIMEOUT_SECONDS` | `3.6` | Timeout per individual LLM call before failover. |
| `LLM_CONNECT_TIMEOUT_SECONDS` | `2.0` | TCP/TLS connect timeout per LLM call. |
| `MAX_SESSIONS` | `0` | `0` disables session eviction so late duplicates after `SESSION_END` always return their stored responses. Setting a positive integer caps retained completed sessions. |

## Testing & Operations

### Key Testing Performed

We validated the service across both automated local tests and live requests against our deployed Render endpoint (`https://ruet-hackathon-u437.onrender.com`):

- **Automated Unit & Integration Suite (`22` tests in `tests/`):**
  - **Rule engine & feature parity (`tests/test_engine.py`):** All 8 built-in facts, all 49 windowed features (inclusive bounds, `include_current`, `last` semantics), strict JSON types (`bool != int`), `DECLINE > HOLD > APPROVE` priority/severity combining, and winning-decision `reason_codes` (`NONE` omission).
  - **Sequencer, concurrency & ledger (`tests/test_sequencer.py`):** 30-request concurrent rush-hour burst with zero double-spends, out-of-order waves, `gap_timeout_ms` skip + `409 STALE_SEQ`, `409 PAYLOAD_MISMATCH`, per-hour hold capacity, `INTERNAL` transfers, `ANALYST_VERDICT` handling, freezes, and session isolation.
  - **Strict validation & compiler guardrails (`tests/test_validation.py`, `tests/test_compiler.py`, `tests/test_night0.py`):** All `400` codes (duplicate JSON keys, lone UTF-16 surrogates, strict `+06:00` timestamps), Night 0 replay, 5-level AST nesting limit, explicit type-mismatch preservation, partial repair, `422` preservation, dynamic Gemini failover, and emergency §1.7 fallback.
- **Live Official Night 0 Replay (`tools/replay_night.py`):** Verified `7/7` deliveries matching against both local and Render HTTPS deployments (including `[4, 3]` out-of-order delivery and live `429` model failover within ~1.2 s).
- **Live Provider Failover & Adversarial Rule Checks:** Tested live Groq and Gemini dynamic model discovery/failover plus a 10-rule adversarial ruleset on Render (Bangla `contains_any`, `include_current` pairs, `unknown.*`, and strict `"the number 1"` / `'the string "7000"'` type-mismatch rules).
- **Timing & Rush-Hour Script (`tools/test_timing_rush.py`):** Added end-to-end checks for Section 6.2 & Section 12 (`70 ms` OOO stagger, `1500 ms` gap timeout, `30`-request concurrent rush hour, and `>= 4 s` delayed `409 STALE_SEQ`).
- **End-to-End HTTP Bash Pack (`tests/test_script.sh`):** Full black-box curl suite (`t00`–`t13`) exercising health, Night 0, ledger/holds/verdicts, rule-engine semantics, facts & features, `400`/`409` validation, idempotency, OOO/gap timeouts, 30-request concurrency, isolation, 64-bit integers, and Dhaka-hour boundaries.

### Running the Tests Locally

```powershell
python -m pytest -v
```
*(Note: `tests/test_night0.py` reads `../BYTECITY_AIHackathon_RUET_CSEFEST_2K27/problem_set/Night_Watch_Night_0.json` relative to the repo parent directory. If running from an isolated clone without the companion problem pack, run `python -m pytest -v -k "not night0"`.)*

### Live Verification Scripts

Replay the official Night 0 practice file against a local or deployed server (pass a second argument if `Night_Watch_Night_0.json` is in a different path):

```powershell
python tools/replay_night.py http://127.0.0.1:8000
python tools/replay_night.py https://ruet-hackathon-u437.onrender.com
```

Verify Section 6.2 & Section 12 timing requirements (70 ms OOO stagger, 1500 ms gap timeout, 30-request concurrent rush hour, and late `409 STALE_SEQ`):

```powershell
python tools/test_timing_rush.py http://127.0.0.1:8000
python tools/test_timing_rush.py https://ruet-hackathon-u437.onrender.com
```

Run the full bash/curl integration pack (`tests/test_script.sh`, requires Bash 4+, `curl`, GNU `date`; supports `ONLY=t03,t07` and `SHOW=1`):

```bash
BASE=http://127.0.0.1:8000 bash tests/test_script.sh
BASE=https://ruet-hackathon-u437.onrender.com bash tests/test_script.sh
```

Keep Render free-tier hosting warm during the 48-hour evaluation window (pings `GET /health` every 10 minutes):

```powershell
python tools/keep_warm.py https://ruet-hackathon-u437.onrender.com
```

## Docker & Render Deployment

Build and run the single-worker Docker container locally (copies `app/` only, runs as non-root `appuser`, and includes a `/health` `HEALTHCHECK`):

```powershell
docker build -t night-watch .
docker run --rm --env-file .env -p 8000:8000 night-watch
```

On **Render**:
1. Connect this GitHub repository as a **Docker Web Service** (or Blueprint using `render.yaml`), single instance (`--workers 1` is enforced in `Dockerfile`).
2. Add your API keys and environment variables in Render's **Environment** tab (`PORT` is injected automatically by Render).
3. Set the Health Check Path to `/health`, verify `GET /health` returns `{"status":"ok"}`, and run `python tools/replay_night.py https://<your-service>.onrender.com`.

## Tech Stack, Credits & AI Tools Disclosure

- **Language & Libraries**: Python 3.12+ (compatible with 3.11+), [FastAPI](https://fastapi.tiangolo.com/), [Uvicorn](https://www.uvicorn.org/), [HTTPX](https://www.python-httpx.org/), [Pytest](https://pytest.org/).
- **Hosting**: [Render](https://render.com/) (Docker web service).
- **LLM APIs & Models**:
  - [Groq Cloud API](https://groq.com/) (multi-key rotation & dynamic model discovery across live models including `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`)
  - [Google Gemini API](https://ai.google.dev/) (multi-key rotation & dynamic model discovery/failover across live Gemini Flash / Flash-Lite models)
  - Optional OpenAI-compatible fallbacks ([OpenAI](https://platform.openai.com/), [OpenRouter](https://openrouter.ai/))
- **AI Coding Assistants Used** *(per Byte City Rulebook §4.1)*: Google Antigravity (Claude and Gemini models) was used during the live build window to assist with architecture design, implementation, guardrail validation, and test authoring. All submitted code was written and verified during the event.
