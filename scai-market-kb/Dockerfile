ARG PYTHON_IMAGE=python:3.12-slim
ARG DOWNLOAD_RETRIES=5
ARG DOWNLOAD_TIMEOUT=90
FROM ${PYTHON_IMAGE} AS base

FROM base AS system
ARG DOWNLOAD_RETRIES
ARG DOWNLOAD_TIMEOUT
ARG DEBIAN_MIRROR
ARG DEBIAN_SECURITY_MIRROR
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    --mount=type=bind,source=deploy/build/apt.py,target=/tmp/apt.py \
    python /tmp/apt.py \
    ca-certificates ffmpeg fonts-noto-cjk libreoffice-calc libreoffice-impress libreoffice-writer poppler-utils \
    && groupadd --gid 10001 kb \
    && useradd --uid 10001 --gid 10001 --home-dir /tmp/kb-home --no-create-home kb \
    && install -d -m 0700 -o 10001 -g 10001 /var/lib/kb-employee-dws

FROM base AS dependencies
WORKDIR /srv/kb
ARG DOWNLOAD_RETRIES
ARG DOWNLOAD_TIMEOUT
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,source=deploy/build/uv.txt,target=/tmp/uv.txt \
    python -m pip install --disable-pip-version-check --only-binary=:all: \
    --retries "$DOWNLOAD_RETRIES" --timeout "$DOWNLOAD_TIMEOUT" --index-url "$PIP_INDEX_URL" \
    --require-hashes -r /tmp/uv.txt
COPY pyproject.toml uv.lock ./
ARG PYTHON_INDEX_URL
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=deploy/build/sync.sh,target=/tmp/sync.sh \
    UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy sh /tmp/sync.sh

# An optional named build context supplies just the offline archive, never a host directory.
FROM scratch AS dws-archive
FROM base AS dws
ARG DOWNLOAD_RETRIES
ARG DOWNLOAD_TIMEOUT
ARG DWS_BASE_URL
ARG DWS_OFFLINE=0
COPY deploy/install_dws.py /tmp/install_dws.py
RUN --mount=type=bind,from=dws-archive,target=/tmp/offline \
    if [ "$DWS_OFFLINE" = 1 ]; then \
      set -- --archive /tmp/offline/dws.tar.gz; \
    else set --; fi; \
    python /tmp/install_dws.py --directory /opt/dws --base-url "$DWS_BASE_URL" "$@" \
    --retries "$DOWNLOAD_RETRIES" --timeout "$DOWNLOAD_TIMEOUT" \
    && /opt/dws/dws auth login --help >/dev/null

FROM system AS runtime
WORKDIR /srv/kb
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/kb-home \
    PATH=/srv/kb/.venv/bin:$PATH
COPY --from=dependencies /srv/kb/.venv ./.venv
COPY --from=dws /opt/dws /opt/dws
COPY app/ ./app/
COPY db/migrations/ ./db/migrations/
COPY deploy/worker-events.json ./deploy/worker-events.json

USER 10001:10001
ENV DWS_EXECUTABLE=/opt/dws/dws DWS_EMPLOYEE_STATE_DIR=/var/lib/kb-employee-dws KB_DWS_REQUIRED=true
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
