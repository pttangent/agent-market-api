"""DuckDB access to raw-tick Parquet over HTTP (rclone serve).

Conventions mirrored from the existing market-api service:
- a fresh in-memory DuckDB connection per query (no shared state);
- read_parquet() with an explicit column list and Hive partition pruning;
- JSON responses capped at 50,000 rows, Parquet exports at 100,000;
- limit/offset pagination; a probe of limit+1 rows turns an over-limit
  query into HTTP 413 instead of a truncated silent answer.

Render Free tier tuning (512 MB RAM, 0.1 CPU):
- memory_limit 400 MB (leaves room for Python + uvicorn + rclone);
- threads=1 (a second thread buys nothing on 0.1 CPU and only adds
  allocator pressure);
- preserve_insertion_order=false (lets DuckDB stream instead of
  buffering to preserve input order);
- only the 13 raw columns are ever selected, and only the day files a
  query actually needs are opened, so DuckDB fetches just the Parquet
  footer plus the column chunks the filters touch (HTTP Range requests
  through rclone serve; the dataset is never copied locally).
"""
from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

import duckdb

from .config import Settings
from .drive import file_url

# Exact raw-tick schema (verified 2026-01-02 on worker-jan).
# NOTE: size is float64 — March files contain fractional sizes
# (e.g. 0.421000); parsing it as int breaks whole days.
COLUMNS = [
    "ticker",
    "conditions",
    "correction",
    "exchange",
    "id",
    "participant_timestamp",
    "price",
    "sequence_number",
    "sip_timestamp",
    "size",
    "tape",
    "trf_id",
    "trf_timestamp",
]

# Time-range filters apply to sip_timestamp: the consolidated-tape
# timestamp, i.e. the market time a caller means by "14:30-15:00".
TIME_COLUMN = "sip_timestamp"


# httpfs is baked into the Docker image (Dockerfile RUN step). The
# INSTALL below is a local no-op when it is already present and only
# downloads it on first use elsewhere (dev machines, fresh builds).
_HTTPFS_INSTALLED = False


class Catalog:
    def __init__(self, settings: Settings) -> None:
        self._base = settings.file_base_url
        self._memory_limit = settings.duckdb_memory_limit
        self._threads = settings.duckdb_threads

    def _connect(self) -> duckdb.DuckDBPyConnection:
        global _HTTPFS_INSTALLED
        con = duckdb.connect()
        if not _HTTPFS_INSTALLED:
            con.execute("INSTALL httpfs")
            _HTTPFS_INSTALLED = True
        con.execute("LOAD httpfs")
        con.execute(f"SET memory_limit='{self._memory_limit}'")
        con.execute(f"SET threads={self._threads}")
        con.execute("SET preserve_insertion_order=false")
        return con

    def _urls(self, days: list[str]) -> list[str]:
        return [file_url(self._base, d) for d in days]

    def _where(
        self,
        symbols: list[str],
        windows: list[tuple[int | None, int | None]] | None,
    ) -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []
        if symbols:
            clauses.append(f"ticker IN ({','.join(['?'] * len(symbols))})")
            params.extend(symbols)
        if windows:
            parts: list[str] = []
            for start_ns, end_ns in windows:
                sub: list[str] = []
                if start_ns is not None:
                    sub.append(f"{TIME_COLUMN} >= ?")
                    params.append(start_ns)
                if end_ns is not None:
                    sub.append(f"{TIME_COLUMN} < ?")
                    params.append(end_ns)
                if sub:
                    parts.append("(" + " AND ".join(sub) + ")")
            if parts:
                clauses.append("(" + " OR ".join(parts) + ")")
        return (" AND ".join(clauses) if clauses else "TRUE"), params

    def symbols(self, day: str) -> list[str]:
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT DISTINCT ticker FROM read_parquet(?, union_by_name=true) "
                "ORDER BY 1",
                [self._urls([day])[0]],
            ).fetchall()
            return [r[0] for r in rows]
        finally:
            con.close()

    def count(
        self,
        days: list[str],
        symbols: list[str] | None = None,
        windows: list[tuple[int | None, int | None]] | None = None,
    ) -> int:
        """Total rows matching the filters (used for the row cap).

        The cap applies to the whole result set, not to one page: a
        client paging with offset must still get 413 when the query
        matches more than the cap, and must NOT get 413 merely because
        a full page exists past the offset.
        """
        where, params = self._where(symbols or [], windows)
        con = self._connect()
        try:
            row = con.execute(
                "SELECT count(*) FROM read_parquet(?, union_by_name=true) "
                f"WHERE {where}",
                [self._urls(days), *params],
            ).fetchone()
            return int(row[0])
        finally:
            con.close()

    def query_rows(
        self,
        days: list[str],
        symbols: list[str] | None = None,
        windows: list[tuple[int | None, int | None]] | None = None,
        limit: int = 50_000,
        offset: int = 0,
    ) -> list[dict]:
        where, params = self._where(symbols or [], windows)
        con = self._connect()
        try:
            rows = con.execute(
                f"SELECT {', '.join(COLUMNS)} FROM read_parquet(?, union_by_name=true) "
                f"WHERE {where} "
                f"ORDER BY {TIME_COLUMN} ASC, ticker ASC, sequence_number ASC "
                f"LIMIT ? OFFSET ?",
                [self._urls(days), *params, limit, offset],
            ).fetchall()
            return [dict(zip(COLUMNS, row)) for row in rows]
        finally:
            con.close()

    def export_parquet(
        self,
        days: list[str],
        target: Path,
        symbols: list[str] | None = None,
        windows: list[tuple[int | None, int | None]] | None = None,
        limit: int = 100_000,
        offset: int = 0,
    ) -> Path:
        """Stream the query result to a Parquet file (DuckDB COPY).

        COPY streams to disk; the result is never materialised in RAM.
        """
        where, params = self._where(symbols or [], windows)
        con = self._connect()
        try:
            # COPY's target filename cannot be a bound parameter; the
            # path is generated by tempfile (not user input), so inlining
            # it is safe.
            safe_target = str(target).replace("'", "''")
            con.execute(
                f"COPY (SELECT {', '.join(COLUMNS)} FROM read_parquet(?, union_by_name=true) "
                f"WHERE {where} "
                f"ORDER BY {TIME_COLUMN} ASC, ticker ASC, sequence_number ASC "
                f"LIMIT ? OFFSET ?) TO '{safe_target}' (FORMAT PARQUET, COMPRESSION ZSTD)",
                [self._urls(days), *params, limit, offset],
            )
            return target
        finally:
            con.close()

    @staticmethod
    def temp_parquet_path() -> Path:
        handle = tempfile.NamedTemporaryFile(
            prefix="trades-", suffix=".parquet", dir="/tmp", delete=False
        )
        handle.close()
        return Path(handle.name)


def date_from_iso(value: str) -> date:
    """Strict YYYY-MM-DD parse (raises ValueError on anything else)."""
    parts = value.split("-")
    if len(parts) != 3 or len(parts[0]) != 4:
        raise ValueError(f"bad date: {value!r}")
    return date(int(parts[0]), int(parts[1]), int(parts[2]))
