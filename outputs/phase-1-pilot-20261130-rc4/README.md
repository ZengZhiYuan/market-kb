# 宋城企业知识库试点离线包

候选为 Linux amd64 的 `scai-market-kb:pilot-20261130-rc4`，数据库版本 `0018`。回滚镜像 `scai-market-kb:pilot-20261128-rc2` 对应 `0013`。宋城真实环境及私有 OSS 待联调。

本包包含 RC4 候选、RC3 同库回滚镜像、RC2 旧库回滚镜像、两版试点 Compose 和空间清单示例。目标主机、独立 PostgreSQL 16+、私有 OSS、环境文件、备份及授权样本由试点提供。

## 1. 导入与核验

在交付目录执行。后面的示例沿用同一终端。

```sh
set -eu
PILOT_PROJECT=scai-market-kb-pilot
DEPLOY_ENV=/secure/kb-0018-deploy.env
LEGACY_ENV=/secure/kb-0013-deploy.env
LEGACY_COMPOSE=./compose.0013.yaml
CANDIDATE=scai-market-kb:pilot-20261130-rc4
ROLLBACK=scai-market-kb:pilot-20261128-rc2

pilot() {
  docker compose --project-name "$PILOT_PROJECT" --env-file "$DEPLOY_ENV" \
    --file ./compose.pilot.yaml "$@"
}
legacy() {
  docker compose --project-name "$PILOT_PROJECT" --env-file "$LEGACY_ENV" \
    --file "$LEGACY_COMPOSE" "$@"
}

sha256sum --check --strict SHA256SUMS
test "$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')" = linux/amd64
docker image load --input scai-market-kb-pilot-20261130-rc4-linux-amd64.tar
test "$(docker image inspect --format '{{.Id}}' "$CANDIDATE")" = \
  sha256:fcaaec5a72482f24ad0e3e01c8c64e59fadbf61a37b60cd70c3f37fc20bc5047
test "$(docker image inspect --format '{{.Id}}' "$ROLLBACK")" = \
  sha256:2565513b22e96ef8fb673fb55e2d9c0c35a521a70dda8d4ddc62538779749403
```

`LEGACY_COMPOSE` 对应原 `0013` 离线包。已部署环境沿用原来的专用 Compose 项目名。候选 `DEPLOY_ENV` 填写 `KB_WEB_ENV_FILE`、`KB_FILES_ENV_FILE`、`KB_SOURCE_ENV_FILE`、`KB_OPS_ENV_FILE`、`KB_SOURCE_ASSETS_DIR`、`KB_DWS_STATE_DIR`、业务端口和审批后的镜像。密钥仅注入对应服务。

## 2. 迁移与部署

升级现有环境时，在批准窗口暂停入口写入、调度和物理清理。用旧版部署文件先停掉旧 API 和三个后台服务，保存同一恢复点的 PostgreSQL 备份和私有 OSS 对象版本清单。全新部署从候选迁移开始。

```sh
export KB_IMAGE="$ROLLBACK"
legacy stop api file-worker source-worker org-sync

# 使用批准的 PostgreSQL 连接环境，备份路径用受控目录。
pg_dump -Fc --no-owner --no-acl --file=/secure/kb-pre-0018.dump "$SOURCE_DATABASE_URL"
pg_restore --list /secure/kb-pre-0018.dump
```

```sh
export KB_IMAGE="$CANDIDATE"
pilot config --quiet
pilot --profile ops run --rm -T --interactive=false --no-deps --pull never ops
```

空库日志应为 `applied=18 total=18`，从 `0013` 升级为 `applied=5 total=18`，重跑为 `applied=0 total=18`。从 `pilot-spaces.example.json` 制作并审批实际清单 `/secure/kb-pilot-spaces.json`，执行预检、空间初始化和首位系统配置管理员开户。激活凭据交给指定接收人，避免捕获到公共部署日志。

```sh
pilot --profile ops run --rm -T --interactive=false --no-deps --pull never \
  -v /secure/kb-pilot-spaces.json:/run/pilot-spaces.json:ro ops \
  python -m app.pilot_bootstrap /run/pilot-spaces.json --local-spaces
pilot --profile ops run --rm -T --interactive=false --no-deps --pull never \
  -v /secure/kb-pilot-spaces.json:/run/pilot-spaces.json:ro ops \
  python -m app.pilot_bootstrap /run/pilot-spaces.json --local-spaces --apply
pilot --profile ops run --rm -T --interactive=false --no-deps --pull never \
  ops python -m app.local_accounts --login-name "$INITIAL_LOGIN" --display-name "$INITIAL_DISPLAY_NAME"

pilot up -d --wait --wait-timeout 90 --remove-orphans --pull never api file-worker source-worker
pilot ps api file-worker source-worker
test -z "$(docker ps -a --filter "label=com.docker.compose.project=$PILOT_PROJECT" \
  --filter label=com.docker.compose.service=org-sync --format '{{.ID}}')"
pilot exec -T api python -c '
import json
from urllib.request import urlopen
with urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    health = json.load(response)
if health != {"status": "ok", "database": "ready", "schemaVersion": 18}:
    raise SystemExit(health)
print(health)
'
pilot logs --tail 50 file-worker source-worker
```

在 `/kb/login` 完成首次激活，在 `/kb/admin/users` 按批准名册开通员工。核对 `/api/v1/me` 的景区和集团权限，验证只有配置权限的管理员无法读取资料。核对两组 worker、旧登录入口和源账号与资料授权的审批记录。宋城私有 OSS 的真实直传、Range、预览及告警按上线检查清单另行验收。

## 3. 回滚到 0013

停止写入、调度和候选服务，先备份当前 `0018` 数据库及其对应对象版本，供复盘或恢复候选环境。使用旧镜像对目标数据库只读核对迁移账本。对 `0018` 库校验会失败，继续保持服务停止。

```sh
export KB_IMAGE="$CANDIDATE"
pilot stop api file-worker source-worker
export KB_IMAGE="$ROLLBACK"
pilot --profile ops run --rm -T --interactive=false --no-deps --pull never ops python -c '
import psycopg
from app.config import require_database_url
from app.migrate import load_migrations, verify_schema
with psycopg.connect(require_database_url(), connect_timeout=5) as db:
    db.execute("SET TRANSACTION READ ONLY")
    verify_schema(db, load_migrations())
'
```

将迁移前备份恢复到隔离的空库，同时恢复同一恢复点的 OSS 对象版本。确认恢复目标对应的应用、文件和来源 worker 使用同一数据库与对象恢复点。回滚会撤掉恢复点之后的开户、改权和资料写入，保留这些变更的受控记录以供核对。按审批复核快照之后的停用、撤权和下架，失效数据库快照中恢复的会话与未消费请求，再放行。

```sh
pg_restore --single-transaction --exit-on-error --no-owner --no-acl \
  --dbname="$ROLLBACK_DATABASE_URL" /secure/kb-pre-0018.dump

# 完成恢复点校验及权限复核后，在隔离目标失效快照中的凭据。
psql --set ON_ERROR_STOP=1 "$ROLLBACK_DATABASE_URL" <<'SQL'
BEGIN;
UPDATE public.auth_session SET revoked_at=clock_timestamp() WHERE revoked_at IS NULL;
UPDATE public.auth_request SET consumed_at=clock_timestamp() WHERE consumed_at IS NULL;
COMMIT;
SQL
```

将经批准的 `LEGACY_ENV` 所引用的各个服务环境文件指向已核对的恢复目标。用回滚镜像对该库重跑上方只读校验，再启动旧版 API 和两组 worker。旧登录与组织同步仅在旧版试点重新获准后启用。

```sh
export KB_IMAGE="$ROLLBACK"
legacy --profile ops run --rm -T --interactive=false --no-deps --pull never ops python -c '
import psycopg
from app.config import require_database_url
from app.migrate import load_migrations, verify_schema
with psycopg.connect(require_database_url(), connect_timeout=5) as db:
    db.execute("SET TRANSACTION READ ONLY")
    verify_schema(db, load_migrations())
'
legacy up -d --wait --wait-timeout 90 --pull never api file-worker source-worker
legacy exec -T api python -c '
import json
from urllib.request import urlopen
with urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    health = json.load(response)
if health != {"status": "ok", "database": "ready", "schemaVersion": 13}:
    raise SystemExit(health)
print(health)
'
```

以重新认证的试点账号核对旧版权限、保留资料、历史版本和从同一恢复点恢复的对象。若重新恢复 `0018`，使用对应的同恢复点数据库和对象备份，再用候选镜像验证当前权限和待处理任务。

## 4. RC3 与 RC4 同版本切换

RC4 在本地复用通过校验的 RC3 运行层。构建前核对 RC3 镜像摘要、pyproject.toml 和 uv.lock，重新复制应用文件和迁移文件。RC4 与 RC3 均使用 0018。RC4 已通过本地容器启动、迁移重跑、自建登录、来源配置和回补入队。宋城目标机、真实租户与私有 OSS 仍需按试点范围验收。

已有 RC3 的环境按变更窗口暂停写入、采集调度和清理，保存同一恢复点的数据库与对象版本，停止 API 和两组 worker，再将 KB_IMAGE 切换到 RC4。通过候选镜像复核迁移账本及健康检查后，复跑采集工作台的权限与任务入队。若决定回滚到 RC3，先暂停写入和调度，确认 0018 库与对象引用完整，切回 RC3 后复核健康、账号权限和后台任务。若回滚到 RC2，则严格按第 3 节从同一恢复点恢复 0013。

RC3 镜像摘要为 sha256:87ebfacd9ecae859905df2a5617c978990791c3bed0b87b2422c0c4cd0902653。离线包校验值见 SHA256SUMS。RC4 的管理员入口为登录后的「采集工作台」。
