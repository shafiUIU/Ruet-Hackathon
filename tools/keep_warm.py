"""External keep-warm pinger for Render free-tier hosting during the 48h evaluation window.

Pings GET /health every 10 minutes (read-only, modifies zero server state or code) so the
free-tier container never spins down after 15 minutes of inactivity and never loses
in-memory session state.

Usage:
    python tools/keep_warm.py https://ruet-hackathon-u437.onrender.com
"""
from __future__ import annotations

from datetime import datetime
import sys
import time
import urllib.request

DEFAULT_URL = "https://ruet-hackathon-u437.onrender.com"
INTERVAL_SECONDS = 600  # 10 minutes (< Render's 15-minute spin-down threshold)


def main() -> None:
    base = (sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL).rstrip("/")
    health_url = f"{base}/health"
    print(f"Keeping {health_url} warm every {INTERVAL_SECONDS}s (Ctrl+C to stop)...")
    while True:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with urllib.request.urlopen(health_url, timeout=30) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip()
                print(f"[{ts}] GET /health -> {resp.status} {body}")
        except Exception as exc:
            print(f"[{ts}] GET /health -> ERROR: {type(exc).__name__}: {exc}")
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
