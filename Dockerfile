# Trades raw-tick API — Render Free tier image.
# python:3.12-slim + rclone (pinned) + FastAPI/DuckDB.
# Runs unprivileged as `appuser`; the dataset is never copied into the
# image — it is read from Google Drive at runtime through rclone serve.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # rclone remote defaults (token comes from the environment at run time)
    RCLONE_CONFIG_DRIVE_TYPE=drive \
    # rclone reads its config from env vars only; never write a config file
    RCLONE_CONFIG_DRIVE_ROOT_FOLDER_ID=1WA3zOGmjGIpA2wqk8jL7xDuuhDx8ow81 \
    HOME=/home/appuser

# rclone (pinned version) + curl (readiness probe in entrypoint.sh).
# NOTE: the ARG must NOT be named RCLONE_VERSION — rclone treats any
# RCLONE_* env var as a flag, and RCLONE_VERSION maps to its boolean
# --version flag, which breaks `rclone version` during the build.
ARG RCLONE_VER=1.76.0
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && curl -fsSL -o /tmp/rclone.deb \
        "https://downloads.rclone.org/v${RCLONE_VER}/rclone-v${RCLONE_VER}-linux-amd64.deb" \
    && dpkg -i /tmp/rclone.deb \
    && rm /tmp/rclone.deb \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && rclone version

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Non-root user; DuckDB's httpfs extension is baked into the image here
# so the container does not need to download it at startup.
# NOTE: /home/appuser must be owned by appuser — the DuckDB INSTALL step
# below (and the app's own INSTALL at runtime) writes ~/.duckdb, and
# `useradd -m` alone left it root-owned in the Render build.
RUN useradd -m -d /home/appuser appuser \
    && mkdir -p /home/appuser \
    && chown -R appuser:appuser /home/appuser /app
COPY --chown=appuser:appuser app/ ./app/
COPY --chown=appuser:appuser entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh

USER appuser
RUN python -c "import duckdb; duckdb.sql(\"INSTALL httpfs\"); duckdb.sql(\"LOAD httpfs\"); print('httpfs extension ready')"

EXPOSE 8000
ENTRYPOINT ["./entrypoint.sh"]
