# Trades Raw-Tick API — Render deployment package

FastAPI + DuckDB service that answers raw-tick queries over the Parquet
files in Google Drive (`market-api-data/trades_raw/`). The dataset is
**never copied anywhere**: the container reads it from Drive on demand
through a local `rclone serve http` instance, and DuckDB fetches only
the Parquet footer + the column chunks a query touches (HTTP Range
requests). This package is the Render fallback host; the user plans to
retry Oracle later.

## Layout

| File | What it is |
|---|---|
| `app/main.py` | FastAPI app: auth + the four endpoints |
| `app/catalog.py` | DuckDB queries (fresh connection per query, 512 MB tuning) |
| `app/drive.py` | Trade-date discovery via rclone's directory listings |
| `app/config.py` | Environment-based settings |
| `entrypoint.sh` | Starts `rclone serve http`, waits for it, starts uvicorn |
| `Dockerfile` | python:3.12-slim, rclone 1.76.0, non-root `appuser` |
| `requirements.txt` | fastapi, uvicorn, duckdb 1.4.2, httpx (pinned, verified) |
| `render.yaml` | Render Blueprint: free plan, health check `/health` |
| `tests/` | Synthetic-data generator + 25-check smoke test |

## Endpoints (auth: `X-API-Key` header on all `/v1/*`)

- `GET /health` — public. Always answers 200 (Render's health check);
  the body reports `catalog: ready|degraded` and how many dates were found.
- `GET /v1/trades/dates` — `{min_date, max_date, dates[]}`.
- `GET /v1/trades/symbols?date=YYYY-MM-DD` — tickers traded that day.
- `POST /v1/trades/query` — raw ticks. Body:
  ```json
  {
    "date": "2026-01-02",
    "dates": ["2026-01-02", "2026-01-03"],
    "symbols": ["AAPL"],
    "start": "14:30:00",
    "end": "15:00:00",
    "format": "json",
    "limit": 50000,
    "offset": 0
  }
  ```
  - `date` (one day) or `dates` (up to 5 days) is required.
  - `start`/`end` filter on `sip_timestamp` (consolidated-tape time,
    nanosecond epoch). `"HH:MM:SS"` means that wall time in
    America/New_York, applied **per day**; a full ISO-8601 datetime with
    a timezone is one absolute window. `end` is exclusive.
  - `symbols` are matched case-insensitively (tickers are stored uppercase).
  - JSON is capped at 50,000 rows, Parquet at 100,000 — the cap applies
    to the **whole result set**, not one page: a query matching more
    rows answers 413, so narrow it (symbol / time range) or use
    `format: "parquet"` and page with `limit`/`offset`.
  - Response rows carry all 13 raw columns. `size` is float64
    (March files contain fractional sizes like 0.421).

## How to deploy

1. **Put this directory in a Git repo** (public or private; Render can
   deploy from GitHub, GitLab, or Bitbucket). The repo root must contain
   `Dockerfile`, `render.yaml`, `requirements.txt`, `app/`,
   `entrypoint.sh`. Render builds the image itself — no local Docker
   needed.
2. In the [Render dashboard](https://dashboard.render.com/), **New →
   Blueprint**, point it at the repo. It will create the `free` web
   service `trades-raw-tick-api` (region Singapore) from `render.yaml`.
   Or create a Web Service manually: Runtime **Docker**, Plan **Free**,
   Dockerfile path `./Dockerfile`, Health Check Path `/health`.
3. **Set the environment variables** in the Render service settings
   (see below). `MARKET_API_KEY` and `RCLONE_CONFIG_DRIVE_TOKEN` are
   secret — paste them in Render's dashboard, never commit them.
4. First deploy takes a few minutes (image build + `rclone serve`
   start). Check `GET /health` — `"catalog": "ready"` and a nonzero
   `dates` count mean Drive is connected.

## Environment variables

| Variable | Required | What it is |
|---|---|---|
| `MARKET_API_KEY` | yes | Long random key for `X-API-Key`. Generate one (e.g. `openssl rand -hex 32`). Same name as the existing market-api service. |
| `RCLONE_CONFIG_DRIVE_TOKEN` | yes | rclone Drive OAuth token JSON (`{"access_token":...,"token_type":"Bearer","refresh_token":...,"expiry":...}`). Obtained once via `rclone authorize` (see below). rclone refreshes it by itself; the app never sees it. |
| `RCLONE_CONFIG_DRIVE_CLIENT_ID` / `RCLONE_CONFIG_DRIVE_CLIENT_SECRET` | no | Only if the token was minted with a custom Google OAuth client. Leave unset to use rclone's built-in client. |
| `DRIVE_ROOT_FOLDER_ID` | no | Folder ID of `market-api-data`. Default `1WA3zOGmjGIpA2wqk8jL7xDuuhDx8ow81`. (A folder ID, not a secret.) |
| `DUCKDB_MEMORY_LIMIT` | no | Default `400MB`. |
| `DUCKDB_THREADS` | no | Default `1`. |
| `DRIVE_DATES_CACHE_TTL_SECONDS` | no | Date-list cache TTL. Default `900`. |
| `HOST` / `PORT` | no | `PORT` is set by Render automatically. |

## Getting the Drive token (one-time, needs the user in a browser)

On a machine with rclone installed (this VM works — no user computer
needed), run:

```bash
rclone authorize "drive"
```

It prints a URL: open it in a browser, sign in as
**pttangentstudio@gmail.com**, allow Drive access, and paste the code
back into the terminal. rclone prints a token JSON — copy the whole
JSON object into Render's `RCLONE_CONFIG_DRIVE_TOKEN` env var.
The token contains a `refresh_token`, so it stays valid without
further browser steps. (If a service account is preferred instead,
share `market-api-data` with it as Viewer and set
`RCLONE_CONFIG_DRIVE_SERVICE_ACCOUNT_CREDENTIALS` — but that needs a
GCP project, which the user does not have, so OAuth is the default.)

## Drive-access design (why rclone serve, not mount)

- **`rclone mount` was rejected**: it needs FUSE (`/dev/fuse` +
  `SYS_ADMIN`), which Render's unprivileged containers do not provide;
  the mount would fail with "operation not permitted".
- **Direct Drive download URLs were rejected**: every query would need
  per-file Drive IDs plus token refresh inside the app, and DuckDB's
  bearer-secret handling for `alt=media` URLs is fiddly.
- **Chosen: `rclone serve http` on localhost + DuckDB httpfs.**
  rclone owns Drive auth and refresh; it serves byte ranges, so DuckDB
  reads Parquet the same way it reads local files (same `read_parquet`
  code as the existing service). Date discovery reads rclone's
  directory listings — the app never calls the Drive API and never
  handles a token. No dataset copy, no disk cache.

## Cold start and Render Free limits

- The free service **sleeps after 15 min idle**; the first request
  after sleep takes ~60 s to wake (container start + rclone serve +
  first DuckDB query). Later requests are fast.
- **512 MB RAM / 0.1 CPU**: DuckDB is capped at 400 MB and 1 thread;
  a single-symbol single-day query streams through the Parquet file
  without loading it. Wide queries (a whole day, all tickers) can
  still be slow — keep queries selective.
- **Ephemeral disk**: Parquet exports are written to `/tmp` and
  deleted after download. Nothing persists between restarts; the date
  cache rebuilds from Drive listings on first request.
- **750 instance-hours/month** on the free plan is enough for one
  always-on service, but sleep/wake cycles count as running time only
  while awake.

## What was verified locally (2026-12-04, this VM)

- App imports and compiles; **25/25 smoke tests pass** against
  synthetic Parquet (same 13-column schema, fractional sizes) served
  by real rclone 1.76.0 `serve http` — dates discovery, symbols,
  time-range filtering (incl. per-day windows on multi-day queries),
  pagination, 401/404/400/413, Parquet export.
- Real `entrypoint.sh` + uvicorn end-to-end run: `/health` reports
  `ready`, query returns 300/300 rows; uvicorn ~100 MB RSS,
  rclone ~65 MB RSS at idle on tiny files.
- DuckDB httpfs extension loads; Range-based Parquet reads confirmed.
- `tests/smoke_test.py` — run it with:
  ```bash
  python tests/make_synthetic.py /tmp/synth-data
  rclone serve http /tmp/synth-data --addr 127.0.0.1:8080 &
  MARKET_API_KEY=test-key TRADES_FILE_BASE_URL=http://127.0.0.1:8080 \
    python tests/smoke_test.py
  ```

## What was NOT verified (needs the real deployment)

- **Docker image build**: `docker` is not installed on this VM
  (and dockerd is unusable here — it needs `--iptables=false` and
  image pulls fail through the VM's TLS-intercepting egress proxy).
  The Dockerfile was not built locally. Render's builder does the
  build; if it fails, the failure will be in Render's build logs.
  The rclone .deb URL in the Dockerfile was checked (HTTP 200).
- **Real Drive data**: no Parquet was downloaded (too large) and no
  Drive token exists yet, so queries against real 100M-row day files
  are untested. First-deploy checklist: `/health` shows the real date
  count; `GET /v1/trades/symbols?date=2026-01-02` returns ~11,950
  tickers; a one-symbol 30-minute query returns rows in seconds.
- **The entrypoint's Drive-remote path** (`rclone serve` against the
  real Drive remote) was tested only with a local directory as the
  serve root; the Drive remote path uses the same rclone code with
  `RCLONE_CONFIG_DRIVE_*` env vars.

## Still needed from the user before deploy

1. **Drive OAuth authorization** (one browser step, ~2 min): run
   `rclone authorize "drive"` and paste the resulting token JSON into
   Render's `RCLONE_CONFIG_DRIVE_TOKEN`. No way around the browser step.
2. **A Git repo** holding this directory (or another way to get the code
   to Render — e.g. Render's "deploy from a public repo" / Docker Hub
   image). The user has GitHub (`pttangent`); the repo name is their
   choice.
3. **A Render account** (free, email or GitHub sign-up, no card) and the
   `MARKET_API_KEY` value (generate one random string and keep it).
4. **Decision**: keep Render as the fallback while Oracle is retried
   later (per the user's instruction) — nothing in this package assumes
   Render is permanent.
