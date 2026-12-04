#!/bin/sh
# Container entrypoint: expose the Drive dataset on localhost via
# rclone `serve http`, then start the API.
#
# Why serve http instead of `rclone mount`: Render containers run
# unprivileged (no /dev/fuse, no SYS_ADMIN), so a FUSE mount fails
# with "operation not permitted". `serve http` needs no privileges and
# still serves byte-range requests, which is all DuckDB's httpfs
# needs to read Parquet column chunks on demand.
#
# The rclone remote is configured entirely from environment variables
# (RCLONE_CONFIG_DRIVE_*); no config file or credential is written to
# disk. The remote root is the market-api-data folder, so the served
# tree starts at trades_raw/ (and bars_1m/, bars_1d/ if ever needed).
set -eu

RCLONE_ADDR="${RCLONE_ADDR:-127.0.0.1:8080}"

# Serve path: the Drive remote by default. Overridable for local
# end-to-end tests (e.g. RCLONE_SERVE_PATH=/tmp/synth-data serves a
# local directory instead of Drive).
SERVE_PATH="${RCLONE_SERVE_PATH:-drive:}"

# Fail fast when the Drive token is missing instead of serving an
# empty tree and confusing the API with 404s. (Only applies to the
# Drive remote; a local serve path needs no token.)
case "$SERVE_PATH" in
  drive:*)
    if [ -z "${RCLONE_CONFIG_DRIVE_TOKEN:-}" ]; then
      echo "entrypoint: RCLONE_CONFIG_DRIVE_TOKEN is not set" >&2
      exit 1
    fi
    ;;
esac

# Serve the market-api-data folder (root_folder_id pins the remote to
# that folder instead of the whole Drive).
rclone serve http \
  --addr "$RCLONE_ADDR" \
  --read-only \
  --no-modtime \
  --log-level INFO \
  "$SERVE_PATH" &
RCLONE_PID=$!

# Wait until the local server answers before starting uvicorn.
for _ in $(seq 1 60); do
  if curl -fsS -o /dev/null "http://$RCLONE_ADDR/trades_raw/" 2>/dev/null; then
    break
  fi
  sleep 1
done
if ! curl -fsS -o /dev/null "http://$RCLONE_ADDR/trades_raw/" 2>/dev/null; then
  echo "entrypoint: rclone serve did not become ready" >&2
  kill "$RCLONE_PID" 2>/dev/null || true
  exit 1
fi
echo "entrypoint: rclone serve ready on $RCLONE_ADDR"

# Shut rclone down with the API process.
trap 'kill "$RCLONE_PID" 2>/dev/null || true' EXIT

exec uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}" --workers 1
