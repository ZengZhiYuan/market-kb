# 宋城企业知识库

试点部署、增量计划、备份和恢复见 [一期试点部署与值班手册](docs/phase-1-pilot-runbook.md)。真实联调状态见 [一期验收记录](docs/phase-1-pilot-acceptance.md)。

默认应用入口使用自建账号。已接通开户、激活、登录、重置、停用、Web 会话和空间配置。目录、版本、搜索、下载和预览按当前空间角色及来源授权读取。空间管理员可通过资料策略和来源 ACL 接口配置逐版本授权。WorkBuddy 使用同一账号授权并查用获准资料。钉钉 OAuth、组织同步和部门绑定的说明对应 `0013` 候选基线。

一期后端包含 FastAPI 健康检查、钉钉 OAuth 和 Web 会话、组织同步、空间角色、资料判权、目录与版本接口、PostgreSQL 迁移及后台任务。业务范围、实施进度与真实租户阻塞见 [一期技术方案](docs/phase-1-technical-design.md) 和 [一期任务清单](docs/phase-1-task-list.md)。

## 本地启动

准备 Python 3.12+、`uv` 和 Docker Compose。以下命令从项目根目录执行，示例使用 PowerShell。

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
uv sync --locked
docker compose -p scai-market-kb-local --env-file .env up -d --wait postgres
uv run --locked --env-file .env python -m app.migrate
uv run --locked --env-file .env uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

PostgreSQL 默认仅绑定 `127.0.0.1:55432`，Compose 数据卷用于保留此次本地开发数据。`.env.example` 内的连接参数用于本机开发，真实环境通过授权的配置渠道提供连接信息。

首次在本地库开通配置管理员，从项目根目录运行以下命令，并在 `/kb/login` 的「激活或重置密码」表单输入命令返回的一次性凭据。设置密码并登录后，从 `/kb/admin/users` 开通员工。用 `--existing-user-id` 可按核验后的原 UUID 开通迁移保留的员工。

```powershell
uv run --locked --env-file .env python -m app.local_accounts --login-name operator --display-name '配置管理员'
```

非回环 Web 入口在服务配置中设置 `KB_PUBLIC_ORIGIN` 为浏览器访问的 HTTPS 源，例如 `https://kb.example.com`。本地回环 HTTP 用于验证。一次性凭据经获准渠道交付，有效期为 30 分钟。

另开终端验证 HTTP 入口。

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/healthz'
```

健康时返回 `status=ok`、`database=ready` 和当前 `schemaVersion`。迁移未完成或数据库不可用返回 `503`，响应中的 `traceId` 可在服务日志定位。

## 数据库迁移与验证

`db/migrations` 按连续的四位版本号执行。迁移命令先获取数据库级排他锁，逐文件在同一事务中执行 DDL 并写入 `schema_migrations`。重复运行验证已应用文件名和 SHA-256 后继续。失败事务回滚，命令以非零状态退出。基础迁移采用向前演进，后续结构变更新增迁移文件。

| 版本 | 范围 |
|---|---|
| 0001 | 钉钉组织、人员、空间角色、授权请求和会话 |
| 0002 | 资料目录、版本、文件对象、预览、搜索和上传 |
| 0003 | 来源、聊天与会议、归档任务及跨表约束 |
| 0004 | 后台事件和审计 |
| 0005 | Outbox 持久化追踪号与过期租约索引 |
| 0006 | 钉钉企业应用授权码摘要唯一约束 |
| 0007 | 钉钉角色成员的管理部门范围 |

在已迁移的独立本地数据库上执行验证。测试连接由 `TEST_DATABASE_URL` 显式提供。

```powershell
uv run --locked --env-file .env python -m app.migrate
uv run --locked --env-file .env python -m unittest discover -s tests -v
```

测试验证 29 张业务表、重复迁移、历史校验和漂移、同租户和同景区引用、版本去重、事务回滚及后台任务并发。

## 钉钉 OAuth 与 Web 会话

验证仓库自带的钉钉网页授权时，使用获准的企业内部应用。按 `.env.example` 配置 `DINGTALK_CORP_ID`、`DINGTALK_CLIENT_ID`、`DINGTALK_CLIENT_SECRET` 和已注册的 `DINGTALK_REDIRECT_URI`，核对将钉钉 UnionId 解析为企业员工 UserId 的权限。该验证使用 15 分钟内有效的组织快照。 [钉钉网页授权](https://open-dingtalk.github.io/developerpedia/docs/develop/permission/token/browser/get_user_app_token_browser/) · [企业员工身份解析](https://developer.alibaba.com/docs/api.htm?apiId=52234)

| 入口 | 有效响应 |
|---|---|
| `GET /auth/dingtalk/login` | `302` 跳转钉钉，在浏览器绑定有效期 5 分钟的授权状态。可选 `returnTo` 当前允许 `/api/v1/session`。 |
| `GET /auth/dingtalk/callback` | 消费一次 `state` 和 `authCode`，按企业与员工 ID 检查有效身份。签发 `HttpOnly`、`SameSite=Lax` 的会话 Cookie，再以 `303` 跳转至会话入口。HTTPS 配置启用 `Secure`。 |
| `GET /api/v1/session` | `200` 返回员工、当前直接部门 `departmentIds`、角色 `roleAssignments`、会话到期时间、CSRF 令牌及追踪号。 |
| `POST /api/v1/session/logout` | 请求包含会话 Cookie 和 `X-CSRF-Token`。撤销服务端会话并清除 Cookie，返回 `204`。 |

会话默认有效 8 小时。重新登录会轮换当前浏览器的会话凭据。失败响应含 `traceId`，对应日志带拒绝原因、上游阶段或数据库 SQLSTATE。Uvicorn 对钉钉授权路径只记录路径，成功登录与退出追加审计。接入网关时，授权路径访问日志也按路径记录。

本地验证使用真实 PostgreSQL 与显式注入的钉钉响应夹具。基础进程可在空钉钉配置下提供健康检查，认证入口返回带追踪号的 `503`。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_web_auth.py -v
```

## 钉钉组织同步

现有钉钉组织同步进程使用已迁移的 PostgreSQL。直接调用钉钉时应用需读取根部门及其后代、员工和角色。宋城试点身份不依赖配置本进程，待项见[一期任务清单](docs/phase-1-task-list.md#宋城后端接口和租户授权阻塞)。 [通讯录授权范围](https://developer.alibaba.com/docs/api.htm?apiId=37176) · [部门员工详情](https://dingtalk.apifox.cn/api-9093153) · [角色成员](https://jaq-doc.alibaba.com/docs/api.htm?apiId=36982)

授权环境下可启动连续轮询，执行一次到期同步，或立即执行一次全量对账。

```powershell
uv run --locked --env-file .env python -m app.org_sync
uv run --locked --env-file .env python -m app.org_sync --once
uv run --locked --env-file .env python -m app.org_sync --full
```

默认每 5 分钟读取一次完整授权目录，按变化增量写入。首次和上次全量满 24 小时后会逐项核对数据库，修复本地数据差异。每个企业同一时间只运行一次同步。部门、员工、角色关系、离职会话撤销和成功审计在同一个事务提交。Web 会话的下一次请求读取最新部门与角色。`roleAssignments` 中的 `managementDepartmentIds` 是钉钉返回的角色管理范围。知识库空间角色由 `KB-02-D03` 的绑定决定。

异常、授权缩小、跨页成员关系不一致或读取超过时效时，保留上次成功快照并记录失败。快照从开始读取钉钉时起满 15 分钟，登录与有效会话查询会返回 `503 AUTHORIZATION_UNAVAILABLE`。日志使用 `org_sync_failed` 和 `org_snapshot_stale`，包含追踪号、阶段及错误码。使用 `audit_event.trace_id` 对照 `ORG_SYNC` 审计。单次命令失败返回非零状态，连续模式在下一轮重试。

本地使用钉钉 API 夹具和真实 PostgreSQL，覆盖分页、兼岗、角色范围、增量、全量对账、并发、授权中途缩小及写入回滚。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_org_sync.py -v
```

## 景区空间与角色绑定

`GET /api/v1/me` 使用当前 Web 会话，返回员工、会话作用域 `scopes`、系统配置权标记 `systemAdmin` 和可进入的 `spaces`。空间包含 `id`、`code`、`name`、`kind` 和生效角色，多个绑定命中时取 `SPACE_ADMIN`、`EDITOR`、`VIEWER` 中权限最高的一个。兼岗员工可按绑定进入多个空间。集团空间也通过明确的绑定开放。

| 配置入口 | 请求和响应 |
|---|---|
| `PUT /api/v1/admin/spaces/{spaceId}/roles` | 用 `subjectType`、`subjectId`、`includeDescendants`、`role` 创建或更新一条绑定。返回绑定 `id` 和保存的配置。同一空间、主体和角色复用同一绑定。 |
| `DELETE /api/v1/admin/spaces/{spaceId}/roles/{bindingId}` | 撤销指定绑定，返回 `id` 和 `deleted: true`。原会话的下一次 `/api/v1/me` 查询重新计算可见空间和角色。 |

`spaceId`、`bindingId` 和 `subjectId` 使用知识库本地 UUID。主体类型为 `USER`、`DEPARTMENT` 或 `ROLE`，分别对应同步后的员工、钉钉部门或角色。`includeDescendants` 默认 `false`，部门绑定设为 `true` 时覆盖其有效下级。带管理部门范围的钉钉角色仅在其范围覆盖该空间绑定的全部部门时生效，空间至少要有一个部门绑定。钉钉角色没有配置管理部门范围时，按显式角色绑定生效。

配置请求需要 `SYSTEM_ADMIN` 和当前 Web 会话的 `X-CSRF-Token`，同时携带 `Idempotency-Key`。同一员工、操作和键在 24 小时内重试时，当前授权通过后返回原结果和追踪号。同键异参返回 `409 IDEMPOTENCY_CONFLICT`。仅有系统配置权的管理员需另获明确的空间绑定，空间才会出现在自己的 `/api/v1/me` 中。首个系统管理员按试点发布配置登记到 `kb_system_admin`。

绑定写入与 `SPACE_ROLE_SET` 或 `SPACE_ROLE_REVOKE` 审计同事务提交。按 `audit_event.trace_id` 查操作者、空间、绑定和变更前后的配置。失败响应的 `traceId` 可定位拒绝原因、状态码或数据库 SQLSTATE。资料和版本访问还需通过 `KB-02-D04` 的资料判权。

本地复验使用两个景区、集团共享空间和钉钉员工夹具。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_space_access.py -v
```

## 资料策略、版本与来源身份

`app/item_access.py` 的 `ItemAccess` 接收服务端认证的员工和当前请求的数据库事务。`read` 先检查有效空间角色、目录路径和版本授权，再返回已授权的资料与版本 ID。`visible_versions` 按版本号返回已发布且可见的版本，第一项是默认版本。`require_manual_write` 还要求编辑或空间管理员角色、可写路径和手工资料。`management_metadata` 提供空间管理员按 ID 处置所需的类型、状态、时间及修订号。

- `INHERIT` 继承空间和祖先目录。`SOURCE` 使用归档时捕获的来源权限快照与同一来源连接的已核验员工映射。`PUBLISHED` 使用发布依据及明确的本地员工、部门或角色授权。派生发布件继续核对原版、原空间、来源范围和原消息状态。源授权过期时，已匹配资料权限的请求返回 `503 AUTHORIZATION_UNAVAILABLE`。
- 预览与下载分别要求 `VIEW` 加对应动作。Agent 还要求 `PREVIEW`、`AGENT_READ` 以及资料和相关发布链路的 Agent 许可。最新版未发布或对员工不可见时，默认版本按其现有权限选取。

| 配置入口 | 请求和授权 |
|---|---|
| `PUT /api/v1/items/{itemId}/policy` | 目标空间管理员提交 `mode`、`authorizationRef`、`agentAllowed` 和 `grants`，并用 `If-Match` 提供当前数字修订号。授权行使用 `subjectType`、`subjectId`、`action`、可选的 `versionId` 和 `includeDescendants`。发布或开启 Agent 使用时登记依据。管理者须有涉及版本的预览权限，授予下载还须有对应版本的下载权限。来源 ACL 由受授权的采集流程维护。 |
| `PUT /api/v1/admin/sources/{connectionId}/user-links` | 系统管理员提交 `externalUserKey` 和 `state`。`VERIFIED` 需有效的同企业 `userId` 与 `verificationRef`，`REVOKED` 撤销已有映射。改绑先撤销原映射，再核验新映射。重新核验后，来源采集重新授予其当前合法 ACL。 |

两个配置入口都复用 Web 会话的 `X-CSRF-Token` 和 `Idempotency-Key`。授权变更与操作审计、幂等结果及 `ITEM_POLICY_CHANGED` 或 `SOURCE_USER_LINK_CHANGED` 通知同事务提交。读请求在授权变更提交后按数据库当前状态生效。索引重建与清理由后续索引任务消费通知。失败日志含 `traceId`、原因码和适用的 SQLSTATE。

本地使用 PostgreSQL、双景区和集团夹具，覆盖策略、版本、附件、跨景区读权限和两种配置接口。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_item_access.py -v
```

## 目录与版本浏览

| 接口 | 请求与结果 |
|---|---|
| `GET /api/v1/spaces` | 返回当前会话已授权的活动空间及角色。 |
| `GET /api/v1/spaces/{spaceId}/items` | `parentId` 省略或为空时列根目录。可重复传 `kinds`，例如 `kinds=MEETING_MINUTES&kinds=MEETING_RECORDING`。按类型和当前权限筛选后，以 `limit` 和 `cursor` 分页。切换类型时从第一页查询。 |
| `POST /api/v1/spaces/{spaceId}/folders` | 传 `title` 和可选的 `parentId`。根目录用 `null` 或省略。返回 `201`、目录 `id` 和 `revision`。 |
| `PATCH /api/v1/items/{itemId}` | 传 `title` 重命名、传 `parentId` 移动，或同请求提交两项。移动到根目录时传 `parentId: null`。需 `If-Match`、`X-CSRF-Token` 和 `Idempotency-Key`。 |
| `POST /api/v1/spaces/{spaceId}/items/batch-move` | 传目标 `parentId` 与同一原目录的 `items`（每项 `itemId` 和 `revision`），单批最多 50 项。需 `X-CSRF-Token` 和 `Idempotency-Key`。所有选中项同事务移动，冲突会整批回滚。 |
| `GET /api/v1/items/{itemId}` | 返回资料标题、类型、修订号、可用动作和 `defaultVersionId`。 |
| `GET /api/v1/items/{itemId}/versions` | 返回获准的已发布版本，按版本号降序。 |
| `GET /api/v1/items/{itemId}/versions/{versionId}` | 返回单个获准版本的编号、`contentType`、`sizeBytes`、时间及可用动作。 |

目录页按名称键和 ID 排序，默认 50 条，`limit` 取 1 到 100。列表返回 `items` 和 `nextCursor`，末页的游标为 `null`。签名游标绑定员工、空间和父目录。每页按当前权限重新过滤，限制条数只计算可见项。来源权限快照过期时，受影响的列表请求返回 `503` 和可追踪的原因。对资料没有 `VIEW` 权限或版本未发布时，直接请求返回 `404`。

创建文件夹需要 `EDITOR` 或 `SPACE_ADMIN`、`X-CSRF-Token` 和 `Idempotency-Key`。位于父目录下时还需该路径可见且允许手工写入。显示名去首尾空白并执行 Unicode NFC，同级去重键还做大小写折叠。重名返回 `409 FOLDER_NAME_CONFLICT`。同一请求重放会重新校验授权，并返回已记录的 `201` 和原追踪号。创建、`FOLDER_CREATE` 审计与幂等结果同事务提交。

默认版本取员工可见的最新发布版。文件类型和字节数来自已归档元数据，文本和 JSON 按 UTF-8 表示计算。目录和版本接口只返回授权元数据，实际预览和下载入口在文件网关任务联调。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_catalog.py -v
```

## 文件直传与版本追加

调用 `POST /api/v1/uploads` 创建上传会话，8 MiB 以内使用单次直传，更大文件按 8 MiB 分片。默认单文件最大 1 GiB，JSON 最大 16 MiB。分片客户端从 `/parts` 取得各片签名，按编号上传并保留 OSS 响应的 `ETag`。上传到暂存后提交 `/complete`，再查询 `GET /api/v1/uploads/{uploadId}`。在 Web 上接入时，OSS CORS 需要允许业务源的 `PUT` 并公开 `ETag` 响应头。

同一员工在原标签页刷新或断线后，回到相同目标重新选择同一文件，可在一小时上传会话有效期内继续。浏览器只保存匹配文件和目标所需的信息、上传会话与成功回执。分片 PUT 遇到网络错误或 HTTP 408、429、5xx 时，最多为同一分片重新取签并重试两次。无成功回执的分片再次 PUT。计算文件指纹时，同源 Web Worker 每次读取最多 4 MiB，持续更新同一个 SHA-256 状态，页面显示计算进度。

浏览器使用随项目部署的 `js-sha256` 1.0.0，`app/web/vendor/js-sha256-1.0.0/` 保存发行包内的 ESM 源码与 MIT 许可证。 [上游发行版](https://github.com/emn178/js-sha256/releases/tag/v1.0.0)

生产通过 `OSS_REGION`、`OSS_BUCKET` 和阿里云 SDK 凭据配置私有 OSS，可选 `OSS_ENDPOINT`。签名有短时效，仅针对指定暂存键、操作和分片。SDK 签名校验与后台对象长度、格式和 SHA-256 核验各自执行。暂存目录与最终目录分别为 `staging/uploads/`、`final/uploads/`，业务员仅取得暂存写入签名。配置暂存对象过期和未完成分片清理规则。

```powershell
uv run --locked --env-file .env python -m app.worker --handler UPLOAD_VERIFY=app.upload_worker:handle_upload --lease-seconds 1200
uv run --locked --env-file .env python -m unittest discover -s tests -p test_uploads.py -v
```

设置 `KB_BROWSER_BINARY` 为本机 Chromium 或 Chrome 可执行文件路径后，上传测试会用浏览器、PostgreSQL 和本地 PUT 夹具验证分片重试、刷新续传及最终对象。真实 OSS 的验收条件维护在[一期任务清单](docs/phase-1-task-list.md)。

Windows 或 Linux 上另设 `KB_HASH_BENCHMARK=1`，重跑上传测试可开启 1 GiB 指纹基准测试。测试用实际磁盘文件、Chrome 文件输入和 Python `hashlib` 对照，从提交文件到生成上传申请测量耗时，并采样独立 Chrome 实例的渲染进程工作集。测试在上传申请处截获结果，覆盖浏览器读取与指纹计算。

完成请求创建 `UPLOAD_VERIFY`。任务在提交前复核路径写权限、导入范围和当前版本。验证成功后同事务写入最终对象引用、版本、状态、审计和 `ITEM_VERSION_STORED`。`INHERIT` 的手工件提交新版后更新当前版本。当前策略为 `PUBLISHED` 时，新版留在待发布状态。授权导入关联 `importItemId` 并保留 `SOURCE` 待认证状态，来源授权建立后才能按源权限开放。

定时执行 `python -m app.upload_cleanup` 扫描到期 10 分钟后的上传。开放会话同时标记过期，正在校验且仍可重试的会话保留。Compose 的文件 worker 消费 `UPLOAD_STAGING_CLEANUP`，先终止残留分片，再清理该上传的暂存键，并记录原追踪号。真实 OSS 需配置暂存前缀的删除与终止分片权限。签名创建早于入库而遗留的对象通过 OSS 暂存生命周期规则管理。

运行 `python -m app.object_inventory` 对 `final/` 做只读对账。默认报告满 24 小时且在 `kb_blob` 中未登记的对象，以退出码 `2` 表示有待核对记录。通过上传、采集及清理任务核实这些记录，核对命令使用只读数据库访问和 OSS 列举权限。

## 预览与文件流

`GET .../versions/{versionId}/preview` 返回 `READY`、`PENDING`、`FAILED` 或 `UNSUPPORTED`，`PENDING` 返回 HTTP `202`。PDF、普通图片及受支持的浏览器媒体可经网关直接读取。Office 和需要转码的媒体由 `PREVIEW_CONVERT` 生成私有预览对象。资料版本、预览对象和当前用户在每次 `GET`、`HEAD` 或 Range 请求时重新核对。原件 `/download` 单独按下载权限判定，数据库正文可按 UTF-8 或 JSON 导出。

预览进程部署需要配置 `PREVIEW_OFFICE_COMMAND` 和 `PREVIEW_FFMPEG_COMMAND`。转换命令在隔离的临时目录执行，部署时为处理外来文件的转换器配置低权限、文件隔离和出站限制。生产验收应实际确认 LibreOffice 的 PDF 输出与 FFmpeg 的 H.264/AAC 和 MP3 编码。 [LibreOffice 启动选项](https://help.libreoffice.org/latest/en-GB/text/shared/guide/start_parameters.html) · [FFmpeg 协议配置](https://ffmpeg.org/ffmpeg-protocols.html)

```powershell
uv run --locked --env-file .env python -m app.worker --handler PREVIEW_CONVERT=app.preview_worker:handle_preview --lease-seconds 1200
uv run --locked --env-file .env python -m unittest discover -s tests -p test_file_gateway.py -v
```

## 发布、下架和恢复

空间管理员通过资料管理和审计接口处理下架、恢复与待发布版本。管理员仅获得所在空间的管理操作和必要元数据。跨空间发布以固定来源版本和明确的目标受众授权创建或追加发布件，并持续检查原件状态。恢复受保护资料会回到待审核状态，经当前授权确认后恢复可读。

默认仅做逻辑下架。确认保留期后配置 `KB_RETENTION_DAYS` 并运行到期清理 worker。清理先核对资料状态、修订号与保留锁，保留仍有引用的对象。确认宋城 OSS 配置、保留策略及清理权限后再开启生产清理。未关联的最终对象需要存储与数据库对账。

```powershell
uv run --locked --env-file .env python -m app.worker --handler PURGE_ITEM=app.purge_worker:purge_item --handler DELETE_PRIVATE_BLOB=app.purge_worker:handle_delete_blob
uv run --locked --env-file .env python -m unittest discover -s tests -p test_item_lifecycle.py -v
```

## 文件管理 Web

根路径会进入 `/kb`。`/kb/items/{itemId}?versionId={versionId}` 打开资料或指定版本，未登录时可经钉钉授权回到该资料。需在 HTTPS 或本机地址访问页面。浏览器用 Web Crypto 计算上传文件的 SHA-256，当前实现需要为整个文件分配内存，大文件上传需在线上目标设备验证。跨空间发布页面需要填写已核验的受众 UUID 和发布依据。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_web_pages.py -v
```

配置 `KB_BROWSER_BINARY` 为可用的 Chromium 可执行文件路径后运行同一命令，额外验证真实浏览器中的目录、预览、退出和空间审计。测试使用独立的浏览器配置和本地 OAuth 夹具。

## 授权搜索与引用

`/kb` 搜索当前可访问的景区和集团空间。`POST /api/v1/search` 可按空间、资料类型和内容日期筛选。页面的文档、聊天记录和会议资料筛选由服务端在分页前执行。中文使用单字、双字词元，英文和数字统一归一化。PostgreSQL 先查索引候选，再根据现行权限选出各资料的可见版本，仅用获准的标题及正文计算排序。引用记录版本、段号，以及可用的 PDF 页码或会议时间。

worker 分开处理标题和正文。正文从归档文本、会议转写及支持的私有文件读取。二进制 Office 先用已经配置的 LibreOffice 转为 PDF，PDF 文本提取配置 `SEARCH_PDFTEXT_COMMAND` 指向 `pdftotext`。扫描件、媒体原始字节和压缩包以标题检索。文件正文索引的输入上限为 64 MiB，提取文本限制为 200 万字符。超过上限或解析失败会在后台任务上留下错误码，标题仍可按权限搜索。提供独立只读服务身份和隔离的文件处理进程。

```powershell
uv run --locked --env-file .env python -m app.worker --handler ITEM_VERSION_STORED=app.search_index:index_title --handler ITEM_VERSION_RELEASED=app.search_index:index_title --handler INDEX_DOCUMENT_CONTENT=app.search_index:handle_index_content --lease-seconds 1200
uv run --locked --env-file .env python -m unittest discover -s tests -p test_search.py -v
```

## WorkBuddy 企业连接器

试点字段、可选技能包和双账号验收步骤见 [WorkBuddy 接入与插件说明](integrations/workbuddy/README.md)。

Codex 的独立 OAuth、MCP 直连配置和插件模板见 [Codex 接入说明](integrations/codex/README.md)。

一期使用管理员预先登记回调地址的企业连接器。配置 `KB_PUBLIC_ORIGIN`、`WORKBUDDY_CLIENT_ID`、`WORKBUDDY_CLIENT_SECRET`、`WORKBUDDY_REDIRECT_URI`。在 WorkBuddy 控制台选择 OAuth 2.0 授权码方式，填写 `/oauth/authorize`、`/oauth/token` 与 `/oauth/userinfo` 的完整地址，作用域填 `knowledge.read`，用户名称字段填 `name`，MCP 地址填同域 `/mcp`，传输选择 HTTP。按照宋城试点控制台提供的真实回调地址逐字登记。 [WorkBuddy Enterprise 连接器管理](https://cloud.tencent.com/document/product/1831/134453) · [MCP HTTP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)

员工登录自建账号后确认授权。默认要求 S256 PKCE。若试点确认已登记的机密客户端只支持 OAuth 2.0 授权码与客户端密钥，`WORKBUDDY_REQUIRE_PKCE=false` 可用于该连接器配置。实时账号状态、资料 `AGENT_READ` 权限、令牌范围和受众在每次 MCP 请求重新校验。访问令牌 15 分钟过期，刷新凭据轮换且最长 7 天，可经 `/oauth/revoke` 撤销。调岗及资料撤权在下一次请求按新权限执行。停用或密码重置撤销旧 Agent 令牌、刷新凭据及未兑换授权码。WorkBuddy 真实租户回调、PKCE 模式、两个员工账号和宿主跳转仍按任务清单验收。

WorkBuddy 的上传与管理链接打开 `/kb/workspace`。员工用当前知识库账号上传到指定目录或追加版本。空间管理员可下架、恢复并查看该空间审计。链接中的目录和版本只用于定位，浏览器操作与后台入库均按当前权限执行。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_workbuddy_auth.py -v
```

## 来源连接与采集范围

自建系统管理员和空间管理员登录后可进入「采集工作台」。系统管理员登记连接和范围、发起采集并重试失败项。空间管理员查看所属空间任务、登记授权导入、补传原件和审核来源版本。文件校验失败可在产物明细按实际上传校验的追踪号排查。

系统管理员在 `/api/v1/admin/sources` 登记来源平台和凭据引用，再将明确的外部会话、文档目录或会议范围绑定到目标空间。凭据引用格式为 `env:VARIABLE_NAME` 或 `vault:secret/path`，服务凭据本身由采集进程配置。范围内配置授权起止、申请依据和缓存有效期。空间管理员只查其管理空间的来源状态。撤销立即通过共用资料判权收回查用。恢复已撤销范围需登记新的授权依据，相关资料等待权限重新同步。

自建模式更新连接或范围时通过 `If-Match` 提交对应修订号。调用 `/runs` 或 `/imports` 时同时提交范围的 `If-Match` 和连接的 `X-Source-Connection-Revision`。修订已变化时刷新来源配置并重新核对批准范围。系统管理员的管理界面通过 `includeConfiguration=true` 查询有效的凭据引用。

钉钉听记与飞书妙记可在 `MINUTES` 选择器中登记 `meetingLinks`，以 `ids` 中的产物标识为键，提供已核对的 `meetingId`、带时区的 `startedAt` 和可选的 `endedAt`。录制、转写及源纪要保留来源产物标识，并关联该场次。缺少映射的已有范围使用平台返回的听记或妙记标识及来源时间。试点联验使用已核对的场次映射。

`POST /api/v1/admin/scopes/{scopeId}/runs` 建立回补或增量任务。采集 worker 在一个事务写入发现清单、后续归档任务及页游标。增量范围游标在末页保存，回补保留独立游标。归档将来源、版本、正文与经过 SHA-256 校验的私有对象关联。归档成功的资料先保持待发布。已有版本只有获得明确、有效的来源授权时才能查用。

授权人通过 `POST /api/v1/admin/scopes/{scopeId}/imports` 登记来源 ID、批准范围、时间、修订、逐项授权依据和产物。正文可直接归档，文件需提交预期长度、格式和 SHA-256，再用返回的 `importItemId` 走上传接口。未生成、等产物及授权受限分别保留。空间管理员通过 `PUT /api/v1/items/{itemId}/source-acl` 提交已归档版本、已核验的来源账号、适用动作和授权时效。新快照只开放其中明确列出的版本。

### 来源采集进程

```powershell
uv run --locked --env-file .env python -m app.worker --lease-seconds 1200 `
  --handler INGEST_DISCOVER=app.source_worker:handle_discovery `
  --handler INGEST_ARCHIVE=app.source_worker:handle_archive `
  --handler SOURCE_CONNECTION_CHANGED=app.source_worker:handle_configuration `
  --handler SOURCE_SCOPE_CHANGED=app.source_worker:handle_configuration
```

| 来源 | 运行配置与已接入范围 | 联调与授权导入 |
|---|---|---|
| 钉钉 | `DWS_EXECUTABLE` 指向官方 CLI 的绝对路径。连接的 `env:` 指向获准的 `corpId:userId` 配置，`DWS_CONFIG_DIR` 使用独立运行身份。支持获准群消息、附件、钉盘文件及可取得的历史版本。 | 宋城批准群和目录、正式历史窗口与配额待验。钉钉在线文档历史版和无法取得的原件走授权导入。 [钉钉官方 CLI](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli) |
| 钉钉会议 | 会议范围登记已核对的 `MINUTES` 任务标识。录制、纪要与转写分别归档。 | 听记录制是否为会议原件、场次关联以及转写时间字段由宋城样本验收。 [AI 听记命令](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/main/skills/multi/dingtalk-minutes/references/minutes.md) |
| 企业微信 | `env:` 指向匹配 `corp_id` 的 JSON。会话存档配置官方 C 库、存档 Secret 和按版本映射的 PEM 私钥。批准范围登记 `roomid` 或按参与人 ID 排序的 `direct:甲:乙`。外部会话归档前复查同意状态。微盘配置下载操作者、应用 Secret、`WECOM_MEDIA_HOSTS` 和 `spaceid/fatherid` 目录。 | 默认按 3 天保护可回补窗口，宋城以官方 SDK 实际可取范围确定 `history_days`。真实 ABI、外部同意范围、微盘操作者权限、在线文档导出与历史修订分别验收。在线文档和 SDK 窗口以外的内容使用批准导出导入。 [会话内容存档](https://developer.work.weixin.qq.com/document/path/91774) · [会话同意状态](https://developer.work.weixin.qq.com/document/path/91782) · [微盘文件下载](https://developer.work.weixin.qq.com/document/path/97881) |
| 飞书 | `env:` 指向当前租户的 `tenant_key`、`app_id`、`app_secret` JSON。支持明确登记的群、目录直属文件，在线文档导出支持 `doc`、`docx`、`sheet`。 | 每个获准目录分别登记。历史云文档修订、当前导出无法覆盖的格式，以及采集前已离开批准目录的文件走授权交接。 [会话历史](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list) · [导出任务](https://open.feishu.cn/document/server-docs/docs/drive-v1/export_task/create) |
| 飞书会议 | `MINUTES` 使用核对后的妙记标识，抓取录制文件、源总结和带时码 SRT。`FEISHU_MEDIA_HOSTS` 配置获准的逗号分隔下载主机。使用妙记创建时间选择采集窗口，逐字稿使用 SRT 相对偏移。 | 宋城确认场次与妙记的映射、真实下载主机和可导出权限，原件、逐字稿与纪要分别验收。 [妙记录制媒体](https://open.larkenterprise.com/document/minutes-v1/minute-media/get) · [官方 SDK](https://github.com/larksuite/oapi-sdk-python) |
| 腾讯会议 | `env:` 指向企业自建应用配置 JSON，连接的租户标识填 `app_id`。配置操作者、`sdk_id`、AK/SK 与 `sts_token_file`，使用 `MEETING` 或与操作者相同的 `MEETING_HOST`。`TENCENT_MEETING_MEDIA_HOSTS` 登记获准下载主机。采集云录制、会议原文逐字稿和元宝源纪要。 | 实际票据由获准的企业 Webhook 流程签发，并原子替换该只读票据文件，两类敏感接口每次调用读取最新值。宋城套餐、主持人范围、元宝产物、原件下载主机待验。 [会议回顾列表](https://cloud.tencent.com/document/product/1095/51189) · [自建应用票据](https://cloud.tencent.com/document/product/1095/127650) · [智能纪要](https://cloud.tencent.com/document/product/1095/109458) |

空间管理员在 `/kb` 的「采集任务」查看本空间的归档数、失败阶段和追踪号。系统管理员的「采集运维」支持查看游标和定向重试。部署后排程执行 `app.ingest_ops`，用 `ingest_attention` 日志关联试点告警。授权配置、后台日志和真实接入按任务清单验收。

```powershell
uv run --locked --env-file .env python -m app.ingest_ops
uv run --locked --env-file .env python -m unittest discover -s tests -p test_source_scopes.py -v
uv run --locked --env-file .env python -m unittest discover -s tests -p test_ingest.py -v
```

## 后台任务与审计

生产者在同一个 `connection.transaction()` 中写入业务数据、调用 `app.outbox.enqueue` 传入稳定的 `dedupe_key` 和 `trace_id`，再通过 `app.audit.append_audit` 写入需要同事务提交的审计。同键同任务保留首次排程和追踪号。同键出现不同事件类型、归属对象或负载时抛出 `OutboxConflict`。

worker 在短事务中领取到期任务或接管已到期租约。每次领取递增租约修订号，处理器用同一数据库连接在独立事务中完成数据库写入。提交时再次锁定队列行，按当前修订号和到期时间判定所有权。失去租约后回滚处理器的数据库写入，并记录拒绝原因。跨服务处理器沿用任务的稳定去重键处理可重放的外部操作。 [PostgreSQL 行锁与 SKIP LOCKED](https://www.postgresql.org/docs/16/sql-select.html)

处理器签名为 `handler(connection, task) -> None`。可重试异常使用 `app.outbox.RetryableTaskError` 和稳定错误码。默认租约 60 秒，最多执行 5 次，重试间隔 5 秒。达到上限后任务进入 `FAILED`。数据库错误使当前进程显式失败，剩余租约到期后其他 worker 可接管。

部署时用 `--handler EVENT_TYPE=module:function` 注册已实现的处理器。该参数可重复，各进程只领取已注册类型。`--once` 执行一轮后退出。可用参数如下。

```powershell
uv run --locked --env-file .env python -m app.worker --help
```

任务审计包含领取、接管、重试、完成和失败，按 `audit_event.trace_id` 查询。日志保留失败阶段和稳定错误码，审计详情保存任务 ID、次数和租约修订号。原有无追踪号的任务在首次领取时使用自身 ID 并持久化。

在本地 PostgreSQL 验证后台任务。此命令包含实际 CLI 重启后的失败重试。

```powershell
uv run --locked --env-file .env python -m unittest discover -s tests -p test_outbox.py -v
```

私有 OSS 的公开读取拒绝及服务身份验证由授权环境完成，状态见 [一期任务清单](docs/phase-1-task-list.md#宋城后端接口和租户授权阻塞)。

## 暂停本地数据库

```powershell
docker compose -p scai-market-kb-local --env-file .env stop postgres
```
