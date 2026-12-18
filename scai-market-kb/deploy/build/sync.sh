#!/bin/sh
# Run in the project directory, both on the Jenkins test host and in the dependency stage.
set -eu
export UV_HTTP_RETRIES="${DOWNLOAD_RETRIES:-5}" UV_HTTP_TIMEOUT="${DOWNLOAD_TIMEOUT:-90}"
index=${PYTHON_INDEX_URL:-${PIP_INDEX_URL:-https://pypi.org/simple}}
if [ "${index%/}" = https://pypi.org/simple ]; then
    exec uv sync --locked --no-dev --no-install-project
fi

# uv.lock contains upstream download URLs. Export the exact pins and hashes offline
# before resolving those same artifacts against the selected PEP 503 mirror.
req=$(mktemp)
trap 'rm -f "$req"' EXIT
uv export --locked --offline --no-dev --no-emit-project --format requirements-txt --no-header > "$req"
if [ ! -x .venv/bin/python ]; then
    uv venv .venv
fi
uv pip sync --python .venv/bin/python --require-hashes --default-index "$index" "$req"
