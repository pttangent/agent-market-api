"""End-to-end smoke test against synthetic data served by real rclone.

Prerequisites (run from the repo root):
  1. python tests/make_synthetic.py /tmp/synth-data
  2. rclone serve http /tmp/synth-data --addr 127.0.0.1:8080
     (in another shell; any rclone >= 1.70 works)
  3. MARKET_API_KEY=test-key TRADES_FILE_BASE_URL=http://127.0.0.1:8080 \\
     python tests/smoke_test.py

The test starts the FastAPI app in-process (TestClient) and checks:
health (public), auth (401), dates discovery via rclone listings,
symbols, time-range + symbol filtering, limit/offset pagination,
413 on over-limit, 404 on unknown date, 400 on bad input, and the
parquet export path. Expected row counts are computed from the
synthetic generator's known layout, not from the app under test.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("MARKET_API_KEY", "test-key")
os.environ.setdefault("TRADES_FILE_BASE_URL", "http://127.0.0.1:8080")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

KEY = {"X-API-Key": "test-key"}
DAY1 = "2026-01-02"
DAY2 = "2026-01-05"
# Generator: 3 tickers x 400 rows/day, ticks every 6s from 09:30 ET.
# AAPL rows on DAY1: 400; rows with sip in [09:30, 10:00): 1800s/6s = 300.
EXPECT_DAY1 = 1200
EXPECT_AAPL_DAY1 = 400
EXPECT_AAPL_0930_1000 = 300

failures: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("PASS " if cond else "FAIL ") + name + (f" — {extra}" if extra and not cond else ""))
    if not cond:
        failures.append(name)


client = TestClient(app)

r = client.get("/health")
check("health public 200", r.status_code == 200, str(r.status_code))
check("health body", r.json().get("status") == "ok", str(r.json()))
check("health sees 2 dates", r.json().get("dates") == 2, str(r.json()))

r = client.get("/v1/trades/dates")
check("dates without key -> 401", r.status_code == 401, str(r.status_code))

r = client.get("/v1/trades/dates", headers=KEY)
check("dates 200", r.status_code == 200, r.text[:200])
check("dates list", r.json().get("dates") == [DAY1, DAY2], str(r.json()))

r = client.get("/v1/trades/symbols", params={"date": DAY1}, headers=KEY)
check("symbols 200", r.status_code == 200, r.text[:200])
check("symbols list", r.json().get("symbols") == ["A", "AAPL", "MSFT"], str(r.json()))

r = client.get("/v1/trades/symbols", params={"date": "2026-01-03"}, headers=KEY)
check("symbols unknown date -> 404", r.status_code == 404, str(r.status_code))

r = client.post("/v1/trades/query", json={"date": DAY1}, headers=KEY)
check("query day1 200", r.status_code == 200, r.text[:200])
check("query day1 count", r.json().get("count") == EXPECT_DAY1, str(r.json().get("count")))

r = client.post(
    "/v1/trades/query",
    json={"date": DAY1, "symbols": ["aapl"]},
    headers=KEY,
)
check("query lower-case symbol normalised", r.json().get("count") == EXPECT_AAPL_DAY1,
      str(r.json().get("count")))
check("query rows carry fractional size",
      any(abs(row["size"] - 0.421) < 1e-9 for row in r.json()["rows"]),
      "no 0.421 size row found")

r = client.post(
    "/v1/trades/query",
    json={"date": DAY1, "symbols": ["AAPL"], "start": "09:30:00", "end": "10:00:00"},
    headers=KEY,
)
check("query time range 09:30-10:00", r.json().get("count") == EXPECT_AAPL_0930_1000,
      str(r.json().get("count")))
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DAY1_NS_0930 = int(datetime(2026, 1, 2, 9, 30, tzinfo=ET).timestamp() * 1_000_000_000)
DAY1_NS_1000 = int(datetime(2026, 1, 2, 10, 0, tzinfo=ET).timestamp() * 1_000_000_000)
check("query rows inside window",
      all(DAY1_NS_0930 <= row["sip_timestamp"] < DAY1_NS_1000 for row in r.json()["rows"]),
      "row outside [09:30, 10:00) ET")

r = client.post(
    "/v1/trades/query",
    json={"dates": [DAY1, DAY2], "symbols": ["MSFT"], "start": "09:30:00", "end": "10:00:00"},
    headers=KEY,
)
check("multi-day per-day window", r.json().get("count") == 2 * EXPECT_AAPL_0930_1000,
      str(r.json().get("count")))

r = client.post(
    "/v1/trades/query",
    json={"date": DAY1, "symbols": ["AAPL"], "limit": 500, "offset": 100},
    headers=KEY,
)
check("pagination limit/offset", r.json().get("count") == 300, str(r.json().get("count")))
check("pagination reports total", r.json().get("total") == EXPECT_AAPL_DAY1,
      str(r.json().get("total")))

r = client.post(
    "/v1/trades/query",
    json={"date": DAY1, "limit": 100},
    headers=KEY,
)
check("total over limit -> 413", r.status_code == 413, str(r.status_code))

r = client.post(
    "/v1/trades/query",
    json={"date": DAY1, "limit": 60000},
    headers=KEY,
)
check("json over-limit -> 413", r.status_code == 413, str(r.status_code))

r = client.post(
    "/v1/trades/query",
    json={"date": DAY1, "symbols": ["AAPL"], "format": "parquet"},
    headers=KEY,
)
check("parquet export 200", r.status_code == 200, str(r.status_code))
check("parquet export non-empty", len(r.content) > 1000, str(len(r.content)))

r = client.post("/v1/trades/query", json={}, headers=KEY)
check("missing date -> 400", r.status_code == 400, str(r.status_code))

r = client.post(
    "/v1/trades/query",
    json={"date": "2026-01-02", "start": "10:00:00", "end": "09:30:00"},
    headers=KEY,
)
check("end before start -> 400", r.status_code == 400, str(r.status_code))

r = client.post(
    "/v1/trades/query",
    json={"date": "2026-13-40"},
    headers=KEY,
)
check("bad date -> 422 (pydantic) or 400", r.status_code in (400, 422), str(r.status_code))

print()
if failures:
    print(f"{len(failures)} FAILURES: {failures}")
    raise SystemExit(1)
print("ALL SMOKE TESTS PASSED")
