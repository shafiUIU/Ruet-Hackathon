"""Tests for compiler guardrails, repair loop, text cache, disabled rules, and 422 semantics."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app.compiler import CompilationError, RuleCompiler, validate_compiled_rules
from app.main import create_app


def test_guardrails_catch_typos_outcomes_quotes_and_numbers():
    inp = [
        {
            "id": "R-1",
            "text": (
                'If the account has sent 2 or more outgoing payments in the 60 minutes before this one, '
                'and the memo contains any of these, ignoring case: "জরুরি", "Cash", '
                "then decline it as a social engineering scam, freeze the account, and don't check any further rules."
            ),
        }
    ]

    # Typo: f.out_count_60m instead of f.out_cnt_60m, missing Bangla quote, wrong stop
    bad_out = {
        "rules": [
            {
                "id": "R-1",
                "when": {
                    "all": [
                        {"fact": "f.out_count_60m", "op": "gte", "value": 2},
                        {"fact": "event.memo", "op": "contains_any", "value": ["cash"]},
                    ]
                },
                "then": {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": True},
                "stop": False,
            }
        ]
    }
    with pytest.raises(CompilationError) as exc:
        validate_compiled_rules(inp, bad_out)
    codes = {i["code"] for i in exc.value.issues}
    assert "INVALID_KEYWORD" in codes
    assert "STOP_MISMATCH" in codes
    assert "MISSING_QUOTED_LITERAL" in codes
    kw_err = next(i for i in exc.value.issues if i["code"] == "INVALID_KEYWORD")
    assert "f.out_cnt_60m" in kw_err["suggestions"]

    # Fixed output passes cleanly!
    good_out = {
        "rules": [
            {
                "id": "R-1",
                "when": {
                    "all": [
                        {"fact": "f.out_cnt_60m", "op": "gte", "value": 2},
                        {"fact": "event.memo", "op": "contains_any", "value": ["জরুরি", "Cash"]},
                    ]
                },
                "then": {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": True},
                "stop": True,
            }
        ]
    }
    compiled = validate_compiled_rules(inp, good_out)
    assert "R-1" in compiled


def test_guardrails_allow_explicit_type_mismatch_and_unknown_fact():
    inp = [
        {
            "id": "R-TM",
            "text": (
                "If whether the payee is new equals the number 1, and the customer's risk score is more than 80, "
                "hold it for the analysts with no fraud reason, and keep checking the rest."
            ),
        }
    ]
    out = {
        "rules": [
            {
                "id": "R-TM",
                "when": {
                    "all": [
                        {"fact": "counterparty.is_new", "op": "eq", "value": 1},
                        {"fact": "unknown.risk_score", "op": "gt", "value": 80},
                    ]
                },
                "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                "stop": False,
            }
        ]
    }
    compiled = validate_compiled_rules(inp, out)
    assert compiled["R-TM"].decision == "HOLD"

    # If the LLM wrongly "fixes" 'the number 1' into boolean true, guardrails MUST catch it!
    wrong_bool = {
        "rules": [
            {
                "id": "R-TM",
                "when": {
                    "all": [
                        {"fact": "counterparty.is_new", "op": "eq", "value": True},
                        {"fact": "unknown.risk_score", "op": "gt", "value": 80},
                    ]
                },
                "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                "stop": False,
            }
        ]
    }
    with pytest.raises(CompilationError) as exc:
        validate_compiled_rules(inp, wrong_bool)
    assert any(i["code"] == "EXPLICIT_NUMBER_TYPE_LOST" for i in exc.value.issues)


def test_repair_loop_and_cache_and_disabled_skip():
    prompts: list[str] = []

    async def flaky_model(_sys: str, user: str, _timeout: float) -> dict:
        prompts.append(user)
        if len(prompts) == 1:
            # First attempt returns wrong keyword name
            return {
                "rules": [
                    {
                        "id": "R-1",
                        "when": {"fact": "f.out_count_60m", "op": "gte", "value": 3},
                        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                        "stop": False,
                    }
                ]
            }
        # Repair attempt receives error feedback and fixes it
        assert "RETRY VALIDATION FEEDBACK" in user
        assert "f.out_cnt_60m" in user
        return {
            "rules": [
                {
                    "id": "R-1",
                    "when": {"fact": "f.out_cnt_60m", "op": "gte", "value": 3},
                    "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                    "stop": False,
                }
            ]
        }

    compiler = RuleCompiler(model=flaky_model)
    ruleset = {
        "version": "V-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-1",
                "priority": 10,
                "enabled": True,
                "text": "If the account sent 3 or more outgoing payments in the 60 minutes before this one, hold it as mule activity, and keep checking the rest.",
            },
            {
                "id": "R-DISABLED",
                "priority": 20,
                "enabled": False,
                "text": "Disabled rule text should never be sent to LLM.",
            },
        ],
    }

    rs1 = asyncio.run(compiler.compile_ruleset(ruleset))
    assert len(prompts) == 2
    assert len(rs1.rules) == 1
    assert rs1.rules[0].id == "R-1"
    assert rs1.required_facts == ("f.out_cnt_60m",)

    # Second compile with same rule text hits cache -> 0 new LLM calls!
    rs2 = asyncio.run(compiler.compile_ruleset(ruleset))
    assert len(prompts) == 2
    assert rs2.required_facts == ("f.out_cnt_60m",)


def test_422_compilation_failed_semantics():
    async def always_bad(_sys, _user, _timeout):
        return {"rules": []}

    async def run():
        app = create_app(compiler=RuleCompiler(model=always_bad, max_attempts=1))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            start = {
                "session_id": "S-422",
                "seq": 1,
                "type": "SESSION_START",
                "ts": "2026-12-10T22:00:00+06:00",
                "received_at": "2026-12-10T22:00:00+06:00",
                "config": {
                    "night_start": "2026-12-10T22:00:00+06:00",
                    "night_end": "2026-12-11T04:00:00+06:00",
                    "hold_capacity_per_hour": 2,
                    "gap_timeout_ms": 200,
                    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}],
                    "rules": {
                        "version": "V-1",
                        "default": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
                        "rules": [{"id": "R-1", "priority": 10, "enabled": True, "text": "Some rule."}],
                    },
                },
            }
            r1 = await c.post("/decide", json=start)
            assert (r1.status_code, r1.json()) == (422, {"error": "COMPILATION_FAILED"})

            # Duplicate of failed SESSION_START returns the SAME 422
            r1_dup = await c.post("/decide", json=start)
            assert (r1_dup.status_code, r1_dup.json()) == (422, {"error": "COMPILATION_FAILED"})

            # Night exists with default ruleset (HOLD / MULE_ACTIVITY) and seq 2 proceeds!
            tr = {
                "session_id": "S-422", "seq": 2, "type": "TRANSFER",
                "ts": "2026-12-10T22:05:00+06:00", "received_at": "2026-12-10T22:05:00+06:00",
                "customer": {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 10000, "home_geo": "Dhaka"},
                "account_id": "A-1", "amount": 1000, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka",
                "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
            }
            r2 = await c.post("/decide", json=tr)
            assert r2.status_code == 200
            assert r2.json()["decision"] == "HOLD"
            assert r2.json()["reason_codes"] == ["MULE_ACTIVITY"]
            assert r2.json()["balance_after"] == 4000

    asyncio.run(run())


def test_partial_repair_only_retries_broken_rule_and_catches_fact_as_value():
    calls: list[str] = []

    async def model(_sys: str, user: str, _timeout: float) -> dict:
        calls.append(user)
        if len(calls) == 1:
            return {
                "rules": [
                    {
                        "id": "R-GOOD",
                        "when": {"fact": "event.amount", "op": "gte", "value": 5000},
                        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                        "stop": False,
                    },
                    {
                        "id": "R-BAD",
                        "when": {"fact": "event.geo", "op": "neq", "value": "event.customer.home_geo"},
                        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                        "stop": True,
                    },
                ]
            }
        # Only R-BAD should be sent on retry; R-GOOD was already preserved!
        assert "R-GOOD" not in user
        assert "FACT_NAME_USED_AS_VALUE" in user
        return {
            "rules": [
                {
                    "id": "R-BAD",
                    "when": {"fact": "txn.geo_is_home", "op": "eq", "value": False},
                    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                    "stop": True,
                }
            ]
        }

    compiler = RuleCompiler(model=model)
    rs = asyncio.run(
        compiler.compile_ruleset({
            "version": "V-P",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {"id": "R-GOOD", "priority": 10, "enabled": True, "text": "If the amount is 5000 Taka or more, hold it as mule activity, and keep checking the rest."},
                {"id": "R-BAD", "priority": 20, "enabled": True, "text": "If the transaction is not from the customer's home city, decline it as an account takeover, and don't check any further rules."},
            ],
        })
    )
    assert len(calls) == 2
    assert [r.id for r in rs.rules] == ["R-GOOD", "R-BAD"]
    assert rs.required_facts == ("txn.geo_is_home",)


def test_rules_update_422_keeps_previous_ruleset():
    async def model(_sys: str, user: str, _timeout: float) -> dict:
        if "R-INITIAL" in user:
            return {
                "rules": [
                    {
                        "id": "R-INITIAL",
                        "when": {"fact": "event.amount", "op": "gte", "value": 500},
                        "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
                        "stop": True,
                    }
                ]
            }
        return {"rules": []}  # fail RULES_UPDATE

    async def run():
        app = create_app(compiler=RuleCompiler(model=model, max_attempts=1))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            start = {
                "session_id": "S-KEEP", "seq": 1, "type": "SESSION_START",
                "ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00",
                "config": {
                    "night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                    "hold_capacity_per_hour": 5, "gap_timeout_ms": 200,
                    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}],
                    "rules": {
                        "version": "V-1", "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [{"id": "R-INITIAL", "priority": 10, "enabled": True, "text": "If amount is 500 or more, hold it as card testing, and don't check any further rules."}],
                    },
                },
            }
            assert (await c.post("/decide", json=start)).status_code == 200

            upd = {
                "session_id": "S-KEEP", "seq": 2, "type": "RULES_UPDATE",
                "ts": "2026-12-10T22:01:00+06:00", "received_at": "2026-12-10T22:01:00+06:00",
                "rules": {
                    "version": "V-2", "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "R-BROKEN", "priority": 10, "enabled": True, "text": "Broken rule."}],
                },
            }
            r_upd = await c.post("/decide", json=upd)
            assert (r_upd.status_code, r_upd.json()) == (422, {"error": "COMPILATION_FAILED"})
            # Duplicate of failed RULES_UPDATE returns same 422
            assert (await c.post("/decide", json=upd)).status_code == 422

            # seq 3 must still be evaluated under V-1 (R-INITIAL)!
            tr = {
                "session_id": "S-KEEP", "seq": 3, "type": "TRANSFER",
                "ts": "2026-12-10T22:02:00+06:00", "received_at": "2026-12-10T22:02:00+06:00",
                "customer": {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 10000, "home_geo": "Dhaka"},
                "account_id": "A-1", "amount": 1000, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka",
                "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
            }
            r3 = await c.post("/decide", json=tr)
            assert r3.status_code == 200
            assert r3.json()["decision"] == "HOLD"
            assert r3.json()["matched_rules"] == ["R-INITIAL"]

    asyncio.run(run())


def test_nonsense_rule_fails_fast_422_and_preserves_previous_rules():
    llm_calls = 0

    async def model(_sys: str, user: str, _timeout: float) -> dict:
        nonlocal llm_calls
        llm_calls += 1
        # Even if a model would hallucinate a rule for nonsense, precheck blocks it first!
        return {
            "rules": [
                {
                    "id": "R-ERR-1",
                    "when": {"fact": "event.amount", "op": "gte", "value": 20000},
                    "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                    "stop": True,
                }
            ]
        }

    async def run():
        app = create_app(compiler=RuleCompiler(model=model))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            start = {
                "session_id": "S-NONSENSE", "seq": 1, "type": "SESSION_START",
                "ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00",
                "config": {
                    "night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                    "hold_capacity_per_hour": 5, "gap_timeout_ms": 200,
                    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                    "rules": {
                        "version": "V-1", "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [{"id": "R-ERR-1", "priority": 10, "enabled": True, "text": "If the amount is 20000 Taka or more, hold it for the analysts as mule activity, and don't check any further rules."}],
                    },
                },
            }
            assert (await c.post("/decide", json=start)).status_code == 200
            assert llm_calls == 1

            # Nonsense rule without outcome MUST return 422 immediately without overwriting R-ERR-1
            bad_upd = {
                "session_id": "S-NONSENSE", "seq": 2, "type": "RULES_UPDATE",
                "ts": "2026-12-10T22:01:00+06:00", "received_at": "2026-12-10T22:01:00+06:00",
                "rules": {
                    "version": "V-BAD", "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "R-BAD", "priority": 10, "enabled": True, "text": "glarp blorf nonsense without outcome"}],
                },
            }
            r_bad = await c.post("/decide", json=bad_upd)
            assert (r_bad.status_code, r_bad.json()) == (422, {"error": "COMPILATION_FAILED"})
            assert llm_calls == 1  # precheck rejected it before calling LLM!

            # Previous R-ERR-1 stays active -> 25000 Taka transfer gets HOLD!
            tr = {
                "session_id": "S-NONSENSE", "seq": 3, "type": "TRANSFER",
                "ts": "2026-12-10T22:02:00+06:00", "received_at": "2026-12-10T22:02:00+06:00",
                "customer": {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 10000, "home_geo": "Dhaka"},
                "account_id": "A-1", "amount": 25000, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka",
                "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
            }
            r3 = await c.post("/decide", json=tr)
            assert r3.status_code == 200
            assert r3.json()["decision"] == "HOLD"
            assert r3.json()["matched_rules"] == ["R-ERR-1"]

    asyncio.run(run())


def test_dynamic_gemini_model_discovery_and_failover(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from threading import Thread
    from app.config import get_settings
    from app.llm import generate_json, get_gemini_selector

    tried_models: list[str] = []

    class FakeGemini(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            # /v1beta/models discovery endpoint
            payload = {
                "models": [
                    {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
                    {"name": "models/gemini-2.5-flash-tts", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-2.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-2.0-flash", "supportedGenerationMethods": ["generateContent"]},
                ]
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            _ = self.rfile.read(length)
            # path: /v1beta/models/<model>:generateContent
            model = self.path.split("/models/")[-1].split(":")[0]
            tried_models.append(model)
            if model == "gemini-2.5-flash":
                # Simulate rate limit on first model
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'{"error":"rate_limited"}')
                return
            body = json.dumps({
                "modelVersion": model,
                "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGemini)
    t = Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        get_gemini_selector().reset()
        monkeypatch.setenv("PROVIDER_ORDER", "gemini")
        monkeypatch.setenv("GROQ_API_KEY", "")
        monkeypatch.setenv("GROQ_API_KEY1", "")
        monkeypatch.setenv("GROQ_API_KEY2", "")
        monkeypatch.setenv("GEMINI_API_KEY", "fake-gem-key")
        monkeypatch.setenv("GEMINI_MODEL", "auto")
        monkeypatch.setenv("GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1beta")
        get_settings.cache_clear()

        # Call 1: discovers models, skips tts/embedding, tries 2.5-flash (429) -> fails over to 2.5-flash-lite (200)
        res1 = asyncio.run(generate_json("sys", "user", timeout=4.0))
        assert res1 == {"ok": True}
        assert tried_models == ["gemini-2.5-flash", "gemini-2.5-flash-lite"]

        # Call 2: remembers 2.5-flash-lite is healthy & 2.5-flash is in cooldown -> goes straight to 2.5-flash-lite!
        res2 = asyncio.run(generate_json("sys", "user", timeout=4.0))
        assert res2 == {"ok": True}
        assert tried_models == ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash-lite"]
    finally:
        server.shutdown()
        get_gemini_selector().reset()
        get_settings.cache_clear()


def test_nesting_depth_5_explicit_string_type_and_emergency_fallback():
    from app.llm import LLMError

    # 1. Explicit 'the string "7000"' rejected if LLM emits integer 7000
    inp_str = [{
        "id": "R-STR",
        "text": 'If the amount equals the string "7000", hold it for the analysts with no fraud reason, and keep checking the rest.',
    }]
    bad_str = {
        "rules": [{
            "id": "R-STR",
            "when": {"fact": "event.amount", "op": "eq", "value": 7000},
            "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
            "stop": False,
        }]
    }
    with pytest.raises(CompilationError) as exc:
        validate_compiled_rules(inp_str, bad_str)
    assert any(i["code"] == "EXPLICIT_STRING_TYPE_LOST" for i in exc.value.issues)

    # 2. Nesting depth: strictly 5 AST levels (4 compound + leaf) passes, 6 AST levels raises NESTING_TOO_DEEP
    leaf = {"fact": "event.amount", "op": "eq", "value": 100}
    lvl5 = {"all": [{"any": [{"not": {"all": [leaf]}}]}]}
    lvl6 = {"not": lvl5}
    inp_nest = [{
        "id": "R-N",
        "text": "If the amount equals 100, hold it with no fraud reason, and keep checking the rest.",
    }]
    assert "R-N" in validate_compiled_rules(inp_nest, {
        "rules": [{"id": "R-N", "when": lvl5, "then": {"decision": "HOLD", "reason": "NONE", "freeze": False}, "stop": False}]
    })
    with pytest.raises(CompilationError) as exc6:
        validate_compiled_rules(inp_nest, {
            "rules": [{"id": "R-N", "when": lvl6, "then": {"decision": "HOLD", "reason": "NONE", "freeze": False}, "stop": False}]
        })
    assert any(i["code"] == "NESTING_TOO_DEEP" for i in exc6.value.issues)

    # 3. Emergency deterministic §1.7 fallback compiles Night 0 rules when all LLMs fail!
    async def dead_llm(_sys, _user, _timeout):
        raise LLMError("Simulated total LLM outage / 429")

    compiler = RuleCompiler(model=dead_llm, max_attempts=1)
    rs = asyncio.run(compiler.compile_ruleset({
        "version": "R-2",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-ATO-02",
                "priority": 10,
                "enabled": True,
                "text": "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules.",
            },
            {
                "id": "R-ATO-03",
                "priority": 20,
                "enabled": True,
                "text": "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
            },
        ],
    }))
    assert [r.id for r in rs.rules] == ["R-ATO-02", "R-ATO-03"]
    assert set(rs.required_facts) == {
        "f.mins_since_sim_swap", "counterparty.is_new", "f.out_count_10m", "f.failed_logins_45m",
    }

    # 4. Smart quotes (“...”), curly apostrophes (’), and NBSP (\u00a0) in fallback_parser
    rs_smart = asyncio.run(compiler.compile_ruleset({
        "version": "R-SMART",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [{
            "id": "R-SQ",
            "priority": 10,
            "enabled": True,
            "text": "If the customer’s memo contains any of these, ignoring case:\u00a0“জরুরি”, “Cash”, hold it for the analysts as a social engineering scam, and don’t check\u00a0any further rules.",
        }],
    }))
    assert rs_smart.rules[0].when == {
        "fact": "event.memo",
        "op": "contains_any",
        "value": ["জরুরি", "Cash"],
    }
    assert rs_smart.rules[0].stop is True


def test_semicolon_fallback_operator_and_uncompilable_guards():
    from app.llm import LLMError

    # 1. Fallback compiles counterparty.is_new 'equals true' as True, unknown.* cleanly, and semicolon multi-clause rules without dropping clauses
    async def dead_llm(_sys, _user, _timeout):
        raise LLMError("outage")

    dead_compiler = RuleCompiler(model=dead_llm, max_attempts=1)
    rs_semi = asyncio.run(dead_compiler.compile_ruleset({
        "version": "FB-SEMI",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-BOOL",
                "priority": 10,
                "enabled": True,
                "text": "If whether the payee is a new payee equals true, decline it as card testing, and don't check any further rules.",
            },
            {
                "id": "R-SEMI",
                "priority": 20,
                "enabled": True,
                "text": "If any one of these is the case: the number of failed logins on the same device in the 30 minutes before this event is more than 99; the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, counting this payment too, is more than 99999; the total amount of the customer's transfers and logins in the 60 minutes before this event is more than 99999; whether the geo of the event is exactly the customer's usual city or district equals the number 1. Then hold it for the analysts as an account takeover, and keep checking the rest.",
            },
            {
                "id": "R-UNK",
                "priority": 30,
                "enabled": True,
                "text": "If the customer's risk score is more than 5, decline it as card testing, and don't check any further rules.",
            },
        ],
    }))
    assert rs_semi.rules[0].when == {"fact": "counterparty.is_new", "op": "eq", "value": True}
    assert set(rs_semi.required_facts) >= {
        "counterparty.is_new",
        "f.dev_fail_30m",
        "f.out_sum_30m_inc",
        "f.cust_amt_60m",
        "txn.geo_is_home",
    }

    # 2. Validator catches OPERATOR_MISMATCH ('is one of' compiled as 'not_in'), INCOMPLETE_CONDITIONS, and KNOWN_FACT_MARKED_UNKNOWN
    inp_op = [{"id": "R-S2", "text": "If the transfer rail is one of these: RTGS, BEFTN, decline it as mule activity, and don't check any further rules."}]
    bad_op = {"rules": [{"id": "R-S2", "when": {"fact": "event.rail", "op": "not_in", "value": ["RTGS", "BEFTN"]}, "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": True}]}
    with pytest.raises(CompilationError) as exc_op:
        validate_compiled_rules(inp_op, bad_op)
    assert any(i["code"] == "OPERATOR_MISMATCH" for i in exc_op.value.issues)

    inp_semi = [{"id": "R-F3", "text": "If any one of these is the case: the balance the customer could still spend from the account just before this event is more than 99; the hour shown on a clock in Dhaka when the event happened is more than 25. Then hold it for the analysts as an account takeover, and keep checking the rest."}]
    bad_semi = {"rules": [{"id": "R-F3", "when": {"any": [{"fact": "account.balance", "op": "gt", "value": 99}]}, "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}]}
    with pytest.raises(CompilationError) as exc_semi:
        validate_compiled_rules(inp_semi, bad_semi)
    assert any(i["code"] == "INCOMPLETE_CONDITIONS" for i in exc_semi.value.issues)

    inp_alias = [{"id": "R-DF", "text": "If the number of failed logins on the same device in the 30 minutes before this event is more than 2, hold it for the analysts as an account takeover, and keep checking the rest."}]
    bad_alias = {"rules": [{"id": "R-DF", "when": {"fact": "unknown.failed_logins_same_device_30m", "op": "gt", "value": 2}, "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}]}
    with pytest.raises(CompilationError) as exc_alias:
        validate_compiled_rules(inp_alias, bad_alias)
    assert any(i["code"] == "KNOWN_FACT_MARKED_UNKNOWN" for i in exc_alias.value.issues)

    # Genuine unknown window (7m) remains allowed
    inp_ok_unk = [{"id": "R-U7", "text": "If the number of outgoing payments in the 7 minutes before this one is more than 0, decline it as card testing, and don't check any further rules."}]
    ok_unk = {"rules": [{"id": "R-U7", "when": {"fact": "unknown.out_count_7m", "op": "gt", "value": 0}, "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False}, "stop": True}]}
    assert "R-U7" in validate_compiled_rules(inp_ok_unk, ok_unk)

    # 3. False UNCOMPILABLE on valid P4 rule ("equals the number 1") recovers via fallback instead of returning 422
    async def false_uncompilable(_sys, _user, _timeout):
        return {"rules": [{"id": "R-T1", "error": "UNCOMPILABLE"}]}

    p4_compiler = RuleCompiler(model=false_uncompilable, max_attempts=2)
    rs_p4 = asyncio.run(p4_compiler.compile_ruleset({
        "version": "P4",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [{"id": "R-T1", "priority": 10, "enabled": True, "text": "If whether the payee is a new payee equals the number 1, decline it as mule activity, and don't check any further rules."}],
    }))
    assert rs_p4.rules[0].when == {"fact": "counterparty.is_new", "op": "eq", "value": 1}
