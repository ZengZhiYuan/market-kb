# 一期试点部署与值班手册

配套文件为[一期技术方案](phase-1-technical-design.md)、[一期验收记录](phase-1-pilot-acceptance.md)和[上线检查清单](phase-1-go-live-checklist.md)。联调材料、对接方和顺序以验收记录为准。部署、资料授权和验收使用批准的账号、目录与样本。

宋城试点的登录、人员身份和权限以宋城后端接口契约为准，当前待联调。现有 `org-sync` 及直接钉钉登录用于本地身份验证。KB-13-T01 至 T03 已通过本地回归，宋城真实部署、六路租户、私有 OSS、故障恢复和告警投递等步骤按上线检查清单执行。

## 部署配置

| 配置 | 交付方 | 核对项 |
|---|---|---|
| 身份与空间 | 宋城后端、知识库负责人 | 登录、员工和权限测试接口、鉴权和响应示例。准备两个景区与集团的普通员工、兼岗、空间管理员、系统配置管理员及失效权限样本。 |
| Web 与 Agent | 平台及 Agent 研发 | TLS 网关、`KB_PUBLIC_ORIGIN`、WorkBuddy 企业连接器回调和逐员工授权。宋城登录入口与会话传递按联调契约配置。网关访问日志去掉 OAuth 查询字符串和敏感头。 |
| PostgreSQL | 数据库平台 | PostgreSQL 16 或以上，迁移账号和运行账号分开。备份加密，确定恢复点、恢复时间目标和恢复环境，限制访问备份及审计记录。 |
| 私有 OSS | 宋城对象存储管理员 | 试点桶、最小权限服务身份。区分暂存上传、最终原件、预览产物及清理权限。配置网页源的 CORS 和 `ETag` 暴露，验证匿名访问拒绝和历史版本保留。 |
| 六路来源 | 各平台及业务授权人 | 使用明确范围与生效时窗，记录历史窗口、可取产物、下架和撤权处理，提交真实测试样本及授权凭证引用。见 [逐路验收记录](phase-1-pilot-acceptance.md)。 |

### 容器运行

镜像使用 `Dockerfile` 构建，包含 Python 3.12、锁定的应用依赖、LibreOffice、FFmpeg、`pdftotext` 和中文字体。服务以 UID `10001` 运行，文件系统只读，临时文件落 `/tmp`。根据试点的最大文件、并发和转换内存预留空间，验证 1 GiB Web 上传及大型媒体处理。保存候选镜像摘要和对应的 13 个迁移版本以便恢复演练。

试点部署使用[一期任务清单的离线交付包和命令](phase-1-task-list.md#离线交付包)，其中记录本轮候选及回滚镜像的标签、摘要、导入命令和迁移版本。`ops` 默认执行数据库迁移，运行前核对目标数据库、候选镜像和备份恢复点。

| 部署环境变量 | 内容 |
|---|---|
| `KB_IMAGE`、`KB_HTTP_PORT` | 候选镜像引用和宿主回环端口，公网 TLS 由批准的网关终止。 |
| `KB_WEB_ENV_FILE` | 数据库运行 DSN、私有 OSS 身份、`KB_PUBLIC_ORIGIN`、WorkBuddy 配置和保留期。身份配置等待宋城接口契约，本地验证可用现有 OAuth 夹具。 |
| `KB_ORG_ENV_FILE` | 原钉钉目录验证进程使用的数据库 DSN 和授权应用配置。环境文件仍用于 Compose 解析，运行身份联调待宋城后端接口。 |
| `KB_FILES_ENV_FILE` | 数据库运行 DSN、对象校验及清理身份、`PREVIEW_OFFICE_COMMAND=/usr/bin/libreoffice`、`PREVIEW_FFMPEG_COMMAND=/usr/bin/ffmpeg` 和 `SEARCH_PDFTEXT_COMMAND=/usr/bin/pdftotext`。 |
| `KB_SOURCE_ENV_FILE` | 数据库运行 DSN、入库 OSS 身份、各来源凭据引用与媒体主机。DWS Linux 可执行文件配置为绝对路径，`DWS_CONFIG_DIR=/var/lib/kb-dws`。来源临时链接和票据不入库。 |
| `KB_SOURCE_ASSETS_DIR`、`KB_DWS_STATE_DIR` | 来源资产只读目录和 DWS 独立账户状态目录。企业微信官方 C SDK、RSA PEM 及腾讯会议短期 STS 文件放来源资产目录，运行用户可读。DWS 账户状态目录允许该 UID 持久化已授权状态。 |
| `KB_OPS_ENV_FILE` | 按任务注入迁移、配置或恢复核验的独立数据库身份，只读恢复核验增加对象读取身份。首次授权时填审批后的 `DINGTALK_CORP_ID`。 |

### 身份初始化

宋城后端与知识库负责人先根据契约验证会话、员工标识和景区授权，再以试点账号核对 A、B、集团和仅配置管理员的空间及操作。记录试点使用的身份配置、真实会话失效和撤权时限。以验收记录中的第 1 步作为进入真实资料查用的条件。

本地复跑时，等待首次通讯录夹具同步成功。将企业、初始配置管理员和空间登记到清单，字段为 `corp_id`、`system_admin_ding_user_id`、`change_ref` 和 `spaces`，空间字段为 `code`、`name` 与 `kind`。通过 `ops` 容器只读挂载清单，先运行 `python -m app.pilot_bootstrap /run/pilot.json` 校验，再按本地演练步骤使用 `--apply`。

### 来源增量和清理

1. 配置管理员登记批准的来源及范围，景区资料管理员审核版本级来源 ACL 和用户映射。先核对真实历史样本和已授权产物，再为通过相应分路验收的范围启用增量。
2. 按平台频控和授权窗口配置定时执行 `python -m app.source_schedule /run/schedule.json`。只读挂载的数组每项包含 `scope_id`、带时区的 `first_from`、`window_seconds` 与 `delay_seconds`。同一来源范围只允许一个活动任务。深历史、补采和来源撤回对账走独立回补或授权导入。
3. 定期运行 `python -m app.ingest_ops` 对账耗尽的后台事件和采集状态。平台按 `trace_id` 与错误码去重，记录告警接收人及确认时间。真实调度频率、消息迟到窗口及告警渠道待试点确认。
4. 定期运行 `python -m app.upload_cleanup`，按 `UPLOAD_STAGING_CLEANUP` 状态与追踪号核对暂存及分片清理。运行 `python -m app.object_inventory` 只读对账最终前缀。退出码 `2` 表示存在待核对对象，先查上传、采集、回收任务和数据库引用。

## 备份与恢复

1. 在一致性演练窗口暂停写入和物理清理，确认活动采集、上传校验和预览任务已排空或记录对应租约。以同一恢复点编号保存 PostgreSQL 备份和 OSS 对象版本清单。对象清单包含 `kb_blob` 引用覆盖的原件、历史版本和已生成的预览产物，记录对象键、备份版本、SHA-256、长度和备份位置。限制对清单的访问。
2. 用 `pg_dump -Fc --no-owner --no-acl --file=/secure/kb.dump` 导出到批准的加密备份环境。用 `pg_restore --list /secure/kb.dump` 核对备份可读。对象桶保留版本或定点备份，由批准的平台身份同步原件和元数据。
3. 将同一个恢复点的数据库与 OSS 恢复到独立环境。使用目标环境的标准 PostgreSQL 连接变量，运行 `pg_restore --single-transaction --exit-on-error --no-owner --no-acl --dbname=kb_restore /secure/kb.dump`。恢复对象的桶名若变化，先由数据库和对象管理员完成可审计的引用映射。权威恢复验收执行 `python -m app.pilot_restore`，遍历对象账本并核对每份原件的长度和 SHA-256。演练抽样可用 `--limit`，记录未查项数量。
4. 在隔离环境启动对应镜像，检查 `/healthz`、身份与权限服务、两景区隔离、当前与历史版本、保留锁、下载和索引。核对 `source_scope.cursor`、`ingest_run`、`outbox_event` 和 `audit_event`。恢复时记录未完成任务的租约、重试时间和追踪号。worker 接管后，从已提交游标续跑，再对比任务、原件和版本。
5. 记录恢复点、实测恢复时间、对象核验总数和失败数、恢复后首个成功任务及告警接收证据。发现指纹异常、权限错误或未解释的游标差异时，保持隔离，使用同一恢复点的备份重做核验。
6. 应用故障且数据库结构兼容时，按变更单切回已核对的旧镜像。迁移改变结构时先停止写入，再按同一恢复点恢复数据库、对象和镜像。宋城试点负责人签核回滚，平台值班人员复跑读写和权限冒烟后按批准范围恢复流量。

## 值班与定位

先记录环境、时间、当前版本、接口返回的 `traceId` 或 `X-Trace-Id`、运行和产物 ID。用相同追踪号查询应用日志、任务和审计。手工定向重试会生成新的追踪号，交接时同时记录原失败和重试追踪号。

| 信号 | 核查与处置 | 交接对象 |
|---|---|---|
| 登录返回 `401` 或授权服务返回 `503` | 核对 Web 日志、宋城会话校验、员工状态、权限返回和上游响应时间。宋城联调以接口契约和请求追踪号为准。本地夹具遇到 `ORG_SNAPSHOT_STALE` 时核查本地组织快照和时钟。 | 宋城后端、知识库后端 |
| 调岗、离职、下架或恢复后的查用不符 | 用同一测试身份重试 Web、旧版本、带旧 ETag 的 Range 请求、搜索和 Agent。比对变更时间、来源 ACL、资料状态和审计。确认普通资料或受保护资料的恢复状态。 | 宋城组织或权限管理员、景区资料管理员、知识库测试 |
| 采集下载中断 `INGEST_SOURCE_READ_INTERRUPTED` | 在运行明细核对产物、阶段、重试时间，按追踪号核对 worker 日志及 `OUTBOX_RETRY`。查来源授权、临时链接、历史窗口和网络。确认计划重试结果。 | 对应来源管理员、知识库接入研发 |
| 网关下载中断 `OSS_STREAM_INTERRUPTED` | 用响应头 `X-Trace-Id` 查 `file_stream_failed`。核对请求版本、Range、已有文件长度及 ETag，经当前权限校验重新下载或续传。 | 对象存储管理员、知识库平台 |
| 数据库异常或任务长期 `RUNNING` | 关联 `outbox_database_error` 的 `event_id`、追踪号和 SQLSTATE，核对最近一次提交、租约到期和 worker 类型。数据库恢复后检查 `OUTBOX_TAKEOVER` 及后续审计，由 worker 续跑并核对游标。 | 宋城 DBA、知识库平台值班 |
| 指纹不符或恢复对象校验失败 | 在采集条目的 `VERIFY` 阶段核对 `UPLOAD_SHA256_MISMATCH`、`INGEST_ARCHIVE` 审计和 `ingest_attention`。确保源字节正确后定向重试。`PILOT_RESTORE_FINGERPRINT_MISMATCH` 按追踪号与对象 ID 定位，再用同一恢复点核验。 | 来源授权人、对象存储管理员、知识库平台 |
| 跨景区或错误资料暴露 | 立即关闭相关访问，按批准的处置权限撤销异常绑定、来源范围、ACL 或下架资料。保留审计，复验旧地址、Range、下载和 Agent，再由试点负责人决定恢复。 | 宋城试点负责人、权限管理员、知识库平台 |

值班交接登记未完成事项、负责人、最近追踪号和下次检查时间。上线与回滚完成后，在[验收记录](phase-1-pilot-acceptance.md)填入执行证据，在[上线检查清单](phase-1-go-live-checklist.md)完成交接。工单和验收记录使用脱敏样本及配置引用。票据、私钥、临时下载链接和聊天正文走受控渠道。
