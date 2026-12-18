FROM python:3.12-slim AS dws
COPY deploy/install_dws.py /tmp/install_dws.py
RUN python /tmp/install_dws.py --directory /opt/dws && /opt/dws/dws auth login --help >/dev/null

FROM python:3.12-slim AS runtime
COPY --from=dws /opt/dws /opt/dws

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates ffmpeg fonts-noto-cjk libreoffice-calc libreoffice-impress libreoffice-writer poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 kb \
    && useradd --uid 10001 --gid 10001 --home-dir /tmp/kb-home --no-create-home kb \
    && install -d -m 0700 -o 10001 -g 10001 /var/lib/kb-employee-dws

WORKDIR /srv/kb
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/kb-home \
    PATH=/srv/kb/.venv/bin:$PATH
COPY pyproject.toml uv.lock ./
RUN /usr/local/bin/python -m pip install --no-cache-dir uv==0.11.16 \
    && uv sync --locked --no-dev --no-install-project --no-cache \
    && /usr/local/bin/python -m pip uninstall -y uv
COPY app/ ./app/
COPY db/migrations/ ./db/migrations/
COPY deploy/worker-events.json ./deploy/worker-events.json

USER 10001:10001
ENV DWS_EXECUTABLE=/opt/dws/dws DWS_EMPLOYEE_STATE_DIR=/var/lib/kb-employee-dws KB_DWS_REQUIRED=true
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
