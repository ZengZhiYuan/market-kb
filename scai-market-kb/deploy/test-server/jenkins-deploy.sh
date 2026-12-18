#!/bin/bash
# 由管理员审阅后固定安装。不要让 sudo 直接运行 Jenkins 工作区内的文件。
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
die() { echo "$*" >&2; exit 1; }
[[ $EUID == 0 && $# == 5 ]] || die '需要管理员身份和 5 个参数'
mode=$1 rev=$2 build=$3 id=$4 manifest=$5
[[ $mode =~ ^(CHECK|DEPLOY|MIGRATE_AND_DEPLOY)$ && $rev =~ ^[0-9a-f]{40}$ &&
   $build =~ ^[0-9]{1,15}$ && $id =~ ^sha256:[0-9a-f]{64}$ &&
   $manifest =~ ^[0-9a-f]{64}$ ]] || die '参数格式不正确'

private=/opt/scai-kb-test/private
env_dir=$private/env
releases=$private/releases
project=/opt/scai-kb-test/repo-master/scai-market-kb/deploy
image=scai-market-kb:test-${rev:0:12}-j$build
api=scai-kb-test-api-1
worker=scai-kb-test-file-worker-1
source_worker=scai-kb-test-source-worker-1
cd "$private"
exec 9>"$private/.knowledge-cutover.lock"
flock -n 9 || die '另一次发布正在进行'
for dir in "$env_dir" "$releases"; do
    [[ -d $dir && ! -L $dir && $(stat -c '%u:%g:%a' "$dir") == 0:0:700 ]] ||
        die "目录必须为 root:root 0700：$dir"
done
for name in deploy web files source ops; do
    file=$env_dir/$name.env
    [[ -s $file && -f $file && ! -L $file && $(stat -c '%u:%g:%a' "$file") == 0:0:600 ]] ||
        die "固定配置必须为非空的 root:root 0600 普通文件：$file"
done
[[ ! -e $private/current || -L $private/current ]] || die 'current 已被非链接文件占用'
# 不继承 Jenkins 的 Docker 上下文、Compose 变量或工作区 .env。
engine() { env -i PATH="$PATH" HOME=/root docker "$@"; }
label() { engine inspect -f "{{index .Config.Labels \"com.docker.compose.project.$2\"}}" "$1"; }
old_yaml=$(label "$api" config_files)
old_env=$(label "$api" environment_file)
old=${old_yaml%/*}
[[ $old =~ ^/opt/scai-kb-test/private/(releases/)?release-[a-zA-Z0-9-]+$ &&
   $old_yaml == "$old/compose.pilot.yaml" && $old_env == "$old/deploy.env" &&
   $(label "$api" working_dir) == "$project" && -d $project ]] || die '当前发布路径异常'
current_manifest=$(sha256sum "$old_yaml" | cut -d' ' -f1)
# 仅允许 4dd898e → 6773b5f 的 OSS 配置变更。不要读取 Jenkins 工作区内的 YAML。
if [[ $current_manifest != "$manifest" ]]; then
    echo "Compose 校验值：当前 $current_manifest，标签 $manifest"
    [[ $current_manifest == 50f5483f61985de93e83dd22f604842945521212e35dba3b44cf2fe1435b29cb &&
       $manifest == 22b871e58d993d074c6354d803e004b3e0d7ed9f1df070a1bbfd2c236a4a0be0 ]] ||
        die '标签与当前 Compose 文件不同，请先审核部署配置变更'
fi
running=$(engine ps --filter label=com.docker.compose.project=scai-kb-test --format '{{.Names}}' | sort)
old_services=(api file-worker)
containers=("$api" "$worker")
enable_source=false
if grep -qx 'KB_ENABLE_SOURCE_WORKER=true' "$env_dir/deploy.env"; then
    enable_source=true
    if [[ $running == "$api"$'\n'"$worker"$'\n'"$source_worker" ]]; then
        old_services+=(source-worker)
        containers+=("$source_worker")
    fi
fi
[[ $running == "$(printf '%s\n' "${containers[@]}")" ]] ||
    die '运行中的服务与预期不符，需要人工核查'
old_image=$(sed -n 's/^KB_IMAGE=//p' "$old_env")
[[ $old_image =~ ^scai-market-kb:test-[a-zA-Z0-9_.-]+$ && $old_image != "$image" ]] || die '旧镜像标签异常'
old_id=$(engine image inspect -f '{{.Id}}' "$old_image")
for service in "${containers[@]}"; do
    [[ $(label "$service" config_files) == "$old_yaml" &&
       $(label "$service" environment_file) == "$old_env" &&
       $(engine inspect -f '{{.Image}}' "$service") == "$old_id" ]] || die '旧配置与运行容器不一致'
done
[[ $(engine image inspect -f '{{.Id}}' "$image") == "$id" &&
   $(engine image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$id") == "$rev" ]] ||
    die '候选镜像与测试通过的镜像或提交不符'
echo "原发布目录 $old，原镜像 $old_image ($old_id)"
echo "目标 $image ($id)，提交 $rev"

compose_at() {
    local dir=$1
    shift
    engine compose --project-directory "$project" -p scai-kb-test --profile ops \
        --env-file "$dir/deploy.env" -f "$dir/compose.pilot.yaml" "$@"
}
release=$(mktemp -d "$releases/release-${rev:0:7}-XXXXXX")
echo "本次目录 $release"
if [[ $current_manifest == "$manifest" ]]; then
    cp "$old_yaml" "$release/compose.pilot.yaml"
else
    echo '在新发布目录中显式指定 OSS 存储'
    sed '/^  environment: &runtime-environment$/a\    KB_STORAGE_BACKEND: oss' "$old_yaml" > "$release/compose.pilot.yaml"
fi
[[ $(sha256sum "$release/compose.pilot.yaml" | cut -d' ' -f1) == "$manifest" ]] ||
    die '候选 Compose 文件与标签校验值不一致'
# 固定目录保存公共参数，发布目录只记录本次使用的参数和镜像。旧版本仅用于核对和回退。
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?KB_IMAGE[[:space:]]*=' "$env_dir/deploy.env"; then
    die '请从固定 deploy.env 移除 KB_IMAGE，镜像由流水线指定'
fi
cp "$env_dir/deploy.env" "$release/deploy.env"
printf '\nKB_IMAGE=%s\n' "$image" >> "$release/deploy.env"
compose() { compose_at "$release" "$@"; }
# 先核对 Compose 实际解析的路径，防止误把旧发布目录的凭据带入新版本。
compose config --no-env-resolution --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
for service, name in (("api", "web"), ("file-worker", "files"), ("source-worker", "source"), ("ops", "ops")):
    entries = services[service].get("env_file", [])
    paths = [entry["path"] if isinstance(entry, dict) else entry for entry in entries]
    if paths != [f"{sys.argv[1]}/{name}.env"]:
        sys.exit(f"{service} 必须使用固定目录的 {name}.env")
' "$env_dir"

# 仅从内存里的 Compose 配置核对服务和数据库，不输出原文。
# 只有备份阶段才把连接参数通过匿名管道传给临时 pg_dump 容器。
db_config() {
    compose config --format json | python3 -c '
import json, sys
from urllib.parse import urlsplit, unquote
services = json.load(sys.stdin)["services"]
targets = set()
for name in ("api", "file-worker", *(["source-worker"] if sys.argv[3] == "true" else []), "ops"):
    service = services[name]
    env = service["environment"]
    if service["image"] != sys.argv[1] or env["KB_DATABASE_SCHEMA"] != "scai-market-kb":
        sys.exit("镜像或 Schema 不符合测试环境")
    url = urlsplit(env["DATABASE_URL"])
    if (url.scheme not in ("postgres", "postgresql") or not url.hostname or
        url.path != "/songcheng-new" or url.query or url.fragment):
        sys.exit("数据库目标或连接选项变化，需要人工核查")
    targets.add((url.hostname, url.port or 5432))
if len(targets) != 1 or services["api"]["environment"].get("KB_URL_PREFIX") != "/knowledge":
    sys.exit("服务的数据库地址不一致或入口变化")
if sys.argv[2] == "backup":
    # 循环最后一项为 ops，使用独立运维账号。
    values = [url.hostname, str(url.port or 5432), unquote(url.username or ""), unquote(url.password or "")]
    if any(not x or len(x.splitlines()) != 1 or x != x.strip() for x in values):
        sys.exit("无法安全传递数据库参数")
    print(*values, sep=chr(10))
' "$image" "$1" "$enable_source"
}
db_config check
compose run --rm -T --no-deps --pull never api python -m app.dingtalk.employee.preflight
if [[ $enable_source == true ]]; then
    compose run --rm -T --no-deps --pull never source-worker python -m app.dingtalk.employee.preflight
fi
migrate() {
    compose run --rm -T --no-deps --pull never ops python -m app.migrate \
        --expected-database songcheng-new --expected-schema scai-market-kb "$@"
}
check_schema() {
    migrate --check 2>&1 | tee "$release/$1.log"
    local summary
    summary=$(grep 'migration_checked database=songcheng-new schema=scai-market-kb ' "$release/$1.log")
    [[ $summary =~ applied=([0-9]+)[[:space:]]total=([0-9]+)$ ]] || die '无法确认迁移版本'
    applied=${BASH_REMATCH[1]} total=${BASH_REMATCH[2]}
}
health() {
    curl --noproxy '*' --cacert "$private/tls/server.crt" -fsS --max-time 15 \
        https://193.1.2.20/knowledge/healthz | python3 -c '
import json, sys
h = json.load(sys.stdin)
sys.exit(0 if (h.get("status"), h.get("database"), h.get("schemaVersion")) ==
              ("ok", "ready", int(sys.argv[1])) else 1)' "$1"
}
check_schema precheck
before=$applied
target=$total
health "$before" || die '旧服务健康检查失败，取消发布'
echo "数据库 $before → $target"
if [[ $mode == CHECK ]]; then
    echo '预检结束，未停服、未迁移、未切换镜像'
    exit 0
fi
if (( before != target )); then
    [[ $mode == MIGRATE_AND_DEPLOY ]] || die '有待应用的迁移，DEPLOY 已在停服前退出'
    engine image inspect postgres:18 >/dev/null
    [[ -d $private/backups && -w $private/backups ]] || die '备份目录不可写'
fi

backup() {
    local dump table
    dump=$(mktemp "$private/backups/scai-market-kb-$before-XXXXXXXX.dump")
    echo "备份 $dump"
    db_config backup | engine run --rm -i --pull never --entrypoint sh postgres:18 -ec '
        IFS= read -r PGHOST
        IFS= read -r PGPORT
        IFS= read -r PGUSER
        IFS= read -r PGPASSWORD
        export PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE=songcheng-new PGCONNECT_TIMEOUT=10
        exec pg_dump --no-password --format=custom --schema=scai-market-kb
    ' > "$dump"
    local restore=(run --rm -i --pull never --network none --entrypoint pg_restore postgres:18)
    engine "${restore[@]}" --list < "$dump" > "$dump.list"
    for table in schema_migrations kb_item kb_version kb_blob upload_session outbox_event; do
        grep -Fq "TABLE DATA scai-market-kb $table " "$dump.list" || die "备份缺表 $table"
    done
    engine "${restore[@]}" --file=/dev/null < "$dump"
    sha256sum "$dump" > "$dump.sha256"
    sha256sum -c "$dump.sha256"
}

may_restore=yes
on_exit() {
    local rc=$?
    trap - EXIT
    if (( rc != 0 )); then
        if [[ $may_restore == yes ]]; then
            echo '尚未执行迁移，尝试恢复原服务' >&2
            if [[ $enable_source == true ]]; then
                compose stop source-worker || echo '来源进程停止失败，请核对' >&2
            fi
            if compose_at "$old" up -d --no-deps --no-build --pull never --wait --wait-timeout 120 "${old_services[@]}" &&
               health "$before"; then
                echo '原服务已启动并通过健康检查' >&2
            else
                echo '原服务恢复未通过检查，请立即人工处理' >&2
            fi
        else
            echo "已进入迁移阶段，请核对实际数据库版本并人工恢复。发布目录 $release" >&2
        fi
    fi
    exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
compose_at "$old" stop "${old_services[@]}"
if (( before != target )); then
    backup
    may_restore=no
    migrate
    check_schema postcheck
    [[ $applied == "$target" && $total == "$target" ]] || die '迁移未达到目标版本'
fi
start_service() {
    compose up -d --no-deps --no-build --pull never --wait --wait-timeout 120 "$1"
    [[ $(engine inspect -f '{{.Image}}' "scai-kb-test-$1-1") == "$id" ]] || die '运行镜像不符'
}
start_service api
health "$target"
start_service file-worker
if [[ $enable_source == true ]]; then
    start_service source-worker
fi
for i in {1..30}; do
    if [[ $enable_source == true ]] && ! (engine logs --tail 100 "$source_worker" 2>&1 | grep -E 'outbox_worker_started.*DWS_EMPLOYEE_ARCHIVE' >/dev/null &&
        [[ $(engine inspect -f '{{.State.Running}}' "$source_worker") == true ]]); then
        sleep 1
        continue
    fi
    if engine logs --tail 100 "$worker" 2>&1 | grep -E 'outbox_worker_started.*CLASSIFY_UPLOAD.*CONSOLIDATE_UPLOAD' >/dev/null &&
       [[ $(engine inspect -f '{{.State.Running}}' "$worker") == true ]]; then
        # 只有所有服务均通过检查才原子切换 current。CHECK 和失败回退均保留原指向。
        ln -s "$release" "$release/.current"
        mv -Tf "$release/.current" "$private/current"
        trap - EXIT
        echo "发布成功 $image，数据库版本 $target"
        exit 0
    fi
    sleep 1
done
die '文件或来源进程启动未通过检查'
