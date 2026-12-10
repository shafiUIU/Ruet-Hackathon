"""Tests for sequencing, OOO, gap timeout, STALE_SEQ, idempotency, concurrency, ledger, isolation."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import random

import httpx

from app.compiler import RuleCompiler
from app.main import create_app

DHAKA = timezone(timedelta(hours=6))


def _ts(offset_sec: int, base: datetime | None = None) -> str:
    b = base or datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA)
    return (b + timedelta(seconds=offset_sec)).isoformat()


def _cust(cid="C-1"):
    return {
        "id": cid, "segment": "SALARIED", "age_band": "26-35",
        "account_age_days": 365, "last_active_days": 1,
        "avg_monthly_out": 20000, "home_geo": "Dhaka",
    }


def _session_start(
    sid: str = "S-1",
    accounts: list[dict] | None = None,
    rules: list[dict] | None = None,
    hold_cap: int = 5,
    gap_ms: int = 150,
) -> dict:
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": _ts(0),
        "received_at": _ts(0),
        "config": {
            "night_start": _ts(0),
            "night_end": _ts(21600),
            "hold_capacity_per_hour": hold_cap,
            "gap_timeout_ms": gap_ms,
            "accounts": accounts or [
                {"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 5000},
            ],
            "rules": {
                "version": "V-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": rules or [],
            },
        },
    }


def _transfer(
    sid: str,
    seq: int,
    amount: int = 1000,
    acc: str = "A-1",
    cid: str = "C-1",
    rail: str = "NPSB",
    cp_acc: str = "X-1",
    offset_sec: int | None = None,
    base: datetime | None = None,
) -> dict:
    t = _ts(offset_sec if offset_sec is not None else seq * 10, base)
    return {
        "session_id": sid, "seq": seq, "type": "TRANSFER",
        "ts": t, "received_at": t,
        "customer": _cust(cid), "account_id": acc, "amount": amount,
        "rail": rail, "device_id": "D-1", "geo": "Dhaka",
        "counterparty": {"account_id": cp_acc, "bank": "B", "name": "N", "first_seen": None},
        "memo": "ok",
    }


def test_rush_hour_30_concurrent_requests_no_double_spend():
    async def run():
        app = create_app(compiler=RuleCompiler(model=lambda *_: asyncio.sleep(0)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/decide", json=_session_start(accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}]))
            assert r.status_code == 200

            seqs = list(range(2, 32))  # 30 concurrent transfers of 1000 each
            rng = random.Random(42)
            rng.shuffle(seqs)

            async def send(s):
                resp = await c.post("/decide", json=_transfer("S-1", s, amount=1000))
                return s, resp.status_code, resp.json()

            out = await asyncio.gather(*(send(s) for s in seqs))
            by_seq = {s: (st, body) for s, st, body in out}
            for s in range(2, 12):  # first 10 approved (10 * 1000 = 10000)
                assert by_seq[s][0] == 200
                assert by_seq[s][1]["decision"] == "APPROVE"
                assert by_seq[s][1]["balance_after"] == 10000 - (s - 1) * 1000
            for s in range(12, 32):  # remaining 20 declined for insufficient funds
                assert by_seq[s][0] == 200
                assert by_seq[s][1]["decision"] == "DECLINE"
                assert by_seq[s][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
                assert by_seq[s][1]["balance_after"] == 0

    asyncio.run(run())


def test_gap_timeout_stale_seq_and_payload_mismatch():
    async def run():
        app = create_app(compiler=RuleCompiler(model=lambda *_: asyncio.sleep(0)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.post("/decide", json=_session_start(gap_ms=120))).status_code == 200

            # Drop seq 2 & 3, send seq 4 -> waits ~120ms, skips 2 & 3, processes 4
            ev4 = _transfer("S-1", 4, amount=1500)
            r4 = await c.post("/decide", json=ev4)
            assert r4.status_code == 200
            assert r4.json()["balance_after"] == 8500

            # Late arrival of dropped seq 2 and seq 3 -> 409 STALE_SEQ
            r2 = await c.post("/decide", json=_transfer("S-1", 2, amount=500))
            assert r2.status_code == 409
            assert r2.json() == {"error": "STALE_SEQ"}

            r3 = await c.post("/decide", json=_transfer("S-1", 3, amount=500))
            assert r3.status_code == 409
            assert r3.json() == {"error": "STALE_SEQ"}

            # Duplicate of seq 4 (different received_at) -> exact cached 200 response
            ev4_dup = dict(ev4, received_at=_ts(999))
            r4_dup = await c.post("/decide", json=ev4_dup)
            assert r4_dup.status_code == 200
            assert r4_dup.json() == r4.json()

            # Conflict on seq 4 (different amount) -> 409 PAYLOAD_MISMATCH
            ev4_bad = dict(ev4, amount=9999)
            r4_bad = await c.post("/decide", json=ev4_bad)
            assert r4_bad.status_code == 409
            assert r4_bad.json() == {"error": "PAYLOAD_MISMATCH"}

    asyncio.run(run())


def test_holds_capacity_internal_verdicts_freeze_and_money_in():
    rules_map = {
        "R-HOLD": {
            "id": "R-HOLD",
            "when": {"fact": "event.amount", "op": "gte", "value": 2000},
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        },
        "R-FRAUD-CP": {
            "id": "R-FRAUD-CP",
            "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
            "stop": True,
        },
    }

    async def fake_model(_sys, user, _t):
        return {"rules": list(rules_map.values())}

    async def run():
        app = create_app(compiler=RuleCompiler(model=fake_model))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            start = _session_start(
                hold_cap=1,
                rules=[
                    {"id": "R-FRAUD-CP", "priority": 5, "enabled": True, "text": "If confirmed fraud payee, decline it as mule activity, freeze the account, and don't check any further rules."},
                    {"id": "R-HOLD", "priority": 10, "enabled": True, "text": "If amount is 2000 or more, hold it as mule activity, and keep checking the rest."},
                ],
            )
            assert (await c.post("/decide", json=start)).status_code == 200

            # seq 2: INTERNAL transfer A-1 -> A-2 for 3000 -> HOLD (uses 1/1 capacity for hour 22)
            r2 = await c.post("/decide", json=_transfer("S-1", 2, amount=3000, acc="A-1", rail="INTERNAL", cp_acc="A-2", offset_sec=60))
            assert r2.json()["decision"] == "HOLD"
            assert r2.json()["balance_after"] == 7000  # reserved

            # seq 3: Same hour 22, another 2000 transfer -> capacity exceeded -> APPROVE + HOLD_CAPACITY_EXCEEDED
            r3 = await c.post("/decide", json=_transfer("S-1", 3, amount=2000, acc="A-1", rail="NPSB", cp_acc="X-BAD", offset_sec=120))
            assert r3.json()["decision"] == "APPROVE"
            assert r3.json()["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            assert r3.json()["matched_rules"] == ["R-HOLD"]
            assert r3.json()["balance_after"] == 5000

            # seq 4: ANALYST_VERDICT LEGIT on seq 2 -> A-2 gets credited 3000 (now 8000)!
            r4 = await c.post("/decide", json={"session_id": "S-1", "seq": 4, "type": "ANALYST_VERDICT", "ts": _ts(180), "received_at": _ts(180), "ref_seq": 2, "verdict": "LEGIT"})
            assert r4.json()["decision"] == "ACK"
            # Verify A-2 now has 8000 by sending 500 from A-2
            r5 = await c.post("/decide", json=_transfer("S-1", 5, amount=500, acc="A-2", cid="C-2", offset_sec=240))
            assert r5.json()["balance_after"] == 7500

            # seq 6: Repeated LEGIT verdict on seq 2 -> no double credit!
            await c.post("/decide", json={"session_id": "S-1", "seq": 6, "type": "ANALYST_VERDICT", "ts": _ts(300), "received_at": _ts(300), "ref_seq": 2, "verdict": "LEGIT"})

            # seq 7: FRAUD verdict on seq 3 (which was APPROVED, not HOLD!) -> no refund, but X-BAD is now confirmed_fraud!
            await c.post("/decide", json={"session_id": "S-1", "seq": 7, "type": "ANALYST_VERDICT", "ts": _ts(360), "received_at": _ts(360), "ref_seq": 3, "verdict": "FRAUD"})

            # seq 8: Transfer to X-BAD -> DECLINE + FREEZE!
            r8 = await c.post("/decide", json=_transfer("S-1", 8, amount=500, acc="A-1", cp_acc="X-BAD", offset_sec=420))
            assert r8.json()["decision"] == "DECLINE"
            assert r8.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            assert r8.json()["facts"]["counterparty.confirmed_fraud"] is True
            assert r8.json()["balance_after"] == 5000

            # seq 9: Money-in SALARY_CREDIT into FROZEN A-1 -> still credited!
            r9 = await c.post("/decide", json={
                "session_id": "S-1", "seq": 9, "type": "SALARY_CREDIT", "ts": _ts(480), "received_at": _ts(480),
                "customer": _cust("C-1"), "account_id": "A-1", "amount": 4000, "source": "Corp",
            })
            assert r9.json()["decision"] == "APPROVE"
            assert r9.json()["balance_after"] == 9000

            # seq 10: Money-out from FROZEN A-1 -> DECLINE ACCOUNT_FROZEN
            r10 = await c.post("/decide", json=_transfer("S-1", 10, amount=100, acc="A-1", cp_acc="X-GOOD", offset_sec=540))
            assert r10.json()["decision"] == "DECLINE"
            assert r10.json()["reason_codes"] == ["ACCOUNT_FROZEN"]
            assert r10.json()["matched_rules"] == []
            assert r10.json()["balance_after"] == 9000

            # seq 11: Next hour (23:00 -> offset 3600) has fresh hold capacity for A-2!
            r11 = await c.post("/decide", json=_transfer("S-1", 11, amount=2500, acc="A-2", cid="C-2", offset_sec=3660))
            assert r11.json()["decision"] == "HOLD"
            assert r11.json()["balance_after"] == 5000  # 7500 - 2500

            # seq 12: FRAUD verdict on held seq 11 (to X-1) -> releases 2500 back to A-2 (7500) AND marks X-1 confirmed_fraud!
            await c.post("/decide", json={"session_id": "S-1", "seq": 12, "type": "ANALYST_VERDICT", "ts": _ts(3720), "received_at": _ts(3720), "ref_seq": 11, "verdict": "FRAUD"})
            # Transfer to clean payee succeeds and debits 7500 -> 7000
            r13 = await c.post("/decide", json=_transfer("S-1", 13, amount=500, acc="A-2", cid="C-2", cp_acc="X-CLEAN", offset_sec=3780))
            assert r13.json()["decision"] == "APPROVE"
            assert r13.json()["balance_after"] == 7000
            # Transfer to X-1 is now declined+frozen because seq 12 confirmed X-1 as fraud!
            r14 = await c.post("/decide", json=_transfer("S-1", 14, amount=500, acc="A-2", cid="C-2", cp_acc="X-1", offset_sec=3840))
            assert r14.json()["decision"] == "DECLINE"
            assert r14.json()["facts"]["counterparty.confirmed_fraud"] is True
            assert r14.json()["balance_after"] == 7000

    asyncio.run(run())


def test_session_isolation():
    async def run():
        app = create_app(compiler=RuleCompiler(model=lambda *_: asyncio.sleep(0)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            await c.post("/decide", json=_session_start("S-A", accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}]))
            await c.post("/decide", json=_session_start("S-B", accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}]))

            r_a = await c.post("/decide", json=_transfer("S-A", 2, amount=4000))
            r_b = await c.post("/decide", json=_transfer("S-B", 2, amount=4000))
            assert r_a.json()["balance_after"] == 1000
            assert r_b.json()["balance_after"] == 16000

    asyncio.run(run())


def test_ooo_rules_update_inflight_dup_and_declined_event_in_history():
    compile_calls = 0

    async def slow_model(_sys, user, _t):
        nonlocal compile_calls
        compile_calls += 1
        await asyncio.sleep(0.08)
        return {
            "rules": [
                {
                    "id": "R-CNT",
                    "when": {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                    "stop": True,
                }
            ]
        }

    async def run():
        app = create_app(compiler=RuleCompiler(model=slow_model))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            await c.post("/decide", json=_session_start(accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}]))

            # seq 2: 5000 > balance 1000 -> DECLINE (INSUFFICIENT_FUNDS), STILL recorded in history!
            r2 = await c.post("/decide", json=_transfer("S-1", 2, amount=5000, offset_sec=60))
            assert r2.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]

            # Out-of-order: seq 4 (TRANSFER 500) arrives BEFORE seq 3 (RULES_UPDATE)!
            # Also send an in-flight duplicate of seq 3 while seq 3 is compiling, plus a conflicting seq 4!
            upd3 = {
                "session_id": "S-1", "seq": 3, "type": "RULES_UPDATE",
                "ts": _ts(90), "received_at": _ts(90),
                "rules": {
                    "version": "V-2", "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "R-CNT", "priority": 10, "enabled": True, "text": "If account sent 1 or more outgoing payments in the 10 minutes before this one, hold it as mule activity, and don't check any further rules."}],
                },
            }
            tr4 = _transfer("S-1", 4, amount=500, offset_sec=120)
            tr4_conflict = dict(tr4, amount=600)

            async def send(ev, delay=0.0):
                if delay:
                    await asyncio.sleep(delay)
                return await c.post("/decide", json=ev)

            r4, r4_bad, r3a, r3b = await asyncio.gather(
                send(tr4, 0.0),
                send(tr4_conflict, 0.01),
                send(upd3, 0.03),
                send(upd3, 0.05),  # arrives while upd3 is actively awaiting slow_model!
            )
            assert r4_bad.status_code == 409 and r4_bad.json() == {"error": "PAYLOAD_MISMATCH"}
            assert r3a.status_code == 200 and r3a.json()["decision"] == "ACK"
            assert r3b.status_code == 200 and r3b.json()["decision"] == "ACK"
            assert compile_calls == 1  # in-flight duplicate did NOT double-compile!

            # seq 4 saw the new ruleset V-2 AND saw seq 2 (INSUFFICIENT_FUNDS decline) in f.out_count_10m == 1!
            assert r4.status_code == 200
            assert r4.json()["decision"] == "HOLD"
            assert r4.json()["matched_rules"] == ["R-CNT"]
            assert r4.json()["facts"] == {"f.out_count_10m": 1}
            assert r4.json()["balance_after"] == 500

    asyncio.run(run())


def test_stray_unlisted_fields_stripped_before_history_and_features():
    async def model(_sys, _user, _t):
        return {
            "rules": [{
                "id": "R-CLEAN",
                "when": {
                    "any": [
                        {"fact": "f.cust_amt_60m", "op": "gt", "value": 0},
                        {"fact": "f.dev_big_60m", "op": "gt", "value": 0},
                        {"fact": "event.merchant.category", "op": "eq", "value": "GAMBLING"},
                    ]
                },
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
                "stop": True,
            }]
        }

    async def run():
        app = create_app(compiler=RuleCompiler(model=model))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            start = _session_start(
                gap_ms=60000,  # also verifies gap_timeout_s cap
                rules=[{
                    "id": "R-CLEAN", "priority": 10, "enabled": True,
                    "text": 'If customer sum > 0 or big device count > 0 or merchant category is "GAMBLING", decline it as mule activity, and don\'t check any further rules.',
                }],
            )
            assert (await c.post("/decide", json=start)).status_code == 200
            assert app.state.manager._sessions["S-1"].gap_timeout_s == 5.5

            # seq 2: LOGIN carrying stray unlisted "amount": 99999 -> must NOT leak into f.cust_amt_60m!
            await c.post("/decide", json={
                "session_id": "S-1", "seq": 2, "type": "LOGIN",
                "ts": _ts(10), "received_at": _ts(10),
                "customer": _cust("C-1"), "device_id": "D-1", "geo": "Dhaka", "success": True,
                "amount": 99999,
            })

            # seq 3: MFS_CASHOUT carrying stray unlisted "device_id": "D-1" -> must NOT leak into f.dev_big_60m!
            await c.post("/decide", json={
                "session_id": "S-1", "seq": 3, "type": "MFS_CASHOUT",
                "ts": _ts(20), "received_at": _ts(20),
                "customer": _cust("C-1"), "account_id": "A-1", "amount": 15000,
                "agent_id": "AG-1", "geo": "Dhaka",
                "device_id": "D-1",
            })
            # Top up balance first so seq 4 reaches rule engine? Wait: A-1 had 10000, so seq 3 was INSUFFICIENT_FUNDS, STILL in history!
            # Even in history, seq 3's stray "device_id" was stripped!

            # seq 4: TRANSFER carrying stray unlisted "merchant": {"category": "GAMBLING"} -> must NOT match!
            tr4 = dict(_transfer("S-1", 4, amount=1000, offset_sec=30), merchant={"id": "M", "category": "GAMBLING", "country": "BD"})
            r4 = await c.post("/decide", json=tr4)
            assert r4.status_code == 200
            assert r4.json()["decision"] == "APPROVE"
            assert r4.json()["facts"] == {"f.cust_amt_60m": 0, "f.dev_big_60m": 0}

    asyncio.run(run())
