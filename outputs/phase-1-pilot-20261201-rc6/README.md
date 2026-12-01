# 宋城企业知识库 `0021` 试点离线包

候选镜像为 `scai-market-kb:pilot-20261201-rc6`，数据库迁移到 `0021`。回滚镜像为 `scai-market-kb:pilot-20261130-rc5`，搭配同一恢复点的 `0019` 数据库和 OSS 对象。两版均为 Linux amd64。宋城真实环境、六路真实租户和私有 OSS 待联调。

本包提供两个应用镜像、Compose 文件、示例清单和本机演练证据。目标端需准备 PostgreSQL 16+、私有 OSS、Web 与后台服务的受控环境文件、编号一致的数据库和对象备份，以及获批员工和授权样本。

## 1. 校验和导入

在本目录运行。以下示例沿用已审批的部署项目名和环境文件路径。

```sh
set -eu
PILOT_PROJECT=scai-market-kb-pilot
DEPLOY_ENV=/secure/kb-pilot-deploy.env
CANDIDATE=scai-market-kb:pilot-20261201-rc6
ROLLBACK=scai-market-kb:pilot-20261130-rc5

pilot() {
  docker compose --project-name "$PILOT_PROJECT" --env-file "$DEPLOY_ENV" \
    --file ./compose.pilot.yaml "$@"
}

sha256sum --check --strict SHA256SUMS
test "$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')" = linux/amd64
docker image load --input scai-market-kb-pilot-20261201-rc6-linux-amd64.tar
test "$(docker image inspect --format '{{.Id}}' "$CANDIDATE")" = \
  sha256:0db510419d2c0f8ae869f6593b6bfdda8d7b9ef66a08b3eea8d511b028e7b1a1
test "$(docker image inspect --format '{{.Id}}' "$ROLLBACK")" = \
  sha256:3c3cd3b6061d0b40ae480f59fad7577032bf9db1a152428a920a1b055943c27b
```

部署环境应填写 `KB_WEB_ENV_FILE`、`KB_FILES_ENV_FILE`、`KB_SOURCE_ENV_FILE`、`KB_OPS_ENV_FILE`、`KB_SOURCE_ASSETS_DIR` 和 `KB_DWS_STATE_DIR`。涉及数据库、HTTPS 源、OAuth、私有 OSS 和六路来源的配置按服务分开注入。用 `pilot config --quiet` 检查结构，避免将展开的配置写到部署日志。

## 2. 迁移、启动和验收

从 RC5 升级时，暂停入口写入、增量调度和清理，停止在用的 API 和后台服务。保留 `0019` 数据库备份及同一恢复点的私有 OSS 对象版本与指纹清单。

```sh
export KB_IMAGE="$ROLLBACK"
# 已启用来源定时运维时，先停用该服务。
# pilot --file ./compose.source-ops.yaml stop source-ops
pilot stop api file-worker source-worker
pg_dump -Fc --no-owner --no-acl --file=/secure/kb-pre-0021.dump "$SOURCE_DATABASE_URL"
pg_restore --list /secure/kb-pre-0021.dump

export KB_IMAGE="$CANDIDATE"
pilot config --quiet
pilot --profile ops run --rm -T --interactive=false --no-deps --pull never ops
pilot up -d --wait --wait-timeout 90 --pull never api file-worker source-worker
pilot ps api file-worker source-worker
pilot logs --tail 30 file-worker source-worker
pilot exec -T api python -c '
import json
from urllib.request import urlopen
with urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    result = json.load(response)
assert result == {"status": "ok", "database": "ready", "schemaVersion": 21}, result
print(result)
'
```

从 `0019` 升级时应记录 `applied=2 total=21`，空库为 `applied=21 total=21`，重跑为 `applied=0 total=21`。新环境用审批后的空间清单运行 `app.pilot_bootstrap --local-spaces`，用 `app.local_accounts` 开通首位系统管理员。命令参数和凭据交付按试点部署手册执行。

管理员打开 `/kb/admin/users`，选择员工进入「配置模块权限」。核对 19 个模块以及资料查阅、内容编辑、空间运营、账号配置四个预设。先套用预设，再创建并应用自定义模板。更新模板后用同一账号核查员工配置快照。用旧会话验证预览与下载可以分别撤权，旧 Range 按当前模块返回 `403 MODULE_FORBIDDEN`。同时确认配置管理员与其他景区员工各自的资料可见范围。

启用定时运维时，使用审批后的来源清单和 `compose.source-ops.yaml`。宋城真实对象读取、上载、预览、告警和六路对账按试点验收范围复验。

## 3. 回滚到 RC5

停用候选服务、来源定时运维与外部写入。保留当前 `0021` 数据库和对应 OSS 恢复点，供核对或重新切回。RC5 只接受截至 `0019` 的迁移账本，直接指向 `0021` 会在健康检查返回 `503 DATABASE_SCHEMA_NOT_READY`。

```sh
export KB_IMAGE="$CANDIDATE"
# 已启用来源定时运维时，先停用该服务。
# pilot --file ./compose.source-ops.yaml stop source-ops
pilot stop api file-worker source-worker
pg_dump -Fc --no-owner --no-acl --file=/secure/kb-post-0021.dump "$CANDIDATE_DATABASE_URL"

# ROLLBACK_DATABASE_URL 指向独立空库。恢复同一恢复点的 OSS 对象后再开放应用。
pg_restore --single-transaction --exit-on-error --no-owner --no-acl \
  --dbname="$ROLLBACK_DATABASE_URL" /secure/kb-pre-0021.dump

# 复核恢复点之后的停用、撤权和下架，失效快照中的旧凭据。
psql --set ON_ERROR_STOP=1 "$ROLLBACK_DATABASE_URL" <<'SQL'
BEGIN;
UPDATE public.auth_session SET revoked_at=clock_timestamp() WHERE revoked_at IS NULL;
UPDATE public.auth_request SET consumed_at=clock_timestamp() WHERE consumed_at IS NULL;
COMMIT;
SQL
```

让所有服务环境文件指向同一经核验的 `0019` 与 OSS 恢复点。确认切换前后的变更可追溯，包括个人资料与模块权限中恢复点之后的变更。随后运行以下命令核对并启动 RC5。

```sh
export KB_IMAGE="$ROLLBACK"
pilot --profile ops run --rm -T --interactive=false --no-deps --pull never ops python -c '
import psycopg
from app.config import require_database_url
from app.migrate import load_migrations, verify_schema
with psycopg.connect(require_database_url(), connect_timeout=5) as db:
    db.execute("SET TRANSACTION READ ONLY")
    verify_schema(db, load_migrations())
'
pilot up -d --wait --wait-timeout 90 --pull never api file-worker source-worker
pilot exec -T api python -c '
import json
from urllib.request import urlopen
with urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    result = json.load(response)
assert result == {"status": "ok", "database": "ready", "schemaVersion": 19}, result
print(result)
'
```

用重新登录的试点账号检查原空间角色、文件版本、下载指纹和后台服务。若恢复 `0021`，在新的隔离空库恢复 `kb-post-0021.dump` 和对应 OSS 对象，再用 RC6 核对账本、模板快照、撤权和审计。

## 本机证据

候选镜像使用已核验的 RC5 依赖运行层重新打入当前应用和迁移。原始 Dockerfile 的离线构建缺少 Debian 包缓存；RC5 内的 `pyproject.toml` 和 `uv.lock` 已与工作区逐字节比较。演练中候选镜像的运行文件已逐一核对 SHA-256，包括 `0020`、`0021` 和管理员页面。

`smoke-evidence.json` 记录隔离项目、源码清单指纹、构建基线和权限验证追踪号。备份指纹对应隔离演练数据。真实回滚使用宋城批准的数据库及对象备份。
