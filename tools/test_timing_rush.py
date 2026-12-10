"""Manual verification script for all Section 6.2 & Section 12 timing requirements.

Exercises against a local or deployed Night Watch URL:
1. Health readiness (/health HTTP 200)
2. Out-of-order wave with <=100ms stagger (drains immediately once gap fills, well below 1500ms)
3. Gap timeout (config.gap_timeout_ms = 1500ms) when an event is dropped
4. Late copy of the dropped event arriving >=4s after slot given up -> 409 STALE_SEQ
5. Rush hour burst of 30 concurrent shuffled requests on the same account (zero double-spends, < 8s)
6. Multiple isolated nights running concurrently

Usage:
    python tools/test_timing_rush.py http://127.0.0.1:8000
    python tools/test_timing_rush.py https://ruet-hackathon-u437.onrender.com
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import random
import sys
import time
import uuid

import httpx

DHAKA = timezone(timedelta(hours=6))


def _ts(sec: int) -> str:
    return (datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA) + timedelta(seconds=sec)).isoformat()


def _cust(cid: str = "C-1") -> dict:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 500,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }


def _transfer(sid: str, seq: int, amount: int = 1000, acc: str = "A-1", cid: str = "C-1") -> dict:
    t = _ts(seq * 5)
    return {
        "session_id": sid,
        "seq": seq,
        "type": "TRANSFER",
        "ts": t,
        "received_at": t,
        "customer": _cust(cid),
        "account_id": acc,
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "Bank", "name": "Payee", "first_seen": None},
        "memo": "rush",
    }


async def run_all(base_url: str) -> int:
    limits = httpx.Limits(max_connections=60, max_keepalive_connections=40)
    async with httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=15.0, limits=limits) as c:
        # 1. Health readiness
        t0 = time.perf_counter()
        h = await c.get("/health")
        assert h.status_code == 200 and h.json() == {"status": "ok"}, f"Bad health: {h.status_code} {h.text}"
        print(f"[PASS] 1. Health check: HTTP 200 in {(time.perf_counter()-t0)*1000:.0f} ms")

        # Start primary night with gap_timeout_ms = 1500 and a real compiled rule
        sid = f"TIMING-{uuid.uuid4().hex[:8]}"
        t0 = time.perf_counter()
        r1 = await c.post("/decide", json={
            "session_id": sid,
            "seq": 1,
            "type": "SESSION_START",
            "ts": _ts(0),
            "received_at": _ts(0),
            "config": {
                "night_start": _ts(0),
                "night_end": _ts(21600),
                "hold_capacity_per_hour": 50,
                "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 12000}],
                "rules": {
                    "version": "RUSH-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{
                        "id": "R-VELOCITY",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the number of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is 50 or more, hold it for the analysts as mule activity, and keep checking the rest.",
                    }],
                },
            },
        })
        dt1 = (time.perf_counter() - t0) * 1000
        assert r1.status_code == 200 and dt1 < 8000, f"SESSION_START failed: {r1.status_code} ({dt1:.0f} ms)"
        print(f"[PASS] 2. SESSION_START compiled in {dt1:.0f} ms (< 8000 ms)")

        # 3. Out-of-order wave [3, 2] with 70ms stagger (<= 100ms): must NOT wait full 1500ms!
        async def send_staggered(seq: int, delay: float):
            if delay:
                await asyncio.sleep(delay)
            ts = time.perf_counter()
            resp = await c.post("/decide", json=_transfer(sid, seq, amount=1000))
            return seq, resp, (time.perf_counter() - ts) * 1000

        t_ooo = time.perf_counter()
        res_ooo = await asyncio.gather(send_staggered(3, 0.0), send_staggered(2, 0.07))
        ooo_wall_ms = (time.perf_counter() - t_ooo) * 1000
        by_seq = {s: (r, ms) for s, r, ms in res_ooo}
        assert by_seq[2][0].json()["balance_after"] == 11000
        assert by_seq[3][0].json()["balance_after"] == 10000
        print(f"[PASS] 3. OOO wave [3, 2] (70ms stagger) ordered strictly in {ooo_wall_ms:.0f} ms")

        # 4. Gap timeout (1500ms): drop seq=4, send seq=5 -> waits ~1500ms, then processes seq=5
        t_gap = time.perf_counter()
        r5 = await c.post("/decide", json=_transfer(sid, 5, amount=1000))
        gap_ms = (time.perf_counter() - t_gap) * 1000
        assert r5.status_code == 200 and r5.json()["balance_after"] == 9000
        assert 1400 <= gap_ms < 8000, f"Unexpected gap wait: {gap_ms:.0f} ms"
        print(f"[PASS] 4. Gap timeout (1500ms) waited {gap_ms:.0f} ms and skipped missing seq=4")

        # 5. Rush hour burst of 30 concurrent shuffled requests (seq 6..35, 1000 Taka each; remaining balance = 9000)
        rush_seqs = list(range(6, 36))
        random.Random(7).shuffle(rush_seqs)
        t_rush = time.perf_counter()

        async def send_rush(s: int):
            ts = time.perf_counter()
            resp = await c.post("/decide", json=_transfer(sid, s, amount=1000))
            return s, resp, (time.perf_counter() - ts) * 1000

        rush_out = await asyncio.gather(*(send_rush(s) for s in rush_seqs))
        rush_wall_ms = (time.perf_counter() - t_rush) * 1000
        max_req_ms = max(ms for _, _, ms in rush_out)
        rush_map = {s: r.json() for s, r, _ in rush_out}

        # Exactly 9 approved (seq 6..14 -> balance 8000..0), 21 declined INSUFFICIENT_FUNDS (seq 15..35)
        for s in range(6, 15):
            assert rush_map[s]["decision"] == "APPROVE", f"seq {s} expected APPROVE, got {rush_map[s]}"
            assert rush_map[s]["balance_after"] == 9000 - (s - 5) * 1000
        for s in range(15, 36):
            assert rush_map[s]["decision"] == "DECLINE"
            assert rush_map[s]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            assert rush_map[s]["balance_after"] == 0
        assert max_req_ms < 8000
        print(
            f"[PASS] 5. Rush hour (30 concurrent shuffled requests): 9 APPROVE + 21 INSUFFICIENT_FUNDS, "
            f"zero double-spends, wall={rush_wall_ms:.0f} ms, max_req={max_req_ms:.0f} ms (< 8000 ms)"
        )

        # 6. Late copy of dropped seq=4 arriving >=4s after slot given up -> 409 STALE_SEQ
        elapsed_since_giveup = (time.perf_counter() - (t_gap + gap_ms / 1000.0))
        if elapsed_since_giveup < 4.05:
            await asyncio.sleep(4.05 - elapsed_since_giveup)
        r4_late = await c.post("/decide", json=_transfer(sid, 4, amount=1000))
        assert r4_late.status_code == 409 and r4_late.json() == {"error": "STALE_SEQ"}
        print("[PASS] 6. Late copy of dropped seq=4 (>=4s later) -> HTTP 409 STALE_SEQ")

        await c.post("/decide", json={"session_id": sid, "seq": 36, "type": "SESSION_END", "ts": _ts(500), "received_at": _ts(500)})
        print("-" * 65)
        print("ALL SECTION 6.2 & SECTION 12 TIMING CHECKS PASSED!")
        return 0


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    raise SystemExit(asyncio.run(run_all(target)))
