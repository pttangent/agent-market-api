"""Date discovery through the local rclone `serve http` instance.

Design note: the app never talks to the Google Drive API directly and
never handles OAuth tokens itself. rclone owns Drive authentication (its
token comes from the RCLONE_CONFIG_DRIVE_TOKEN environment variable) and
serves the market-api-data tree on localhost. This module only reads
rclone's plain HTML directory listings to learn which trade dates exist,
so the only credential path in the whole deployment is rclone's.

Listing format (rclone serve http, pinned v1.76.0 in the Dockerfile):
each directory page contains links like
    <a href="year=2026/">year=2026/</a>
hrefs are URL-encoded; entry names are taken from the href, not the
link text, and a trailing "/" marks a directory.
"""
from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request

from .config import Settings

_HREF_RE = re.compile(r'href="([^"]+)"')


def _list_dir(base_url: str, path: str, timeout: float = 10.0) -> list[str]:
    """Return the directory entry names at ``path`` under ``base_url``.

    Raises OSError / urllib.error.URLError when the serve instance is
    unreachable, and ValueError when the page is not a listing.
    """
    url = base_url + "/" + "/".join(
        urllib.parse.quote(part, safe="=") for part in path.split("/") if part
    ) + "/"
    req = urllib.request.Request(url, headers={"User-Agent": "trades-api/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", "replace")
    names: list[str] = []
    for href in _HREF_RE.findall(html):
        # rclone v1.76 emits entry links as "./name/" plus "?download=zip"
        # siblings and "#..." anchors; only plain "./name/" entries count.
        if "?" in href or "#" in href:
            continue
        if href.startswith("./"):
            href = href[2:]
        if href in ("", ".", "..", "../", "/"):
            continue
        name = urllib.parse.unquote(href).rstrip("/")
        if not name or "/" in name or name in names:
            continue
        names.append(name)
    return names


class DateIndex:
    """Cached set of available trade dates (YYYY-MM-DD strings)."""

    def __init__(self, settings: Settings) -> None:
        self._base = settings.file_base_url
        self._ttl = settings.dates_cache_ttl
        self._dates: set[str] = set()
        self._loaded_at: float = 0.0
        self._error: str | None = None

    def refresh(self, force: bool = False) -> set[str]:
        now = time.monotonic()
        if not force and self._dates and now - self._loaded_at < self._ttl:
            return self._dates
        dates: set[str] = set()
        try:
            for year in _list_dir(self._base, "trades_raw"):
                if not year.startswith("year="):
                    continue
                for month in _list_dir(self._base, f"trades_raw/{year}"):
                    if not month.startswith("month="):
                        continue
                    for day in _list_dir(self._base, f"trades_raw/{year}/{month}"):
                        if day.startswith("trade_date_et="):
                            dates.add(day.split("=", 1)[1])
            self._dates = dates
            self._loaded_at = now
            self._error = None
        except Exception as exc:  # noqa: BLE001 - surfaced via .error
            self._error = f"{type(exc).__name__}: {exc}"
            if not self._dates:
                raise
        return self._dates

    @property
    def error(self) -> str | None:
        return self._error


def file_url(base_url: str, day: str) -> str:
    """Deterministic Parquet URL for one trade date.

    File names are fixed by the converter:
    part-trades-raw-YYYYMMDD.parquet
    """
    y, m, _ = day.split("-")
    stem = day.replace("-", "")
    path = (
        f"trades_raw/year={y}/month={m}/trade_date_et={day}/"
        f"part-trades-raw-{stem}.parquet"
    )
    return base_url + "/" + "/".join(
        urllib.parse.quote(part, safe="=") for part in path.split("/")
    )
