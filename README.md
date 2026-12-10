# Night Watch — Byte City AI Hackathon (RUET CSE Fest 2K27, Mission 01)

Real-time bank fraud rule engine implementing the Night Watch API contract (`GET /health` and `POST /decide`).

## Architecture

1. **Strict input validation (`app/validation.py`)**: Raw JSON body parsing (rejecting non-finite constants and non-objects) and schema checks returning the exact `400` error codes (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`) without mutating session state or consuming a `seq` slot.
2. **Per-session sequencer & ledger (`app/session.py`)**:
   - Each `session_id` has isolated state and its own lazy async worker processing events in strict `seq` order.
   - Out-of-order waves buffer in memory and release immediately once missing `seq`s arrive; dropped events time out after `config.gap_timeout_ms` and late copies return `409 STALE_SEQ`.
   - Duplicate deliveries (both processed and in-flight) return the exact cached response; conflicting payloads for an existing `seq` return `409 PAYLOAD_MISMATCH`.
   - Implements the full 7-step decision pipeline, per-Dhaka-hour analyst hold capacity, `INTERNAL` transfer credits/holds, `ANALYST_VERDICT` hold releases/captures and confirmed-fraud payee tracking, and irreversible account freezes.
3. **Deterministic fact, feature, and AST engine (`app/keywords.py`, `app/engine.py`)**:
   - Single source of truth for all 36 `event.*` fields, 8 built-in facts, and 49 windowed/history features.
   - Strict JSON type comparison (`bool != int`), missing-fact semantics (`neq`/`not_in` false on missing, `not` flips false to true), Unicode NFC + case-insensitive `contains_any`, priority + code-point `id` ordering, `stop` flag, and `DECLINE > HOLD > APPROVE` severity combining.
4. **LLM rule compiler with guardrails (`app/compiler.py`, `app/llm.py`)**:
   - Compiles enabled spoken-English rules into exact JSON ASTs using a single batched `temperature=0`, JSON-mode LLM call with a multi-provider/multi-model fallback chain (`Groq` primary/secondary models, optional `Gemini`/`OpenAI`/`OpenRouter`).
   - Deterministic guardrails verify exact keyword names (with close-match suggestions), outcome words (`decision`, `reason`, `freeze`, `stop`), verbatim quoted literals (including Bangla), grounded integers, and strict types.
   - Partial-success repair retries only failing rule(s) once within the 6.8 s compilation budget, and an in-memory text cache avoids recompiling identical rules across updates and sessions.

## Setup & Local Run

Requires Python 3.11+.

```powershell
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
# Edit .env and set GROQ_API_KEY (and optionally GROQ_API_KEY2 / GEMINI_API_KEY)
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Testing

Run the unit & integration test suite (no external API calls required):

```powershell
python -m pytest -v
```

Replay the official Night 0 practice night against a running server (local or deployed):

```powershell
python tools/replay_night.py http://127.0.0.1:8000
python tools/replay_night.py https://<your-service>.onrender.com
```

## Docker & Render Deployment

```powershell
docker build -t night-watch .
docker run --rm --env-file .env -p 8000:8000 night-watch
```

On **Render**:
1. Push this repository to GitHub (new repo created during the event).
2. Create a new **Web Service** on Render pointing to this repo (Docker runtime, or Blueprint via `render.yaml`), using a single instance (`--workers 1` is built into the `Dockerfile`).
3. Set `GROQ_API_KEY` (and optionally `GROQ_API_KEY2` / `GEMINI_API_KEY`) in Render's **Environment** tab.
4. Set Health Check Path to `/health` and verify `https://<your-service>.onrender.com/health` returns `{"status":"ok"}`.
5. Run `python tools/replay_night.py https://<your-service>.onrender.com` to verify all 7 deliveries of Night 0 pass end-to-end.

## Tech Stack, Credits & AI Tools Disclosure

- **Language & Frameworks**: Python 3.12+, [FastAPI](https://fastapi.tiangolo.com/), [Uvicorn](https://www.uvicorn.org/), [HTTPX](https://www.python-httpx.org/), [Pytest](https://pytest.org/).
- **LLM APIs & Models**: Groq Cloud API (`openai/gpt-oss-120b`, `llama-3.3-70b-versatile`), with optional fallback support for Google Gemini (`gemini-2.5-flash`), OpenAI, and OpenRouter.
- **AI Coding Assistants Used**: Google Antigravity (Claude & Gemini models) assisted with architecture design, code generation, and test authoring during the build window, per Rulebook §4.1.
