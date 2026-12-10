"""End-to-end tests against the official Night 0 practice file (Night_Watch_Night_0.json)."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread

import httpx
import pytest

from app.compiler import RuleCompiler
from app.config import get_settings
from app.main import create_app

NIGHT0_PATH = (
    Path(__file__).resolve().parents[2]
    / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27"
    / "problem_set"
    / "Night_Watch_Night_0.json"
)

COMPILED_NIGHT0 = {
    "R-ATO-02": {
        "id": "R-ATO-02",
        "when": {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        "then": {
            "decision": "DECLINE",
            "reason": "ACCOUNT_TAKEOVER",
            "freeze": True,
        },
        "stop": True,
    },
    "R-ATO-03": {
        "id": "R-ATO-03",
        "when": {
            "all": [
                {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            ]
        },
        "then": {
            "decision": "HOLD",
            "reason": "ACCOUNT_TAKEOVER",
            "freeze": False,
        },
        "stop": False,
    },
}


def _stub_compile_response(user_prompt: str) -> dict:
    # Extract the JSON array of rules from the prompt
    start = user_prompt.index("[")
    end = user_prompt.rindex("]") + 1
    rules_in = json.loads(user_prompt[start:end])
    return {"rules": [COMPILED_NIGHT0[r["id"]] for r in rules_in]}


async def _replay_night0(app) -> None:
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]
    by_seq = {d["event"]["seq"]: d for d in deliveries}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Health check
        h = await client.get("/health")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}

        # seq 1 & 2 sequential
        for seq in (1, 2):
            d = by_seq[seq]
            r = await client.post("/decide", json=d["event"])
            assert r.status_code == d["status"]
            assert r.json() == d["body"]

        # Out-of-order wave [4, 3]: send seq 4 first, seq 3 after 60ms stagger
        async def send_delayed(seq: int, delay: float):
            if delay:
                await asyncio.sleep(delay)
            return seq, await client.post("/decide", json=by_seq[seq]["event"])

        results = await asyncio.gather(send_delayed(4, 0.0), send_delayed(3, 0.06))
        for seq, r in results:
            assert r.status_code == by_seq[seq]["status"]
            assert r.json() == by_seq[seq]["body"]

        # seq 5, 6, 7 sequential
        for seq in (5, 6, 7):
            d = by_seq[seq]
            r = await client.post("/decide", json=d["event"])
            assert r.status_code == d["status"]
            got = r.json()
            exp = d["body"]
            for field in ("decision", "reason_codes", "matched_rules", "actions"):
                assert got[field] == exp[field], f"seq {seq} field {field}: {got} != {exp}"
            if "balance_after" in exp:
                assert got["balance_after"] == exp["balance_after"]
            if "facts" in exp:
                assert got["facts"] == exp["facts"]
            if "explanation" in exp:
                assert isinstance(got["explanation"], str) and len(got["explanation"]) > 0

        # Duplicate of seq 6 after SESSION_END must return exact identical response
        dup_ev = dict(by_seq[6]["event"], received_at="2026-12-10T23:59:59+06:00")
        r_dup = await client.post("/decide", json=dup_ev)
        assert r_dup.status_code == 200
        assert r_dup.json()["decision"] == "HOLD"
        assert r_dup.json()["balance_after"] == 65000
        assert r_dup.json()["facts"] == by_seq[6]["body"]["facts"]


def test_night0_with_inprocess_compiler():
    async def fake_model(_sys: str, user: str, _timeout: float) -> dict:
        return _stub_compile_response(user)

    app = create_app(compiler=RuleCompiler(model=fake_model))
    asyncio.run(_replay_night0(app))


def test_night0_via_local_openai_http_stub(monkeypatch):
    """Exercises real app.llm.generate_json -> HTTP POST -> local Groq-compatible server."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            req = json.loads(self.rfile.read(length))
            calls.append(req)
            user_msg = req["messages"][-1]["content"]
            content = json.dumps(_stub_compile_response(user_msg))
            body = json.dumps({
                "model": "local-groq-stub",
                "choices": [{"message": {"content": content}}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("PROVIDER_ORDER", "groq")
        monkeypatch.setenv("GROQ_API_KEY", "test-key")
        monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
        monkeypatch.setenv("GROQ_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv("GEMINI_API_KEY", "")
        monkeypatch.setenv("OPENAI_API_KEY", "")
        monkeypatch.setenv("OPENROUTER_API_KEY", "")
        get_settings.cache_clear()

        app = create_app()
        asyncio.run(_replay_night0(app))
        # SESSION_START (1 call) + RULES_UPDATE (1 call with 2 new rule texts) = 2 calls
        assert len(calls) == 2
        assert calls[0]["temperature"] == 0
        assert calls[0]["response_format"] == {"type": "json_object"}
    finally:
        server.shutdown()
        get_settings.cache_clear()
