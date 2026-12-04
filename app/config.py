"""Environment-based settings for the trades raw-tick API.

All credentials come from environment variables only. Nothing secret is
ever written to disk by this service: the Drive OAuth token is passed to
rclone through the RCLONE_CONFIG_DRIVE_TOKEN environment variable, and
rclone (not this app) owns refreshing it.
"""
from __future__ import annotations

import os


class Settings:
    def __init__(self) -> None:
        self.api_key = os.environ.get("MARKET_API_KEY", "")
        if not self.api_key:
            raise ValueError("MARKET_API_KEY is required")

        # Base URL of the rclone `serve http` instance that exposes the
        # market-api-data tree (Drive) on localhost. Overridden in local
        # tests to point at a local rclone serve of synthetic data.
        self.file_base_url = os.environ.get(
            "TRADES_FILE_BASE_URL", "http://127.0.0.1:8080"
        ).rstrip("/")

        # Folder ID of market-api-data on Google Drive (public identifier,
        # not a secret). Used only to build the rclone remote root.
        self.drive_root_folder_id = os.environ.get(
            "DRIVE_ROOT_FOLDER_ID", "1WA3zOGmjGIpA2wqk8jL7xDuuhDx8ow81"
        )

        # DuckDB resource caps for the Render Free tier (512 MB RAM, 0.1 CPU).
        self.duckdb_memory_limit = os.environ.get("DUCKDB_MEMORY_LIMIT", "400MB")
        self.duckdb_threads = int(os.environ.get("DUCKDB_THREADS", "1"))

        # How long the discovered date list is cached (seconds).
        self.dates_cache_ttl = int(os.environ.get("DRIVE_DATES_CACHE_TTL_SECONDS", "900"))

        self.host = os.environ.get("HOST", "0.0.0.0")
        self.port = int(os.environ.get("PORT", "8000"))

        # Row caps, mirroring the existing market-api service.
        self.json_row_limit = int(os.environ.get("JSON_ROW_LIMIT", "50000"))
        self.parquet_row_limit = int(os.environ.get("PARQUET_ROW_LIMIT", "100000"))
        # Max days a single query may span (bounds the work per request).
        self.max_query_days = int(os.environ.get("MAX_QUERY_DAYS", "5"))


def load_settings() -> Settings:
    return Settings()
