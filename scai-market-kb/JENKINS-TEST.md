# scai-market-kb 测试服务器 Jenkins 部署

**项目目录用 `/opt/scai-kb-test/repo-master/scai-market-kb`。** Jenkins 在独立工作区检出标签、构建和测试。发布时沿用测试机当前生效的环境文件，只替换其中的 `KB_IMAGE`，默认更新 `scai-kb-test` 项目的 `api` 和 `file-worker`。

新版发布脚本会在停服前用候选镜像检查 API 的 DWS 设备授权命令与凭据目录。先按下文流程更新服务器已安装的发布脚本。旧镜像不含预检模块，不能直接通过新版脚本的候选检查。默认可授权、查询，员工归档需要来源进程。

要启用归档，请确认来源环境文件的数据库、OSS、来源配置及挂载目录，确认允许消费现有采集任务。然后在当前生效的 `deploy.env` 单独一行设置 `KB_ENABLE_SOURCE_WORKER=true`。执行 CHECK 后再发布。脚本将预检并更新 `source-worker`，核对日志包含 `DWS_EMPLOYEE_ARCHIVE`。回退时按原先运行的服务恢复。若要关闭，先停掉来源进程，再移除开关，否则服务清单核对会中止发布。

| Jenkins 任务 | 从仓库根目录填写 Script Path | 用途 |
| --- | --- | --- |
| 已有 `scai-market-kb-image-build-and-push` | `scai-market-kb/Jenkinsfile` | 构建镜像并推送到阿里云 ACR，保留原任务 |
| 测试部署任务（示例名 `scai-market-kb-test-deploy`） | [`scai-market-kb/Jenkinsfile.test`](./Jenkinsfile.test) | 从全部远程标签中选择版本，本机构建、回归、预检，按所选模式部署。无需 ACR 或 SSH 密码 |

## 1. 测试机现场记录

2026-12-16 17:03 起（北京时间）通过 SSH 只读核对。以下是当时的状态，后续以容器记录为准。

| 位置 | 实际内容 | 用途 |
| --- | --- | --- |
| `/opt/scai-kb-test/repo` | `codex/kb-database-schema` 分支，提交 `85a6243`，旧布局的应用直接在根目录 | 旧副本，当前容器没有引用 |
| `/opt/scai-kb-test/repo-master` | `master` 分支，提交 `942227c`，包含子目录 `scai-market-kb` | 共享仓库，容器记录的 Compose 工作目录为其下的 `scai-market-kb/deploy` |
| `/opt/scai-kb-test/private/release-4d1aaa3-kA34jU/` | `compose.pilot.yaml`、`deploy.env` | 当时生效的发布配置，镜像为 `scai-market-kb:test-4d1aaa31eec9`，提交为 `4d1aaa31eec9` |

**不要直接套用 `private/deploy.env`。** 它仍指向 `test-ec45c488e9e8`。当前 `deploy.env` 还引用了 `private/release-942227c-HHyucl/web.env`。清理旧目录前须核对全部引用。共享副本中的 Compose 文件也与运行版本不同。

- 入口为 [测试站点](https://193.1.2.20/knowledge/)，独立的 `scai-kb-test-nginx` 转发到 `127.0.0.1:18071`，容器内为 `8000`。已用服务器证书验证 HTTPS 和本机 HTTP，两者均返回 `status=ok`、`database=ready`、`schemaVersion=37`。
- 数据库名为 `songcheng-new`，知识库的表集中在该库的 `scai-market-kb` Schema 下。当时只有 API 和文件处理进程运行。默认发布不会启用 `source-worker`，不会重建 Nginx、清除数据卷或修改其他项目。
- 本地开发提交 `455ca15` 包含 [0038](./db/migrations/0038_ingest_scope_check.sql) 和 [0039](./db/migrations/0039_agent_action_approval.sql)。若用这一版本从 37 升级，预检预期为 `applied=37 total=39`。其他标签以当次结果为准。

## 2. 一次性准备

1. 将流水线文件推送到 Gitee 的 `test` 分支。任务列出仓库中所有远程标签，不限制名称前缀或所属分支。请只选择审核过的提交，并限制标签创建、改写和 Jenkins 构建权限。旧标签也会列出，但所选版本须包含 `scai-market-kb/tests/run_kb_checks.py`、网页测试和完整构建文件才能通过构建。
2. 复用**测试机本机** Jenkins 节点已有的 `linux-docker` 标签。节点要使用本机 Docker，能访问 Gitee、Python 和系统软件源。现场已见 Jenkins 服务运行、`jenkins` 在 docker 组、Compose v5.3.1、Node.js v20.20.2、`postgres:18` 本地镜像，以及 Git、Git Parameter、Declarative Pipeline 插件。若以后有多个节点共用该标签，请为此任务指定测试机专用标签，避免任务被调度到其他机器。
3. 在该节点用 Jenkins 运行账号检查工具。Python 用例在候选镜像里跑，临时 PostgreSQL 仅与测试容器共享回环网络，不开放端口，无需给 Jenkins 配业务数据库密码。

   ```bash
   set -e
   for tool in git node openssl docker python3 curl flock sha256sum sudo; do command -v "$tool"; done
   docker info --format '{{.ServerVersion}}'
   docker compose version
   docker image inspect postgres:18 --format '{{.Id}}'
   ```

4. 由管理员从审阅过的提交取出 [jenkins-deploy.sh](./deploy/test-server/jenkins-deploy.sh)，在测试机的可信副本 `scai-market-kb/` 下执行以下安装命令。确认脚本使用 Linux 换行。后续修改脚本也要重新审核安装，更新 Jenkinsfile 不会自动替换它。

   ```bash
   bash -n deploy/test-server/jenkins-deploy.sh
   sudo install -o root -g root -m 0755 deploy/test-server/jenkins-deploy.sh /usr/local/sbin/scai-kb-test-deploy
   sudo visudo -f /etc/sudoers.d/scai-kb-test-deploy
   ```

   在编辑器中仅给实际运行账号添加以下规则，保存后用 `sudo visudo -c` 校验。现场 `private/` 为 root 私有，权限 700，环境文件为 600。保持这些权限，禁止让 sudo 直接执行工作区中的脚本。

   ```sudoers
   jenkins ALL=(root) NOPASSWD: /usr/local/sbin/scai-kb-test-deploy
   ```

5. 在 Jenkins 的 **Pipeline** 任务中选择 **Pipeline script from SCM**，SCM 选 Git。仓库填 `https://gitee.com/songchengyanyi/scai-ai-features.git`，使用已有 Gitee 只读凭据。Branch Specifier 填 `test`，Script Path 填 `scai-market-kb/Jenkinsfile.test`。不配自动触发。首次「立即构建」只刷新参数。已有任务更新流水线后，先勾选 `REFRESH_ONLY` 运行一次，再重新打开「参数化构建」，使新的标签列表设置生效。

## 3. 每次发布

打开或刷新「参数化构建」页面时，Git Parameter 插件从 Gitee 查询全部标签。页面打开后才推送的标签，重新加载页面即可看到。日常构建无需先勾选 `REFRESH_ONLY`。

选择 `TAG` 后，流水线在检出时同步全部远程标签，清理远程已删除的本地标签，并核对所选标签和实际检出的提交。若标签已删除，构建会停止。若标签被移动，按本次同步时的提交构建。任务只构建所选标签，不会逐个发布所有标签。

| 参数 | 实际行为 |
| --- | --- |
| 勾选 `REFRESH_ONLY` 或未选 `TAG` | 仅刷新参数，跳过业务检出、测试和发布 |
| `MODE=CHECK`（默认） | 检出并验证标签，构建本机镜像，跑 Node 和 Python 测试，读取当前发布配置，创建候选配置目录，检查数据库与旧入口。不会停服务或执行迁移 |
| `MODE=DEPLOY` | 重做上述检查。数据库版本一致才切换，有待执行的 SQL 时在停服前退出 |
| `MODE=MIGRATE_AND_DEPLOY` | 重做上述检查。有迁移时先停服务、备份并校验，再执行迁移和切换。没有迁移时直接按普通部署处理 |

1. **先用 CHECK。** 记录完整提交、镜像 ID、原发布目录和 `migration_checked` 行。`applied` 是已应用的 SQL 数量，`total` 是目标镜像包含的数量。预检成功仍可能有迁移。脚本会核对新发布目录中的 [Compose 清单](./deploy/compose.pilot.yaml) 与标签的 SHA-256。出现校验和不符或服务数量变化时先调查，不能绕过检查。
2. **确定维护窗口。** 通知测试人员暂停写入，确认没有进行中的上传、转换、外部定时任务或其他人工发布。核实备份空间和 OSS 原件的保留安排。两种部署模式都会短暂停服。迁移前逐份审核新增 SQL，并确认备份可在隔离库恢复。
3. **使用相同标签再构建。** 无待应用 SQL 选 `DEPLOY`，有待应用 SQL 且已批准变更时选 `MIGRATE_AND_DEPLOY`。每次生成独立镜像 `scai-market-kb:test-<提交前12位>-j<构建号>`。核对提交与预检一致。部署脚本沿用 `private/.knowledge-cutover.lock`，禁止同时切换。开始停服后避免中断构建。
4. **观察输出。** 涉及迁移时，用 `postgres:18` 在 `private/backups/` 创建指定 Schema 的自定义格式备份，检查关键表、可读性和 SHA-256，再执行 `app.migrate` 并复查版本。先启动 API 并验证 HTTPS 健康响应，再启动文件进程，检查启动日志。备份可读性检查不能替代隔离恢复演练，数据库备份也不包含 OSS 文件。

### 遇到「标签与当前 Compose 文件不同」

脚本从运行中 API 容器的 `config_files` 标签定位当前清单。清单相同时直接复制。目前仅允许一项单向变更，从 `4dd898e` 的清单（`50f5483f…`）升级到 `6773b5f` 的清单（`22b871e5…`）。脚本在新目录中增加 `KB_STORAGE_BACKEND: oss`，保留原目录不变。两个完整校验值都必须匹配。切换成功后，相同清单的后续发布会走直接复制流程。

排查时，在仓库根目录用以下命令核实这次变更。对其他版本，把提交号换成运行版本和候选版本，并核对输出与预检日志是否一致。使用 Git 原始内容可以避免本机换行符影响校验值。

```bash
git diff 4dd898e 6773b5f -- scai-market-kb/deploy/compose.pilot.yaml
git show 4dd898e:scai-market-kb/deploy/compose.pilot.yaml | sha256sum
git show 6773b5f:scai-market-kb/deploy/compose.pilot.yaml | sha256sum
```

其他差异（包括反向切换）仍会被拦截。先审阅实际变更，再按第 2 节更新测试机固定脚本并重跑 `CHECK`。不要覆盖运行清单，也不要让管理员脚本直接加载 Jenkins 工作区的 YAML。

## 4. 验收与故障恢复

以下只读命令由测试机管理员执行。通过容器标签找当前配置，避免按目录时间猜测。不要在 Jenkins 日志里打印完整的 `docker inspect`、`docker compose config` 或环境文件。

```bash
cd /opt/scai-kb-test
for c in scai-kb-test-api-1 scai-kb-test-file-worker-1; do
  docker inspect -f '{{.Name}} {{.State.Status}} {{.Config.Image}} {{.Image}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$c"
  docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}} {{index .Config.Labels "com.docker.compose.project.environment_file"}}' "$c"
done
curl -fsS --max-time 15 http://127.0.0.1:18071/knowledge/healthz
curl --noproxy '*' --cacert private/tls/server.crt -fsS --max-time 15 https://193.1.2.20/knowledge/healthz
```

两容器应为 `running`，镜像 ID 和提交与本次构建一致。两个入口均应返回 `ok`、`ready` 及目标版本。再用测试账号登录，上传一份无敏感信息的文件，确认处理、预览和检索正常。文件进程启动成功只证明处理器已加载。记录构建号、标签、提交、镜像 ID、前后版本、发布目录、备份位置和实测结果。

| 故障发生时点 | 处理方式 |
| --- | --- |
| 参数列表空、无法调度或预检失败 | 核对远程是否有标签、Gitee 只读凭据、目标提交是否含测试、节点标签、Docker 权限和固定脚本安装。未停服，保留现有服务 |
| 已停服、尚未调用迁移 | 脚本遇错会尝试以原目录和原镜像恢复两项服务。核对健康响应和文件处理。主机宕机或强制终止可能无法执行恢复逻辑 |
| 已开始迁移或迁移后启动失败 | 可能部分 SQL 已提交。保留备份和发布目录，暂停写入，核对实际版本并优先修复目标版本。脚本不自动降级或恢复共享数据库 |

如需人工检查，在管理员 Bash 中把 `release` 换成日志里的完整目录。检查迁移用**目标**目录。仅在明确没有执行迁移、旧配置和旧镜像仍有效时，才用**原**目录恢复。

```bash
release=/opt/scai-kb-test/private/release-替换为实际目录
kb() {
  env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root docker compose \
    --project-directory /opt/scai-kb-test/repo-master/scai-market-kb/deploy \
    -p scai-kb-test --profile ops --env-file "$release/deploy.env" -f "$release/compose.pilot.yaml" "$@"
}
kb run --rm -T --no-deps --pull never ops python -m app.migrate \
  --expected-database songcheng-new --expected-schema scai-market-kb --check
# 仅限未迁移且已将 release 指向原目录，确认后单独执行
# kb up -d --no-deps --no-build --pull never --wait --wait-timeout 120 api file-worker
```

如要恢复数据，先在隔离环境试恢复并核对新增写入、版本和对象引用。禁止在共享库直接覆盖恢复、删除迁移记录，或执行 `docker compose down -v`。
