#!/usr/bin/env bash
# Jenkins exports parameters as environment variables. Never evaluate them as shell code.
set -euo pipefail
fail() { echo "$1" >&2; exit 2; }
export DOWNLOAD_RETRIES="${KB_DOWNLOAD_RETRIES:-5}" DOWNLOAD_TIMEOUT="${KB_DOWNLOAD_TIMEOUT:-90}"
[[ $DOWNLOAD_RETRIES =~ ^([0-9]|10)$ ]] || fail 'KB_DOWNLOAD_RETRIES 应为 0 至 10'
[[ $DOWNLOAD_TIMEOUT =~ ^[1-9][0-9]{0,2}$ && $DOWNLOAD_TIMEOUT -le 600 ]] || fail 'KB_DOWNLOAD_TIMEOUT 应为 1 至 600'

for key in KB_DEBIAN_MIRROR KB_DEBIAN_SECURITY_MIRROR KB_PYPI_INDEX KB_DEPENDENCY_INDEX KB_DWS_BASE_URL; do
    url=${!key:-}
    [[ -n $url ]] || continue
    [[ $url =~ ^https://[a-zA-Z0-9.-]+(:[0-9]+)?(/[a-zA-Z0-9._~+/-]*)?$ ]] ||
        fail "$key 请填写 HTTPS 地址，不可包含账号、密码或查询参数"
done
export PIP_INDEX_URL="${KB_PYPI_INDEX:-https://pypi.org/simple}"
export PYTHON_INDEX_URL="${KB_DEPENDENCY_INDEX:-$PIP_INDEX_URL}"

if [[ $1 = tests ]]; then
    sh deploy/build/sync.sh
    exec uv run --no-sync python -m tests.run_kb_checks
fi
[[ $1 = image && $# = 3 ]] || fail 'Usage: jenkins.sh tests | image TAG REVISION'
args=(--progress=plain --label "org.opencontainers.image.revision=$3" -t "$2"
      --build-arg DOWNLOAD_RETRIES --build-arg DOWNLOAD_TIMEOUT --build-arg PIP_INDEX_URL)
if [[ -n ${KB_PYTHON_IMAGE:-} ]]; then
    [[ $KB_PYTHON_IMAGE =~ ^[a-zA-Z0-9._:/-]+(@sha256:[a-f0-9]{64})?$ ]] || fail '基础镜像引用无效'
    args+=(--build-arg "PYTHON_IMAGE=$KB_PYTHON_IMAGE")
fi
if [[ -n ${KB_DEPENDENCY_INDEX:-} ]]; then args+=(--build-arg PYTHON_INDEX_URL); fi
for key in KB_DEBIAN_MIRROR KB_DEBIAN_SECURITY_MIRROR KB_DWS_BASE_URL; do
    if [[ -n ${!key:-} ]]; then args+=(--build-arg "${key#KB_}=${!key}"); fi
done
tmp=$(mktemp -d)
trap 'rm -f "$tmp/log" "$tmp/archive/dws.tar.gz"; rmdir "$tmp/archive" "$tmp"' EXIT
mkdir "$tmp/archive"
# Path supplied by the build node, never a user-selectable Jenkins file parameter.
if [[ -n ${KB_DWS_ARCHIVE:-} ]]; then
    [[ -z ${KB_DWS_BASE_URL:-} ]] || fail 'DWS 离线包和下载地址只能选一个'
    [[ -f $KB_DWS_ARCHIVE && -r $KB_DWS_ARCHIVE ]] || fail 'DWS 离线包不可读'
    cp -- "$KB_DWS_ARCHIVE" "$tmp/archive/dws.tar.gz"
    args+=(--build-context "dws-archive=$tmp/archive" --build-arg DWS_OFFLINE=1)
fi

# Docker resolves FROM before any RUN instruction. Retry only registry transport
# failures here. Package managers and the DWS installer handle their own retries.
export DOCKER_BUILDKIT=1
log="$tmp/log"
for ((n=0; ; n++)); do
    if docker build "${args[@]}" . 2>&1 | tee "$log"; then exit 0; fi
    if (( n >= DOWNLOAD_RETRIES )) ||
       ! grep -Ei 'failed to (resolve source metadata|fetch anonymous token|do request|copy: httpReadSeeker)' "$log" |
         grep -Eiq 'timeout|timed out|EOF|connection reset|temporary failure|429|50[0234]'; then
        exit 1
    fi
    echo "基础镜像仓库连接异常，重试 $((n+1))/$DOWNLOAD_RETRIES" >&2
    sleep "$(( n < 4 ? 2 ** n : 16 ))"
done
