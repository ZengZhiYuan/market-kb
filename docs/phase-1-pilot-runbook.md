# 一期试点部署与值班手册

配套文件为[一期技术方案](phase-1-technical-design.md)、[一期验收记录](phase-1-pilot-acceptance.md)和[上线检查清单](phase-1-go-live-checklist.md)。按验收记录中的[材料与对接方](phase-1-pilot-acceptance.md#pilot-materials)和[联调顺序](phase-1-pilot-acceptance.md#pilot-sequence)执行。KB-13-T01 至 T03 已完成自建账号本地复跑，宋城真实环境、六路租户、私有 OSS、恢复和告警仍待联调。

## 部署配置

| 配置 | 交付方 | 值班核对项 |
|---|---|---|
| 账号与空间 | 宋城组织、景区负责人和知识库账号管理员 | 批准的试点名册、首位系统配置管理员、空间代码和角色，账号开停用、调岗及重置的审批和凭据交付。 |
| Web 与 Agent | 宋城网关、WorkBuddy 管理员和知识库平台 | 试点域名、TLS、`KB_PUBLIC_ORIGIN`、连接器回调和 PKCE、两名逐人授权账号。网关日志去掉 OAuth 查询字符串和敏感头。 |
| PostgreSQL | 宋城 DBA 和知识库平台 | PostgreSQL 16 或以上、隔离试点与恢复库、独立迁移及运行身份、可查的迁移账本和加密备份。 |
| 私有 OSS | 宋城对象存储管理员 | 试点与恢复桶、区域和端点、暂存上传、入库、预览、回收及恢复读取的限权身份。核对业务 Web 源 CORS、`ETag` 暴露、匿名拒绝和对象版本保留。 |
| 六路来源 | 各平台管理员、资料授权人和知识库接入研发 | 核验外部账号、租户、采集范围及历史窗口，登记获准产物、逐人来源 ACL、下架和撤权样本。试点确认来源配置及运维入口。 |
| 监控与恢复 | 宋城 DBA、对象存储管理员和平台值班 | 同一恢复点的数据库与对象版本清单、恢复点与时间目标、告警渠道与接收人、暂停写入与回滚决策人。 |

### 容器运行

当前本机验收的候选为 `pilot-20261201-rc6`，使用 `0021`。回滚目标为 `pilot-20261130-rc5` 和迁移前同一恢复点的 `0019` PostgreSQL 及 OSS。离线包已有完整的导入、升级、权限验证及回滚命令。宋城真实环境与私有 OSS 待联调。[0021 离线交付说明](../outputs/phase-1-pilot-20261201-rc6/README.md)

试点管理员工作台的 `0018` 离线镜像为 `pilot-20261130-rc4`。启用 P1 来源运维时，使用含 `0019` 的 RC5 或经核验的后续镜像，按[来源增量和清理](#来源增量和清理)执行迁移、启用和回滚。[RC4 离线交付说明](../outputs/phase-1-pilot-20261130-rc4/README.md)

从旧钉钉身份切换到自建账号时，KB-13-D01 的 `0018` 候选为 `pilot-20261130-rc3`，回滚目标为 `0013` 的 `pilot-20261128-rc2`。恢复身份迁移前同一恢复点的数据库与对象后，使用 `rc2` 校验和启动。[自建账号离线交付说明](../outputs/phase-1-pilot-20261130-rc3/README.md)

候选镜像以 UID `10001` 运行，文件系统只读，临时文件落 `/tmp`。按试点最大文件、并发、LibreOffice 和 FFmpeg 的转换内存准备资源。使用旧版 Compose 停止旧 API、两组 worker 和 `org-sync` 后取得迁移前恢复点。迁移由 `ops` 使用迁移身份执行。候选部署启动 API、`file-worker` 和 `source-worker`，使用同一专用 Compose 项目时清除旧孤立服务。核对旧登录入口关闭、`org-sync` 容器已移除、`/healthz` 的 `database=ready`、镜像对应的 `schemaVersion` 及两组 worker 的处理日志。

| 配置项 | 内容 |
|---|---|
| `KB_IMAGE`、`KB_HTTP_PORT` | 已核对的镜像及宿主回环端口，TLS 由批准的网关终止。 |
| `KB_WEB_ENV_FILE` | 运行 DSN、私有 OSS、HTTPS 业务源 `KB_PUBLIC_ORIGIN`、WorkBuddy 配置和数据保留期。 |
| `KB_FILES_ENV_FILE` | 运行 DSN、对象校验及清理身份、`PREVIEW_OFFICE_COMMAND=/usr/bin/libreoffice`、`PREVIEW_FFMPEG_COMMAND=/usr/bin/ffmpeg` 和 `SEARCH_PDFTEXT_COMMAND=/usr/bin/pdftotext`。 |
| `KB_SOURCE_ENV_FILE` | 运行 DSN、入库 OSS 身份、各来源凭据引用和批准媒体主机。DWS Linux 可执行文件使用绝对路径，`DWS_CONFIG_DIR=/var/lib/kb-dws`。 |
| `KB_SOURCE_ASSETS_DIR`、`KB_DWS_STATE_DIR` | 来源资产只读目录与 DWS 独立账户状态目录。企微 C SDK、RSA PEM 和腾讯会议短期 STS 文件按批准配置挂载，DWS 状态目录允许运行用户写入。 |
| `KB_OPS_ENV_FILE` | 按任务注入迁移、受控初始化或恢复核验身份。恢复校验使用目标库读取权限和目标 OSS 读取权限。 |

### 自建开户、重置与配权

1. 宋城组织与景区负责人核准试点员工、首位配置管理员、凭据接收人及 A／B／集团角色。平台运行 `python -m app.pilot_bootstrap <清单路径> --local-spaces` 预检，审批后追加 `--apply`，核对空间代码、UUID 和审计。再以审批后的运行身份执行 `python -m app.local_accounts --login-name <登录名> --display-name <显示名>` 开通首位管理员。迁移保留员工经核验后可使用 `--existing-user-id` 保留原 UUID。
2. 管理员在 `/kb/login` 使用一次性激活凭据设置密码，经 `/kb/admin/users` 为试点员工开户。激活和重置凭据经受控渠道交付，签发后 30 分钟有效。交接只记录用户 UUID、审批和追踪号。重置签发后旧 Web 会话和 WorkBuddy 凭据失效，员工使用新凭据完成密码设置后再验证登录。
3. 按审批配置景区和集团空间角色，用 `/api/v1/me` 核对 A、B、集团、兼岗及仅配置管理员的可见范围。各平台管理员提供人员映射，知识库管理员按平台、租户及连接使用的外部 ID 核验或撤销绑定。景区资料管理员审核版本和操作的来源 ACL 后再开放查用。
4. 宋城提交调岗、离职或停用确认后，由知识库管理员更新角色或停用账号。记录变更审计和生效时间。调岗后原会话按现行空间权限判定，停用后复验原会话、旧文件链接、Range、Agent 令牌及刷新。完成解绑、来源 ACL 调整及资料下架恢复时一并复验固定版本的集团发布件。

### 来源增量和清理

1. 通过试点管理员工作台登记来源连接、范围、目标空间与窗口。核验真实样本并批准增量范围后，参照[排程清单样例](../deploy/source-schedule.example.json)填写范围 ID、带时区的 `first_from`、窗口长度和延迟。钉钉听记与飞书妙记的自动采集使用明确的 `MINUTES` ID。已批准导出的历史文档和会议附件可走授权导入，会议附件需提供场次、开会时间及适用的主办人信息。
2. 启用来源运维前，按下节为 `0018` 数据库和 OSS 留存同一恢复点。应用 `0019` 后同步切换 API、worker 和运维进程所用镜像，核对 `/healthz` 的 `schemaVersion=19`。回滚到只支持 `0018` 的 RC4 时，从迁移前同一恢复点恢复 PostgreSQL 和 OSS。配置 `KB_IMAGE` 为已核验的 `0019` 镜像，`KB_OPS_ENV_FILE` 为只含运行凭据的环境文件，`KB_SOURCE_SCHEDULE_FILE` 为批准的清单路径。默认每 60 秒巡检，任务到期后积压 1,800 秒产生告警，可通过 `KB_SOURCE_POLL_SECONDS` 和 `KB_SOURCE_BACKLOG_SECONDS` 调整。清单变更后重建运维服务，使其重新读取。
3. 先运行单轮检查，再启动持续排程。增量发现耗尽重试后，检查 `CHECKPOINT_FAILED` 指向的运行记录，修复原因后在运行详情选择「补跑增量窗口」。系统原样提交该次运行的时间边界。成功覆盖失败窗口并提交游标后，自动排程继续。文件下载或校验失败时从运行详情按产物定向重试。

   ```bash
   docker compose --env-file /secure/kb-source-ops.env -f deploy/compose.source-ops.yaml run --rm source-ops python -m app.source_maintenance watch /run/source-schedule.json --once
   docker compose --env-file /secure/kb-source-ops.env -f deploy/compose.source-ops.yaml up -d source-ops
   docker compose --env-file /secure/kb-source-ops.env -f deploy/compose.source-ops.yaml exec -T source-ops python -m app.source_maintenance ack "$ALERT_ID" --reference "$TICKET_ID"
   ```

4. 值班日志采集器提取 `source-ops` 行末的 JSON，以 `event=ingest_alert` 和 `id` 去重，交接时记录范围、运行或产物 ID、错误码和追踪号。工单确认后停止重复提示，故障恢复后告警记录标记为已解决。宋城值班接收渠道、工单关联与实际收件确认待联验。
5. 执行 `python -m app.upload_cleanup`，按 `UPLOAD_STAGING_CLEANUP` 状态与追踪号核对暂存及分片清理。运行 `python -m app.object_inventory` 对账最终前缀。退出码为 `2` 时，核对上传、采集、回收任务及数据库引用。

## 备份与恢复

1. **取得同一恢复点。** DBA、OSS 管理员和值班人员暂停写入、增量调度和物理清理，确认活动任务已排空或记录对应租约。用同一恢复点编号保存 PostgreSQL 备份和 OSS 对象版本清单。包含数据库引用的原件、历史版本与预览产物，记录对象键、备份版本、SHA-256、长度及受控备份位置。
2. **核对备份。** 使用 `pg_dump -Fc --no-owner --no-acl --file=/secure/kb.dump` 导出到批准的备份环境，以 `pg_restore --list /secure/kb.dump` 核对清单。由批准的存储身份备份对应对象字节及元数据。
3. **恢复到隔离目标。** 核对目标 PostgreSQL 和 OSS 身份后，运行 `pg_restore --single-transaction --exit-on-error --no-owner --no-acl --dbname=kb_restore /secure/kb.dump`，恢复同一编号的对象。桶名变化时由 DBA 和对象存储管理员完成可审计的引用映射。使用目标库与目标 OSS 的只读身份运行 `python -m app.pilot_restore`，记录 `trace_id`、总数、通过、失败和未核对数。正式恢复核验要求失败数及未核对数均为 0，抽样演练使用 `--limit` 并登记范围。
4. **复核账号和资料。** 启动与恢复库匹配的镜像，检查 `/healthz`、原会话及当前账号状态、双景区和集团权限、来源 ACL、保留锁、版本、预览和搜索。对照变更记录核对恢复点之后的密码重置、停用、调岗、来源撤权和下架，经批准补做状态变更及凭据失效后再开放用户访问。
5. **复核待处理任务并续跑。** 核对 `source_scope.cursor`、`ingest_run`、`outbox_event` 和 `audit_event`，记录待重试时间、租约、任务 ID 与追踪号。由隔离 worker 接管到期租约，从已提交游标续跑，核对原件、版本、审计与下一次增量游标。核对指定值班人收到故障告警，记录实际恢复时间和首个成功任务。
6. **回滚与恢复流量。** 迁移账本兼容且镜像已核验时，按变更单切回应用镜像。结构不兼容时保持写入和调度暂停，使用同一恢复点的数据库、对象和匹配镜像恢复。发现指纹、权限或游标差异时保持隔离，定位并复验。宋城试点负责人签核回滚，平台值班完成读写及权限冒烟后再按批准范围恢复流量。

## 值班与定位

先记录环境、时间、版本、`traceId` 或 `X-Trace-Id`、运行、事件及产物 ID。定向重试会生成新追踪号，交接同时记录原失败和重试追踪号。[T03 的本地样本](phase-1-task-list.md#kb-13-t03-的本地恢复演练与故障回归)可用于演示日志与审计如何关联。

| 信号 | 核查与处置 | 交接对象 |
|---|---|---|
| 登录 `401` 或会话服务 `503` | 查 Web 日志、账号状态、会话到期、重置或停用审计。根据原因查数据库、时钟和请求来源。核验原会话和 Agent 令牌的结果。 | 知识库账号管理员、知识库后端、宋城 DBA |
| 调岗、停用、撤权或上下架后结果不符 | 比对空间角色、外部绑定、来源 ACL、资料或版本状态和审计时间。重试旧版本、预览、带旧 ETag 的 Range、搜索和 Agent 引用。 | 宋城组织或景区负责人、资料授权人、知识库测试 |
| 采集下载中断 `INGEST_SOURCE_READ_INTERRUPTED` | 按运行追踪号及事件 ID 核对来源授权、取件时效、重试时间、worker 日志和 `OUTBOX_RETRY` 审计，跟踪后续结果。 | 对应来源管理员、知识库接入研发 |
| 网关下载中断 `OSS_STREAM_INTERRUPTED` | 用响应头 `X-Trace-Id` 查 `file_stream_failed`，核对版本、已收字节和 ETag，经当前权限检查后续传或重新下载。 | OSS 管理员、知识库平台 |
| 数据库异常或任务长期 `RUNNING` | 关联 `outbox_database_error` 的事件 ID、追踪号和 SQLSTATE，核对提交边界和租约。数据库恢复后检查 `OUTBOX_TAKEOVER` 审计和游标，再观察 worker 续跑。 | 宋城 DBA、知识库平台值班 |
| SHA-256 不符 | 采集查 `VERIFY`、`UPLOAD_SHA256_MISMATCH`、`INGEST_ARCHIVE` 和 `ingest_attention`，确认正确源字节后定向重试。恢复查 `PILOT_RESTORE_FINGERPRINT_MISMATCH` 的对象 ID，按同一恢复点校验正确字节。 | 来源授权人、OSS 管理员、知识库平台 |
| 跨景区或错误资料暴露 | 停止相关访问并保留审计，根据范围撤销异常绑定、来源 ACL，或下架资料。复验旧入口，再由宋城试点负责人决定开放。 | 宋城试点负责人、权限与资料管理员、知识库平台 |

交接时登记未完成事项、负责人、最近追踪号和下次检查时间。在[验收记录](phase-1-pilot-acceptance.md)填写证据，在[上线检查清单](phase-1-go-live-checklist.md)完成交接。票据、私钥、临时下载链接和业务正文通过受控渠道传递。
