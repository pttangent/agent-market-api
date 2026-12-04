"""Trades raw-tick API — FastAPI + DuckDB, data read from Google Drive.

Auth mirrors the existing market-api service exactly:
- GET /health is public;
- every /v1/* endpoint requires the X-API-Key header (constant-time
  comparison), 401 otherwise.

Query contract (raw ticks, no aggregation):
- one trade date is required (``date``), or up to 5 dates via ``dates``;
- ``start`` / ``end`` are time-of-day bounds on each date, given as
  "HH:MM:SS" (interpreted in America/New_York) or as full ISO-8601
  datetimes with a timezone. They filter on ``sip_timestamp`` (the
  consolidated-tape timestamp, nanosecond epoch).
- JSON responses are capped at 50,000 rows, Parquet exports at 100,000;
  use limit/offset to page. A query that would exceed the cap answers
  413 instead of returning a silently truncated page.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from .catalog import Catalog, date_from_iso
from .config import load_settings
from .drive import DateIndex

ET = ZoneInfo("America/New_York")
_TIME_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")

settings = load_settings()
catalog = Catalog(settings)
dates_index = DateIndex(settings)
app = FastAPI(title="Trades Raw-Tick API", version="1.0.0")


class TradesQuery(BaseModel):
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    dates: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    start: str | None = None
    end: str | None = None
    format: Literal["json", "parquet"] = "json"
    limit: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)


def _require_api_key(provided: str | None) -> None:
    if not provided or not secrets.compare_digest(provided, settings.api_key):
        raise HTTPException(status_code=401, detail="invalid API key")


def _parse_day(value: str) -> str:
    try:
        return date_from_iso(value).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"bad date: {value!r}") from None


def _wall_ns(day: str, value: str) -> int:
    """"HH:MM:SS" wall time in America/New_York on ``day`` -> ns epoch."""
    m = _TIME_RE.match(value)
    if not m:
        raise HTTPException(
            status_code=400,
            detail=f"bad time: {value!r} (use HH:MM:SS or ISO-8601 with timezone)",
        )
    hh, mm, ss = (int(x) for x in m.groups())
    y, mo, d = (int(x) for x in day.split("-"))
    return int(datetime(y, mo, d, hh, mm, ss, tzinfo=ET).timestamp() * 1_000_000_000)


def _abs_ns(value: str) -> int:
    """Full ISO-8601 datetime with timezone -> ns epoch."""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"bad start/end: {value!r} (use HH:MM:SS or ISO-8601 with timezone)",
        ) from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise HTTPException(status_code=400, detail="start/end must be timezone-aware")
    return int(dt.timestamp() * 1_000_000_000)


def _resolve_days(query: TradesQuery) -> list[str]:
    days = [_parse_day(d) for d in query.dates] or (
        [_parse_day(query.date)] if query.date else []
    )
    if not days:
        raise HTTPException(status_code=400, detail="date (or dates) is required")
    if len(days) > settings.max_query_days:
        raise HTTPException(
            status_code=400,
            detail=f"at most {settings.max_query_days} dates per query",
        )
    try:
        known = dates_index.refresh()
    except Exception as exc:  # noqa: BLE001 - surfaced as 503
        raise HTTPException(status_code=503, detail=f"drive listing failed: {exc}") from exc
    unknown = [d for d in days if d not in known]
    if unknown:
        raise HTTPException(
            status_code=404, detail=f"no trades data for date(s): {', '.join(unknown)}"
        )
    return sorted(set(days))


def _resolve_windows(
    query: TradesQuery, days: list[str]
) -> list[tuple[int | None, int | None]]:
    """Time bounds as a list of [start_ns, end_ns) ranges.

    A "HH:MM:SS" bound is wall time in America/New_York, applied per
    day: a 3-day query for 14:30-15:00 returns 14:30-15:00 on EACH day,
    not one window spanning whole days in between. A full ISO-8601
    datetime is an absolute window applied to all files at once.
    ``end`` is exclusive; a missing bound means no bound on that side.
    """
    if not query.start and not query.end:
        return [(None, None)]
    if (query.start and _TIME_RE.match(query.start)) or (
        query.end and _TIME_RE.match(query.end)
    ):
        windows = []
        for day in days:
            s = _wall_ns(day, query.start) if query.start else None
            e = _wall_ns(day, query.end) if query.end else None
            if s is not None and e is not None and e <= s:
                raise HTTPException(status_code=400, detail="end must be greater than start")
            windows.append((s, e))
        return windows
    s = _abs_ns(query.start) if query.start else None
    e = _abs_ns(query.end) if query.end else None
    if s is not None and e is not None and e <= s:
        raise HTTPException(status_code=400, detail="end must be greater than start")
    return [(s, e)]


def _norm_symbols(symbols: list[str]) -> list[str]:
    # Tickers are stored uppercase in the source files.
    return sorted({s.strip().upper() for s in symbols if s.strip()})


@app.get("/health")
def health() -> dict:
    """Public. Render's health check hits this; it must answer 200 even
    when the data backend is down, so readiness is reported in the body
    rather than the status code."""
    try:
        dates = dates_index.refresh()
        drive = "ok" if dates else "empty"
        error = dates_index.error
    except Exception as exc:  # noqa: BLE001 - health must not raise
        drive = "unavailable"
        error = f"{type(exc).__name__}: {exc}"
        dates = set()
    return {
        "status": "ok",
        "catalog": "ready" if drive == "ok" else "degraded",
        "drive": drive,
        "dates": len(dates),
        "error": error,
    }


@app.get("/v1/trades/dates")
def trades_dates(x_api_key: str | None = Header(default=None)) -> dict:
    _require_api_key(x_api_key)
    try:
        dates = sorted(dates_index.refresh())
    except Exception as exc:  # noqa: BLE001 - surfaced as 503
        raise HTTPException(status_code=503, detail=f"drive listing failed: {exc}") from exc
    return {
        "min_date": dates[0] if dates else None,
        "max_date": dates[-1] if dates else None,
        "dates": dates,
    }


@app.get("/v1/trades/symbols")
def trades_symbols(
    date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    x_api_key: str | None = Header(default=None),
) -> dict:
    _require_api_key(x_api_key)
    day = _parse_day(date)
    try:
        known = dates_index.refresh()
    except Exception as exc:  # noqa: BLE001 - surfaced as 503
        raise HTTPException(status_code=503, detail=f"drive listing failed: {exc}") from exc
    if day not in known:
        raise HTTPException(status_code=404, detail=f"no trades data for date: {day}")
    try:
        symbols = catalog.symbols(day)
    except Exception as exc:  # noqa: BLE001 - surfaced as 503
        raise HTTPException(status_code=503, detail=f"query failed: {exc}") from exc
    return {"date": day, "symbols": symbols}


@app.post("/v1/trades/query")
def trades_query(
    query: TradesQuery,
    format: Literal["json", "parquet"] | None = Query(default=None),
    x_api_key: str | None = Header(default=None),
):
    _require_api_key(x_api_key)
    days = _resolve_days(query)
    windows = _resolve_windows(query, days)
    symbols = _norm_symbols(query.symbols)
    format_name = format or query.format
    limit = query.limit or (
        settings.json_row_limit if format_name == "json" else settings.parquet_row_limit
    )
    if format_name == "parquet":
        if limit > settings.parquet_row_limit:
            raise HTTPException(
                status_code=413,
                detail=f"parquet limit is {settings.parquet_row_limit} rows",
            )
        try:
            total = catalog.count(days=days, symbols=symbols, windows=windows)
        except Exception as exc:  # noqa: BLE001 - surfaced as 503
            raise HTTPException(status_code=503, detail=f"query failed: {exc}") from exc
        if total > limit:
            raise HTTPException(
                status_code=413, detail=f"query matches {total} rows, over the limit"
            )
        target = catalog.temp_parquet_path()
        try:
            catalog.export_parquet(
                days=days,
                target=target,
                symbols=symbols,
                windows=windows,
                limit=limit,
                offset=query.offset,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as 503
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=503, detail=f"query failed: {exc}") from exc
        return FileResponse(
            target,
            media_type="application/octet-stream",
            filename=f"trades-{days[0]}.parquet",
            background=BackgroundTask(lambda: target.unlink(missing_ok=True)),
        )

    if limit > settings.json_row_limit:
        raise HTTPException(
            status_code=413, detail=f"JSON limit is {settings.json_row_limit} rows"
        )
    try:
        total = catalog.count(days=days, symbols=symbols, windows=windows)
    except Exception as exc:  # noqa: BLE001 - surfaced as 503
        raise HTTPException(status_code=503, detail=f"query failed: {exc}") from exc
    if total > limit:
        raise HTTPException(
            status_code=413, detail=f"query matches {total} rows, over the limit"
        )
    try:
        rows = catalog.query_rows(
            days=days,
            symbols=symbols,
            windows=windows,
            limit=limit,
            offset=query.offset,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced as 503
        raise HTTPException(status_code=503, detail=f"query failed: {exc}") from exc
    return JSONResponse(
        content=jsonable_encoder(
            {
                "count": len(rows),
                "total": total,
                "limit": limit,
                "offset": query.offset,
                "rows": rows,
            }
        )
    )
