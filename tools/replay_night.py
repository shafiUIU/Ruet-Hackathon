"""Replay Night_Watch_Night_0.json against a live local or deployed Night Watch URL.

Usage:
    python tools/replay_night.py http://127.0.0.1:8000
    python tools/replay_night.py https://your-service.onrender.com
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import time
import uuid

import httpx

DEFAULT_NIGHT0 = (
    Path(__file__).resolve().parents[2]
    / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27"
    / "problem_set"
    / "Night_Watch_Night_0.json"
)


async def replay(base_url: str, night_path: Path, fresh_session: bool = True) -> int:
    data = json.loads(night_path.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]
    sid_override = f"REPLAY-{uuid.uuid4().hex[:8]}" if fresh_session else None

    def prep(ev: dict) -> dict:
        if sid_override:
            return dict(ev, session_id=sid_override)
        return ev

    async with httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=15.0) as client:
        t0 = time.perf_counter()
        h = await client.get("/health")
        print(f"GET /health -> {h.status_code} {h.text} ({(time.perf_counter()-t0)*1000:.0f} ms)")
        if h.status_code != 200 or h.json().get("status") != "ok":
            print("FAIL: /health check failed")
            return 1

        by_seq = {d["event"]["seq"]: d for d in deliveries}
        waves = data.get("waves", [])
        ooo_seqs = set()
        for w in waves:
            if w.get("kind") == "ooo":
                ooo_seqs.update(w["order"])

        failures = 0

        def check(seq: int, resp: httpx.Response, elapsed_ms: float) -> None:
            nonlocal failures
            exp_status = by_seq[seq]["status"]
            exp_body = by_seq[seq]["body"]
            ok = resp.status_code == exp_status
            got = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else resp.text
            mismatches = []
            if ok and isinstance(got, dict):
                for field in ("decision", "reason_codes", "matched_rules", "actions"):
                    if got.get(field) != exp_body.get(field):
                        mismatches.append(f"{field}: got={got.get(field)!r} exp={exp_body.get(field)!r}")
                if "balance_after" in exp_body and got.get("balance_after") != exp_body["balance_after"]:
                    mismatches.append(f"balance_after: got={got.get('balance_after')} exp={exp_body['balance_after']}")
                if "facts" in exp_body and got.get("facts") != exp_body["facts"]:
                    mismatches.append(f"facts: got={got.get('facts')!r} exp={exp_body['facts']!r}")
                if "explanation" in exp_body and not (isinstance(got.get("explanation"), str) and got["explanation"]):
                    mismatches.append("explanation: missing or empty")
                if mismatches:
                    ok = False
            elif not ok:
                mismatches.append(f"status: got={resp.status_code} body={got} exp={exp_status}")

            tag = "PASS" if ok else "FAIL"
            print(f"[{tag}] seq={seq:2d} ({by_seq[seq]['event']['type']:14s}) HTTP {resp.status_code} in {elapsed_ms:6.0f} ms")
            for m in mismatches:
                print(f"       ! {m}")
            if not ok:
                failures += 1

        # Replay in wave order
        sent: set[int] = set()
        for d in deliveries:
            seq = d["event"]["seq"]
            if seq in sent:
                continue
            if seq in ooo_seqs:
                # Find the matching ooo wave and send concurrently with 50ms stagger
                wave = next(w for w in waves if w.get("kind") == "ooo" and seq in w["order"])
                order = wave["order"]

                async def _send(s: int, idx: int):
                    await asyncio.sleep(idx * 0.05)
                    ts = time.perf_counter()
                    r = await client.post("/decide", json=prep(by_seq[s]["event"]))
                    return s, r, (time.perf_counter() - ts) * 1000

                results = await asyncio.gather(*(_send(s, i) for i, s in enumerate(order)))
                for s, r, ms in results:
                    sent.add(s)
                    check(s, r, ms)
            else:
                ts = time.perf_counter()
                r = await client.post("/decide", json=prep(d["event"]))
                sent.add(seq)
                check(seq, r, (time.perf_counter() - ts) * 1000)

        print("-" * 60)
        print(f"Night {data['night']}: {len(deliveries) - failures}/{len(deliveries)} deliveries matched.")
        return 1 if failures else 0


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    path = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_NIGHT0
    raise SystemExit(asyncio.run(replay(url, path)))
