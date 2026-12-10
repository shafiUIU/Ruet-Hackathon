"""Validation tests covering every 400 error code and non-consumption of seq turns."""
from __future__ import annotations

import asyncio

import httpx

from app.compiler import RuleCompiler
from app.main import create_app


def _start(sid="S-V"):
    return {
        "session_id": sid,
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
            "rules": {"version": "V-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    }


def _valid_transfer(sid="S-V", seq=2):
    return {
        "session_id": sid,
        "seq": seq,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:01+06:00",
        "customer": {
            "id": "C-1", "segment": "SALARIED", "age_band": "26-35",
            "account_age_days": 100, "last_active_days": 1,
            "avg_monthly_out": 10000, "home_geo": "Dhaka",
        },
        "account_id": "A-1",
        "amount": 1000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
    }


def test_all_400_codes_and_seq_not_consumed():
    async def run():
        app = create_app(compiler=RuleCompiler(model=lambda *_: asyncio.sleep(0)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            # MALFORMED_JSON (syntax error, non-object, NaN, duplicate keys top-level & nested)
            r = await c.post("/decide", content=b"{bad", headers={"content-type": "application/json"})
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
            r = await c.post("/decide", content=b"[1,2,3]", headers={"content-type": "application/json"})
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
            r = await c.post("/decide", content=b'{"session_id":"S-V","session_id":"S-V","seq":2}', headers={"content-type": "application/json"})
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
            r = await c.post("/decide", content=b'{"a":{"x":1,"x":2}}', headers={"content-type": "application/json"})
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
            # Lone UTF-16 surrogate (\ud800) must return 400 MALFORMED_JSON, never 500!
            r = await c.post("/decide", content=b'{"memo":"\\ud800"}', headers={"content-type": "application/json"})
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})

            # UNKNOWN_SESSION
            r = await c.post("/decide", json=_valid_transfer(sid="NO-SUCH"))
            assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_SESSION"})

            # Start valid session
            assert (await c.post("/decide", json=_start())).status_code == 200

            # UNKNOWN_TYPE
            bad_type = dict(_valid_transfer(), type="CRYPTO_SWAP")
            r = await c.post("/decide", json=bad_type)
            assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_TYPE"})

            # MISSING_FIELD (required field absent or null, including counterparty.first_seen key absent)
            no_amt = _valid_transfer()
            del no_amt["amount"]
            assert (await c.post("/decide", json=no_amt)).json() == {"error": "MISSING_FIELD"}

            null_amt = dict(_valid_transfer(), amount=None)
            assert (await c.post("/decide", json=null_amt)).json() == {"error": "MISSING_FIELD"}

            bad_start_no_cfg = {"session_id": "S-V", "seq": 2, "type": "SESSION_START", "ts": "2026-12-10T22:05:00+06:00", "received_at": "2026-12-10T22:05:00+06:00"}
            assert (await c.post("/decide", json=bad_start_no_cfg)).json() == {"error": "MISSING_FIELD"}

            no_fs = _valid_transfer()
            del no_fs["counterparty"]["first_seen"]
            assert (await c.post("/decide", json=no_fs)).json() == {"error": "MISSING_FIELD"}

            # INVALID_FIELD: non-positive, float, bool, unknown rail, malformed/non-+06:00 ts, whitespace ID, dup rule.id
            for bad in (
                dict(_valid_transfer(), amount=0),
                dict(_valid_transfer(), amount=-5),
                dict(_valid_transfer(), amount=100.5),
                dict(_valid_transfer(), amount=True),
                dict(_valid_transfer(), rail="SWIFT"),
                dict(_valid_transfer(), ts="2026-12-10 22:05:00"),
                dict(_valid_transfer(), ts="2026-02-30T22:05:00+06:00"),
                dict(_valid_transfer(), ts="2026-12-10T16:05:00Z"),
                dict(_valid_transfer(), ts="2026-12-10T16:05:00+00:00"),
                dict(_valid_transfer(), device_id="   "),
                dict(_start(), config=dict(_start()["config"], night_end="2026-12-10T22:00:00+06:00")),
                {
                    "session_id": "S-V", "seq": 2, "type": "RULES_UPDATE",
                    "ts": "2026-12-10T22:05:00+06:00", "received_at": "2026-12-10T22:05:00+06:00",
                    "rules": {
                        "version": "V-DUP", "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [
                            {"id": "R-DUP", "priority": 10, "enabled": True, "text": "a"},
                            {"id": "R-DUP", "priority": 20, "enabled": True, "text": "b"},
                        ],
                    },
                },
            ):
                r = await c.post("/decide", json=bad)
                assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})

            # UNKNOWN_ACCOUNT (source account and INTERNAL counterparty)
            r = await c.post("/decide", json=dict(_valid_transfer(), account_id="A-999"))
            assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_ACCOUNT"})

            bad_int = _valid_transfer()
            bad_int["rail"] = "INTERNAL"
            bad_int["counterparty"]["account_id"] = "A-888"
            r = await c.post("/decide", json=bad_int)
            assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_ACCOUNT"})

            # Valid event with the SAME seq=2 (plus an unlisted extra field!) must STILL succeed!
            ok_ev = dict(_valid_transfer(seq=2), extra_unlisted_field={"a": 1})
            r_ok = await c.post("/decide", json=ok_ev)
            assert r_ok.status_code == 200
            assert r_ok.json()["balance_after"] == 4000

            # Clarification #3: exact same payload except differing received_at -> duplicate (returns cached 200)
            dup_ev = dict(ok_ev, received_at="2026-12-10T22:05:59+06:00")
            r_dup = await c.post("/decide", json=dup_ev)
            assert r_dup.status_code == 200
            assert r_dup.json() == r_ok.json()

            # Differing payload (even in an extra field, or absent "memo" vs "memo": null) -> 409 PAYLOAD_MISMATCH!
            diff_extra = dict(ok_ev, extra_unlisted_field={"a": 999})
            r_diff_extra = await c.post("/decide", json=diff_extra)
            assert (r_diff_extra.status_code, r_diff_extra.json()) == (409, {"error": "PAYLOAD_MISMATCH"})

            explicit_null_memo = dict(ok_ev, memo=None)
            r_mismatch = await c.post("/decide", json=explicit_null_memo)
            assert (r_mismatch.status_code, r_mismatch.json()) == (409, {"error": "PAYLOAD_MISMATCH"})

    asyncio.run(run())
