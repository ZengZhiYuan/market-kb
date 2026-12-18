#!/bin/sh
# Local checks only. Never mount a live credentials directory in a build.
set -eu
image=${1:?Pass the verified local image ID}
platform=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")
[ "$platform" = linux/amd64 ] || { echo "ACK expects linux/amd64, got $platform" >&2; exit 1; }
docker run --rm --pull never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777 \
    --tmpfs /var/lib/kb-employee-dws:rw,noexec,nosuid,nodev,mode=0700,uid=10001,gid=10001 \
    "$image" sh -ec '
        test "$(id -u):$(id -g)" = 10001:10001
        test "$DWS_EXECUTABLE" = /opt/dws/dws
        test "$DWS_EMPLOYEE_STATE_DIR" = /var/lib/kb-employee-dws
        test "$KB_DWS_REQUIRED" = true
        test -x "$DWS_EXECUTABLE"
        python -m app.dingtalk.employee.preflight
        python -c "from app.migrate import load_migrations; import app.main, app.dingtalk.employee.archive, app.dingtalk.employee.network_check; raise SystemExit(len(load_migrations()) != 39)"
    '
echo "Production image OK: linux/amd64, offline DWS, UID/GID 10001, schema 39"
