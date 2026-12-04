"""Generate tiny synthetic raw-tick Parquet files with the exact schema
the Colab converter writes (see raw_convert_month.py).

Layout mirrors production:
  trades_raw/year=YYYY/month=MM/trade_date_et=YYYY-MM-DD/
    part-trades-raw-YYYYMMDD.parquet

Two dates, three tickers, nanosecond timestamps across 00:00-20:00 ET,
fractional sizes (March files have them), conditions strings with
commas. Written with pyarrow + zstd like the real converter.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

ET = ZoneInfo("America/New_York")

SCHEMA = pa.schema([
    ("ticker", pa.string()),
    ("conditions", pa.string()),
    ("correction", pa.int8()),
    ("exchange", pa.int8()),
    ("id", pa.int64()),
    ("participant_timestamp", pa.int64()),
    ("price", pa.float64()),
    ("sequence_number", pa.int64()),
    ("sip_timestamp", pa.int64()),
    ("size", pa.float64()),
    ("tape", pa.int8()),
    ("trf_id", pa.int32()),
    ("trf_timestamp", pa.int64()),
])


def ns_et(day: str, hh: int, mm: int, ss: int = 0) -> int:
    y, mo, d = (int(x) for x in day.split("-"))
    return int(datetime(y, mo, d, hh, mm, ss, tzinfo=ET).timestamp() * 1_000_000_000)


def build_day(out_dir: Path, day: str, rows_per_ticker: int = 400) -> int:
    tickers = ["AAPL", "MSFT", "A"]
    prices = {"AAPL": 137.29, "MSFT": 512.10, "A": 45.00}
    cols: dict[str, list] = {name: [] for name in SCHEMA.names}
    n = 0
    for ti, ticker in enumerate(tickers):
        for i in range(rows_per_ticker):
            # Spread ticks across 09:30-16:00 ET, one every ~6 seconds.
            total_sec = 9 * 3600 + 30 * 60 + i * 6 + ti
            hh, rem = divmod(total_sec, 3600)
            mm, ss = divmod(rem, 60)
            ts = ns_et(day, hh, mm, ss)
            cols["ticker"].append(ticker)
            cols["conditions"].append("12,37" if i % 3 else "")
            cols["correction"].append(0)
            cols["exchange"].append(11)
            cols["id"].append(52983525029425 + n)
            cols["participant_timestamp"].append(ts - 3500)
            cols["price"].append(round(prices[ticker] + (i % 50) * 0.01, 2))
            cols["sequence_number"].append(4005 + n)
            cols["sip_timestamp"].append(ts)
            # Fractional sizes on purpose (March files have them).
            cols["size"].append(0.421 if i % 7 == 0 else float(1 + (i % 100)))
            cols["tape"].append(1)
            cols["trf_id"].append(0)
            cols["trf_timestamp"].append(0)
            n += 1
    table = pa.table(cols, schema=SCHEMA)
    out_dir.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        table,
        out_dir / f"part-trades-raw-{day.replace('-', '')}.parquet",
        compression="zstd",
    )
    return n


if __name__ == "__main__":
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/synth-data")
    total = 0
    for day in ("2026-01-02", "2026-01-05"):
        y, m, _ = day.split("-")
        d = root / f"trades_raw/year={y}/month={m}/trade_date_et={day}"
        total += build_day(d, day)
    print(f"wrote {total} rows into {root}")
