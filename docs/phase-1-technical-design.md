# 宋城企业知识库一期技术方案

**状态** 登录、人员身份与权限待宋城后端接口联调  
**更新日期** 2026-11-28

## 1. 一期交付范围

一期以**各景区按钉钉身份和资料权限查用**为首要验收目标。钉钉、企业微信、飞书的聊天和文档，以及钉钉会议、腾讯会议、飞书会议的会议原件和纪要，都按宋城确认的授权清单归档。原件指源平台可提供并允许转存的录音、录像及会议附件。云文档保存源平台支持的导出快照，登记源格式、导出格式和修订标识。

采用宋城管理的 **PostgreSQL、私有 OSS、知识库服务和后台任务进程**。宋城后端提供登录、当前员工身份和权限接口，知识库服务在 Web 和 Agent 请求中执行这些权限及知识库业务规则。首个 Agent 宿主按 WorkBuddy Enterprise 设计，以企业自建连接器和逐用户授权可用为前提。插件提供检索、问答引用和资料操作入口，Web 承接文件夹、上传下载、预览、历史版本和管理员操作。 [WorkBuddy Enterprise 连接器](https://cloud.tencent.com/document/product/1831/134453)

首批试点用两个景区和一个集团共享空间。授权清单要明确源组织、群或目录、会议范围、历史起止时间、资料负责人、可转存产物和员工可见范围。宋城各租户的接口权益、历史窗口、纪要获取路径和宿主部署能力，用真实账号和授权样本确认。

```mermaid
flowchart LR
  S["六路授权来源"] --> W["采集与处理任务"]
  W --> D["PostgreSQL"]
  W --> O["私有 OSS"]
  A["宋城后端登录、人员和权限接口"] --> K["知识库服务"]
  D --> K
  O --> K
  K --> P["WorkBuddy 插件"]
  K --> B["知识库 Web"]
```

## 2. 宋城身份与权限接口

### 2.1 绑定关系

1. 宋城后端提供登录态校验、当前员工身份和权限接口，均为**待宋城后端接口联调**。知识库按接口返回的稳定员工标识关联资料、审计和来源身份。员工标识的作用范围由宋城确认。
2. 知识库在目录、搜索、预览下载、历史版本和 Agent 请求中执行宋城返回的授权，并校验资料状态、祖先目录、具体版本、来源撤权与发布条件。权限粒度以联调契约为准，需明确客户端、景区、资料和操作范围各由哪一方判定。
3. WorkBuddy 的逐用户授权需要关联到同一宋城员工。知识库侧负责 MCP 逐请求核权。接入方式、会话失效和权限变更如何传递待双方确认。
4. 来源账号用 `(connection_id, external_user_key)` 关联已核验的员工身份。采集使用各来源独立授权的连接凭据，员工查用按宋城身份和实际授权判定。

仓库已有钉钉 OAuth、通讯录快照和景区绑定，可用于本地夹具回归。本次提供的通讯录选人和开户资料描述宋城管理中台流程。线上登录入口、员工字段、权限来源及撤权机制以双方确认的接口为准。

### 2.2 权限矩阵

每个空间配置 `VIEWER`、`EDITOR`、`SPACE_ADMIN`。集团管理员对需要管理的集团或景区空间分别获授 `SPACE_ADMIN`。`SYSTEM_ADMIN` 是系统配置权限，可以叠加空间角色。矩阵中的「按资料」要求命中第 2.3 节的访问规则。

下表用于验收应用行为。宋城接口如何表达 A、B 景区、集团共享、兼岗、编辑和管理员的权限待联调，现有角色名可作为样本对照。仅有系统配置权的账号须按实际景区及资料权限读取。

| 操作 | 无目标空间授权 | VIEWER | EDITOR | SPACE_ADMIN | 仅 SYSTEM_ADMIN |
|---|---|---|---|---|---|
| 列目录、看标题、搜索、查版本 | 拒绝 | 按资料 `VIEW` | 按资料 `VIEW` | 按资料 `VIEW` | 拒绝 |
| 预览正文和附件 | 拒绝 | 按资料 `PREVIEW` | 按资料 `PREVIEW` | 按资料 `PREVIEW` | 拒绝 |
| 下载指定版本原件 | 拒绝 | 按资料 `DOWNLOAD` | 按资料 `DOWNLOAD` | 按资料 `DOWNLOAD` | 拒绝 |
| Agent 检索并引用正文 | 拒绝 | 按资料 `AGENT_READ` | 按资料 `AGENT_READ` | 按资料 `AGENT_READ` | 拒绝 |
| 创建文件夹、上传 | 拒绝 | 拒绝 | 目录可见且允许人工写入 | 目录可见且允许人工写入 | 拒绝 |
| 为手工文档追加版本 | 拒绝 | 拒绝 | 资料和目录允许人工写入 | 资料和目录允许人工写入 | 拒绝 |
| 设置发布权限、管理员导入 | 拒绝 | 拒绝 | 拒绝 | 仅管理空间，校验资料授权依据 | 拒绝 |
| 下架、恢复、查看空间审计 | 拒绝 | 拒绝 | 拒绝 | 仅管理空间，敏感字段按资料权限返回 | 拒绝 |
| 管理连接、采集任务和组织映射 | 拒绝 | 拒绝 | 拒绝 | 查看本空间采集结果 | 可配置及调度，按最小字段查看状态 |

### 2.3 访问判定

- 通用条件为**员工状态有效、组织数据在有效期内、空间角色允许操作、目标与目录路径的授权通过**。组织快照过期、来源授权过期或判权服务异常时，受影响的请求显式失败。空间角色取绑定中的最高权限，资料权限继续约束该角色。
- 资料策略为 `INHERIT`、`SOURCE` 或 `PUBLISHED`。`INHERIT` 沿用祖先目录和空间权限。`SOURCE` 还要求有效的来源授权快照，用户命中经核验的来源人员授权。`PUBLISHED` 依据可核对的发布授权，按指定钉钉员工、部门或角色开放。受限祖先目录需要通过 `VIEW` 和所请求的读操作授权，写入需要目标可见且目录允许人工写入。
- `PREVIEW`、`DOWNLOAD` 都以 `VIEW` 为前提。`AGENT_READ` 还要求 `PREVIEW` 及资料级 Agent 使用许可。搜索标题要求 `VIEW`，正文参与匹配、排序及摘录要求 `PREVIEW`。Agent 检索只在具备 `AGENT_READ` 的范围执行。版本、预览文件和下载流沿用资源权限，历史版本按具体版本授权判断。
- 发布授权必须记录允许的受众、操作及版本范围。授权限定版本时，新版本先归档，获准后才标记发布并更新当前版本指针。员工的默认打开版本取其获准查看的最新已发布版本。景区资料获准发布到集团时，在目标集团目录建立发布件，保留原来源对象与获准版本关联，可复用已核验的文件对象。播放文件和预览文件沿用所属版本的访问范围。
- 原始资料先以 `PENDING` 归档，确认员工可见范围后转 `ACTIVE`。员工离职、空间解绑、来源成员撤权、范围撤销或管理员下架生效后，后端在下一次访问拒绝对应操作。批量搜索与索引的候选结果同样查当前状态。来源范围被撤销时，关联发布件也暂停，按保留的转存和发布授权依据复核。
- 管理权限和阅读权限分别判定。有管理权限的人员可按资源 ID 处置其空间内的受限文件。此时管理列表仅返回 ID、类型、日期、同步和归档状态。文件名、内容、原链接和访问对象名单继续按各自读权限返回。

共用资料判权在请求事务内核对有效组织、空间、目录路径和指定版本。授权动作与版本都在取正文、文件对象和预览产物前检查。集团发布件依照目标空间与获准版本读权限开放，同时校验原版、原空间、消息状态和来源范围。读取者在相关连接上的来源身份已撤销时，其关联发布件也暂停访问。

## 3. PostgreSQL 表结构

除标注 `?` 的列外，字段必填。实体主键 `id` 为系统生成的 `uuid`，所有时间字段为 `timestamptz`，绝对时间按 UTC 保存。状态字段使用 `text` 和 `CHECK` 约束，来源扩展字段使用 `jsonb`。以下字段字典和约束按 PostgreSQL 16+ 评审。 [PostgreSQL 约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

### 3.1 组织与授权

下表保留当前迁移和本地夹具使用的组织、会话及绑定结构。生产接入待接口契约确认后确定员工映射、权限读取方式以及需要保存的字段。

| 表 | 字段 | 主键、外键和索引 |
|---|---|---|
| `org_sync_state` | `corp_id text`、`status text`、`revision bigint`、`cursor jsonb?`、`last_success_at timestamptz?`、`last_full_at timestamptz?`、`error_code text?` | PK `corp_id`。状态 `INITIALIZING` ／ `READY` ／ `ERROR`。游标存上次成功目录的指纹。账号可用性使用已提交快照、时效和用户状态判断。 |
| `org_user` | `id`、`corp_id text`、`ding_user_id text`、`display_name text`、`status text`、`updated_at timestamptz` | UQ `(corp_id, ding_user_id)` 和 `(corp_id, id)`。FK `corp_id → org_sync_state`。状态 `ACTIVE` ／ `DISABLED`。 |
| `org_unit` | `id`、`corp_id text`、`kind text`、`ding_unit_id text`、`parent_id uuid?`、`name text`、`active boolean`、`updated_at timestamptz` | UQ `(corp_id, kind, ding_unit_id)` 和 `(corp_id, id)`。FK `corp_id → org_sync_state`。`kind = DEPARTMENT / ROLE`。父节点用同组织复合外键约束，服务校验其为部门。索引 `(corp_id, parent_id)`。 |
| `org_membership` | `corp_id text`、`unit_id uuid`、`user_id uuid`、`updated_at timestamptz`、`role_scope_department_ids text[]` | PK `(unit_id, user_id)`。用带 `corp_id` 的复合外键保证同组织。反查索引 `(user_id, unit_id)`。数组保留角色成员在钉钉配置的管理部门 ID，默认空数组。 |
| `kb_space` | `id`、`code text`、`name text`、`kind text`、`active boolean`、`created_at timestamptz` | UQ `code`。`kind = PARK / GROUP`。 |
| `kb_space_role` | `id`、`space_id uuid`、`user_id uuid?`、`unit_id uuid?`、`include_descendants boolean`、`role text`、`granted_by uuid?`、`created_at timestamptz` | FK 到空间、用户、组织单元。用户与单元二选一。`(space_id, user_id, unit_id, role)` 按空值相等去重。分别索引用户、单元及空间。 |
| `kb_system_admin` | `user_id uuid`、`granted_by uuid?`、`created_at timestamptz` | `user_id` 为 PK 及员工 FK。首个管理员通过受控发布配置登记。 |
| `auth_request` | `id`、`kind text`、`digest text`、`client_id text`、`redirect_uri text`、`user_id uuid?`、`pkce_challenge text?`、`context jsonb`、`expires_at timestamptz`、`consumed_at timestamptz?` | UQ `digest`，索引 `expires_at`。`kind = DINGTALK_STATE / OAUTH_CODE`。通过单次事务消费。 |
| `auth_session` | `id`、`user_id uuid`、`client_id text`、`client_kind text`、`credential_digest text`、`scopes text[]`、`expires_at timestamptz`、`refresh_digest text?`、`refresh_expires_at timestamptz?`、`revoked_at timestamptz?`、`created_at timestamptz` | FK 到员工，凭据摘要唯一，索引 `(user_id, expires_at)`。`client_kind = WEB / MCP`。刷新时原子轮换凭据。 |

### 3.2 目录、资料、正文和文件

| 表 | 字段 | 主键、外键和索引 |
|---|---|---|
| `kb_item` | `id`、`space_id uuid`、`parent_id uuid?`、`kind text`、`title text`、`name_key text`、`state text`、`access_mode text`、`policy_evidence_ref text?`、`policy_checked_at timestamptz?`、`policy_valid_until timestamptz?`、`agent_allowed boolean`、`allow_manual_write boolean`、`current_version_id uuid?`、`source_object_id uuid?`、`meeting_id uuid?`、`message_source_object_id uuid?`、`revision bigint`、`created_by uuid?`、`created_at timestamptz`、`updated_at timestamptz`、`trashed_at timestamptz?`、`retain_until timestamptz?`、`retention_hold boolean` | UQ `(space_id, id)` 和非空 `(space_id, source_object_id)`。索引 `(space_id, parent_id, state, name_key, id)`。空间、来源、会议及消息均使用外键。`message_source_object_id → kb_message.source_object_id` 关联附件所属消息。 |
| `kb_item_grant` | `id`、`item_id uuid`、`user_id uuid?`、`unit_id uuid?`、`source_user_link_id uuid?`、`include_descendants boolean`、`action text`、`version_id uuid?`、`created_at timestamptz` | 三类授权对象恰选其一，三类主体列均关联实体。`action = VIEW / PREVIEW / DOWNLOAD / AGENT_READ`。版本为空表示授权覆盖该资料的版本集合。索引 `(item_id, action, version_id)`，同一资源、操作、版本和授权对象按空值相等去重。 |
| `kb_version` | `id`、`item_id uuid`、`version_no integer`、`blob_id uuid?`、`body_text text?`、`source_payload jsonb?`、`source_revision_key text?`、`derived_from_version_id uuid?`、`content_at timestamptz?`、`released_at timestamptz?`、`created_by uuid?`、`created_at timestamptz` | UQ `(item_id, id)`、`(item_id, version_no)` 和非空 `(item_id, source_revision_key)`。文件对象和派生来源版本使用外键。发布和保留状态可更新，版本正文和文件引用随版本提交固化。 |
| `kb_blob` | `id`、`bucket text`、`object_key text`、`sha256 text`、`size_bytes bigint`、`content_type text`、`created_at timestamptz` | UQ `(bucket, object_key)`。校验 64 位十六进制 SHA-256 和非负长度。保存私有对象位置。 |
| `kb_preview` | `id`、`version_id uuid`、`format text`、`part_no integer`、`blob_id uuid?`、`state text`、`error_code text?`、`updated_at timestamptz` | FK 到版本、文件对象。UQ `(version_id, format, part_no)`。状态 `PENDING` ／ `READY` ／ `UNSUPPORTED` ／ `FAILED`。 |
| `kb_search_chunk` | `id`、`version_id uuid`、`ordinal integer`、`text text`、`terms tsvector`、`page_no integer?`、`start_ms bigint?`、`end_ms bigint?` | UQ `(version_id, ordinal)`。`terms` 建 GIN 索引。按页码、段号或会议时间定位，查询使用每项最新获准的已发布版本。 |

`kb_item.kind` 取 `FOLDER`、`DOCUMENT`、`CHAT_MESSAGE`、`CHAT_ATTACHMENT`、`MEETING_RECORDING`、`MEETING_TRANSCRIPT`、`MEETING_MINUTES` 或 `MEETING_ATTACHMENT`。目录用同一条路径模型管理。聊天文字、逐字稿、纪要正文和获准留存的源数据存数据库。文件、附件、云文档导出件、录音录像及预览产物存 OSS。`source_payload` 保存获准归档的结构化字段，含源对象标识和原有正文格式。凭据、临时下载签名及无关个人字段在接入时剔除。

资源状态为 `PENDING → ACTIVE → TRASHED → PURGING → PURGED`。回收期内可恢复到符合当前权限的状态。`PENDING` 可以已有可核验原件，`ACTIVE` 还要求权限完整。目录无版本，`ACTIVE` 非目录有已发布的当前版本。文件类版本需要 `blob_id`。文字和结构化产物保存授权正文、来源载荷或逐字稿分段。资料创建时默认 `agent_allowed = false`，来源同步件由采集任务追加版本，`allow_manual_write` 由目录用途决定。发布件的 `derived_from_version_id` 指向获准的来源版本。

### 3.3 来源与导入

| 表 | 字段 | 主键、外键和索引 |
|---|---|---|
| `source_connection` | `id`、`provider text`、`provider_tenant_key text`、`credential_ref text`、`state text`、`created_at timestamptz`、`updated_at timestamptz` | UQ `(provider, provider_tenant_key)`。`credential_ref` 指向密钥管理配置。连接状态 `ACTIVE` ／ `PAUSED`。 |
| `source_scope` | `id`、`connection_id uuid`、`space_id uuid`、`parent_id uuid?`、`selector jsonb`、`history_from timestamptz`、`history_to timestamptz?`、`authorization_ref text`、`authorization_expires_at timestamptz?`、`acl_max_age_seconds integer?`、`cursor jsonb?`、`state text`、`last_success_at timestamptz?` | UQ `(connection_id, id)`。FK 到连接、空间和同空间目标目录。状态 `ACTIVE` ／ `PAUSED` ／ `REVOKED`。索引 `(connection_id, state)`。选择器保存获准范围，`MINUTES` 可附 `meetingLinks` 以关联已核对的场次和时窗。 |
| `source_user_link` | `id`、`connection_id uuid`、`external_user_key text`、`user_id uuid?`、`state text`、`verification_ref text?`、`verified_by uuid?`、`verified_at timestamptz?` | UQ `(connection_id, external_user_key)`。状态 `PENDING` ／ `VERIFIED` ／ `REVOKED`。`VERIFIED` 需要员工、核验依据和核验时间。索引 `(user_id, state)`。 |
| `source_object` | `id`、`connection_id uuid`、`scope_id uuid`、`kind text`、`external_key text`、`source_url text?`、`source_state text`、`first_seen_at timestamptz`、`last_seen_at timestamptz`、`source_updated_at timestamptz?` | UQ `(connection_id, kind, external_key)`。复合 FK `(connection_id, scope_id) → source_scope (connection_id, id)`。状态 `ACTIVE` ／ `RECALLED` ／ `REMOVED` ／ `REVOKED`。同一来源对象跨范围重叠时显式核对归属和授权。 |
| `kb_conversation` | `id`、`connection_id uuid`、`external_conversation_id text`、`kind text` | UQ `(connection_id, external_conversation_id)`。`kind` 区分来源会话类型。 |
| `kb_message` | `source_object_id uuid`、`conversation_id uuid`、`external_message_id text`、`sender_external_key text`、`sent_at timestamptz` | `source_object_id` 为 PK 及来源对象 FK，UQ `(conversation_id, external_message_id)`，索引 `(conversation_id, sent_at, source_object_id)`。多个授权发布件可追到同一条消息。 |
| `kb_meeting` | `id`、`connection_id uuid`、`external_meeting_key text`、`subject text`、`organizer_external_key text?`、`started_at timestamptz`、`ended_at timestamptz?` | UQ `(connection_id, external_meeting_key)`。录制、逐字稿、纪要和附件通过 `kb_item.meeting_id` 关联。 |
| `kb_transcript_segment` | `version_id uuid`、`segment_no integer`、`start_ms bigint`、`end_ms bigint`、`speaker_external_key text?`、`body_text text` | PK `(version_id, segment_no)`。FK 到逐字稿版本，`0 <= start_ms <= end_ms`。 |
| `ingest_run` | `id`、`scope_id uuid`、`kind text`、`state text`、`window_start timestamptz?`、`window_end timestamptz?`、`cursor_before jsonb?`、`cursor_after jsonb?`、`attempt_count integer`、`lease_until timestamptz?`、`lease_revision bigint`、`requested_by uuid?`、`started_at timestamptz?`、`finished_at timestamptz?`、`trace_id text`、`error_code text?` | FK 到采集范围。一条范围最多一个执行中的任务。`kind = BACKFILL / INCREMENTAL / IMPORT`，`state = QUEUED / RUNNING / COMPLETED / NEEDS_ATTENTION / FAILED`。索引 `(scope_id, state, started_at)`。 |
| `ingest_item` | `id`、`run_id uuid`、`source_object_id uuid?`、`discovered_key text`、`artifact_kind text`、`source_revision_key text?`、`acquisition_mode text`、`state text`、`item_id uuid?`、`version_id uuid?`、`attempt_count integer`、`next_retry_at timestamptz?`、`error_code text?`、`error_detail text?`、`provider_request_id text?`、`updated_at timestamptz` | UQ `(run_id, discovered_key, artifact_kind)`。索引 `(run_id, state)`、`(state, next_retry_at)`。`acquisition_mode = API / AUTHORIZED_EXPORT`。一次会议的各项产物独立登记结果。 |

`provider` 值为 `DINGTALK`、`WECOM`、`FEISHU`、`DINGTALK_MEETING`、`TENCENT_MEETING`、`FEISHU_MEETING`。会议使用源平台可稳定追踪的场次 ID，重复会议中的不同场次各自归档。导入清单包含获授权的源 ID、产物类型和目标目录。缺少源 ID 时，用受控的源定位记录明确身份并标记待核对。

### 3.4 上传、异步处理和审计

| 表 | 字段 | 主键、外键和索引 |
|---|---|---|
| `upload_session` | `id`、`user_id uuid`、`space_id uuid`、`parent_id uuid?`、`target_item_id uuid?`、`expected_version_id uuid?`、`file_name text`、`declared_content_type text`、`declared_size_bytes bigint`、`declared_sha256 text`、`staging_key text`、`multipart_id text?`、`import_item_id uuid?`、`state text`、`expires_at timestamptz`、`result_version_id uuid?`、`trace_id text`、`error_code text?` | UQ `staging_key`，索引 `(state, expires_at)`。目标版本归属校验同资料。状态 `CREATED` ／ `VERIFYING` ／ `COMPLETED` ／ `FAILED` ／ `EXPIRED`。 |
| `api_idempotency` | `user_id uuid`、`operation text`、`request_key text`、`request_digest text`、`result_ref text?`、`status_code integer?`、`expires_at timestamptz` | PK `(user_id, operation, request_key)`。同键校验请求摘要。 |
| `outbox_event` | `id`、`event_type text`、`aggregate_id uuid`、`dedupe_key text`、`payload jsonb`、`state text`、`attempt_count integer`、`next_run_at timestamptz`、`lease_until timestamptz?`、`lease_revision bigint`、`trace_id text?`、`created_at timestamptz`、`error_code text?` | UQ `dedupe_key`。索引 `(state, next_run_at)` 与运行中租约索引 `(lease_until)`。状态 `QUEUED` ／ `RUNNING` ／ `COMPLETED` ／ `FAILED`。新任务写入请求追踪号，无追踪号的旧行在领取时绑定任务 ID。 |
| `audit_event` | `id`、`actor_user_id uuid?`、`actor_kind text`、`space_id uuid?`、`resource_id uuid?`、`version_id uuid?`、`action text`、`result text`、`reason_code text?`、`trace_id text`、`created_at timestamptz`、`details jsonb?` | 索引 `(space_id, created_at, id)`、`(resource_id, created_at)`、`trace_id`。追加写。清理内容后保留审计所需的最小标识。 |

### 3.5 约束与事务

- `kb_item(space_id, parent_id)` 以复合外键引用 `kb_item(space_id, id)`。后端在目录写事务确认父节点为目录并防止循环。同级有效文件夹用 `(space_id, parent_id, name_key)` 唯一约束，根目录空值参与查重。`name_key` 使用 Unicode NFC、去首尾空白和大小写归一。
- 当前版本和版本级授权通过复合外键约束到同一资料。新增版本锁定资料行，验证 `expected_version_id`，然后分配 `version_no`。版本、当前指针和重建索引事件同事务提交。
- `SOURCE` 权限快照更新须同事务写入授权行、校验时间和状态。授权人员映射须属于该来源连接，快照有效期受接入范围的最大时效约束。来源范围撤销、授权过期或身份映射撤销后，读路径查当前状态。资料或权限状态变化与对应审计和异步清理事件同事务提交。
- 队列任务可重取，来源内容按稳定对象 ID 和修订标识幂等写入。按平台的顺序号或修订顺序更新当前版本，顺序不明时复查源端当前状态。平台没有修订标识时，对规范化正文、附件指纹和可用的源变更信息计算摘要。聊天编辑新增版本。撤回时更新来源消息状态，关联附件和发布件据此收回。重放旧事件时以当前来源状态为准。
- 数据库备份与 OSS 保留策略一起评审。到期且无保留锁时清理下架资料的敏感标题、正文、索引和预览，保留审计所需的最小标识及来源关系。释放版本的文件引用后，确认其他版本及预览引用均已释放，再清理对象并记录结果。

```sql
ALTER TABLE kb_item
  ADD CONSTRAINT kb_item_parent_fk
    FOREIGN KEY (space_id, parent_id) REFERENCES kb_item (space_id, id),
  ADD CONSTRAINT kb_item_current_version_fk
    FOREIGN KEY (id, current_version_id) REFERENCES kb_version (item_id, id);

ALTER TABLE kb_item_grant
  ADD CONSTRAINT kb_item_grant_subject_check
    CHECK (num_nonnulls(user_id, unit_id, source_user_link_id) = 1),
  ADD CONSTRAINT kb_item_grant_version_fk
    FOREIGN KEY (item_id, version_id) REFERENCES kb_version (item_id, id);

CREATE UNIQUE INDEX kb_folder_name_unique
  ON kb_item (space_id, parent_id, name_key) NULLS NOT DISTINCT
  WHERE kind = 'FOLDER' AND state IN ('PENDING', 'ACTIVE');

CREATE UNIQUE INDEX kb_source_version_unique
  ON kb_version (item_id, source_revision_key)
  WHERE source_revision_key IS NOT NULL;

CREATE UNIQUE INDEX ingest_running_scope_unique
  ON ingest_run (scope_id)
  WHERE state = 'RUNNING';
```

## 4. 关键处理链路

### 4.1 采集和发布

1. 按已授权范围拉取页面或接收平台事件，记录任务编号和来源请求编号。同步任务先校验范围与有效期，并登记预期对象及产物。
2. 下载原件或读取授权正文。文件进私有暂存区，校验长度、格式和 SHA-256 后写入后端控制的最终对象键。关系数据库记录版本、来源及任务结果。异步任务生成预览和索引。
3. 产物状态为 `PENDING`、`WAITING_SOURCE`、`STORED`、`NOT_GENERATED`、`BLOCKED` 或 `FAILED`。`STORED` 需要正文事务已提交或原件已核验入 OSS，并且对应版本可回查。平台未生成纪要、缺少下载授权、历史不可回补和同步故障都保留明确记录。获准人工导入走同一校验链路。
4. 每页对象状态持久化后提交同步游标。已发现的失败、阻塞和等待产物必须有独立补偿或复查记录，再推进游标。失败重试携带原追踪号和对象键，达到上限保留错误与人工重试入口。重试只更新目标产物，增量任务维护来源范围的游标。
5. 发布时校验保存的范围、资料授权和版本。读取条件满足后开放列表与搜索。源撤权先更新数据库可见性，再异步清理索引和预览。每次请求使用当前授权状态，及时排除旧索引命中。

### 4.2 上传、预览、下载和撤权

- 网页从上传会话获取短时签名，向专用暂存对象直传。大文件走 OSS 分片上传。完成接口创建校验任务，后端在重新确认写权限后将校验通过的字节固化到独立最终对象。发布事务再次校验权限、版本和最终对象的摘要。会话到期 10 分钟后，后台对未完成及已终结的上传排队清理暂存件和残留分片。执行时复核校验任务状态、存储桶、暂存键及引用。 [OSS 预签名上传](https://help.aliyun.com/zh/oss/user-guide/upload-files-using-presigned-urls)
- 发起上传前，同源 Web Worker 按最多 4 MiB 分块计算整份文件的 SHA-256。返回同一个标准文件指纹供会话匹配、上传申请和后端校验使用。页面显示进度及计算失败的错误码。
- 网页在当前标签页按员工、目标位置和文件 SHA-256 保存分片回执。分片 PUT 遇到网络错误、HTTP 408、429 或 5xx 时，只对当前分片重新取签，最多尝试三次。刷新后重选同一文件，先读取服务器会话状态，再用成功的 `ETag` 回执续传或查询最终校验结果。无成功回执的分片重新上传。按编号覆盖同一待合并分片是 OSS 的既有行为。 [OSS UploadPart](https://www.alibabacloud.com/help/en/oss/developer-reference/uploadpart)
- PDF、图片和浏览器支持的音视频走授权的预览流。常用 Office 文档转换为 PDF，音视频按格式生成可播放版本。转换失败或格式无预览能力时，页面显示具体状态。原件下载按当前授权提供。
- 网页预览和下载都经过文件网关。音视频和大文件用 HTTP Range，网关每次按资源与版本判权。Agent 引用回到需登录的知识库地址。管理下架、来源撤权和组织变更提交后，旧地址的下一次请求也按新状态处理。
- 一期搜索用数据库全文索引，统一中文分词、标题和正文索引，语料来自已存版本。搜索根据权限在排序分页前限制候选集合，正文摘录发出前再次检查。引用包含资料 ID、版本 ID 和可用的页码、消息定位或会议时间。 [PostgreSQL 全文索引](https://www.postgresql.org/docs/current/textsearch-indexes.html)

### 4.3 可观测性与恢复

- 日志通过 `trace_id` 关联用户请求或同步任务、连接器调用、原件校验、事务提交、预览与索引。关键字段包括 `actor_id`、`scope_id`、`run_id`、`item_id`、`version_id`、来源请求号、处理阶段、耗时和结果码。日志保留排障所需标识，正文、访问凭据和临时签名由独立的受控路径处理。
- 管理页展示每路最后成功时间、当前游标、预期和归档数量、等待或阻塞的产物、重试次数和失败原因。组织同步超时、来源授权失效、持续采集失败、待处理积压和 OSS 校验失败均能告警。
- 事务提交失败时保留关联暂存状态供重试。最终对象只读对账按 OSS 分页读取 `final/`，默认筛查满 24 小时的对象，与 PostgreSQL 的桶名和对象键对照。未登记对象记录追踪号与对象键供人工核对。任务租约到期后可复跑，提交结果和游标时检查租约修订号。预览与索引可从仍获授权的已归档版本重建。
- Outbox 处理器的数据库写入与完成状态同事务提交。提交时先锁定事件行，再用数据库当前时间检查租约是否到期。明确可重试的失败按保留的追踪号与错误码安排下次运行，超过次数后进入 `FAILED`。
- 本地钉钉夹具支持目录增量写入、全量对账、快照超时及离职会话撤销。宋城试点依后端接口约定校验身份失效和权限变更，联调记录从上游变更到知识库拒绝旧访问的实际时间以及错误追踪号。来源策略的最大时效在授权清单中逐路配置。

## 5. 核心接口契约

Web 使用知识库会话，写请求校验跨站请求保护凭据。MCP 使用面向知识库的逐用户访问令牌。服务端获取组织、员工和空间权限。资源端点接受业务 ID，按当前授权解析空间、目录和文件对象。

`/api/v1` 的 JSON 成功响应采用 `{"data": ...,"traceId": "..."}`，失败响应采用 `{"error":{"code":"...","message":"..."},"traceId":"..."}`。登录跳转、OAuth 和文件流使用各自的协议响应。列表返回 `items` 和 `nextCursor`。需写入的业务接口接收 `Idempotency-Key`，同一键和同一请求经当前权限校验后返回原结果，同键异参返回 `409 IDEMPOTENCY_CONFLICT`。修改资料策略、下架和恢复携带 `If-Match`，值是读取时返回的资源修订号。

### 5.1 登录与权限配置

**宋城后端接口待联调。** 需要宋城提供测试环境地址、鉴权方式、成功与失败响应、稳定员工标识及其作用范围、权限返回粒度、权限变更与会话失效机制。知识库侧按响应接入，并以默认拒绝验证失效、不明权限和跨景区场景。

下表记录当前本地夹具和知识库业务端点。钉钉 OAuth 与空间绑定端点是本地回归入口，试点入口和权限字段依据正式接口确认。

| 方法与路径 | 请求和返回 | 判定 |
|---|---|---|
| `GET /auth/dingtalk/login`、`GET /auth/dingtalk/callback` | 启动授权，`state` 绑定浏览器，授权码摘要按应用唯一。签发 Web 会话后跳至允许的 `/api/v1/session` 或 `/kb`。 | 校验宋城组织、在职状态和组织快照，失败有可追踪原因。 |
| `GET /oauth/authorize`、`POST /oauth/token`、`POST /oauth/revoke`、`GET /oauth/userinfo` | 为预登记的 WorkBuddy 机密客户端提供员工同意、授权码换令牌、续期轮换、撤销及身份回查。授权码绑定客户端、回调地址、用户和 `/mcp` 资源，短时有效。 | 使用钉钉登录身份，默认要求 S256 PKCE，令牌按 `knowledge.read` 和配置的 `/mcp` 资源签发。 |
| `GET /api/v1/me` | 返回 `userId`、`displayName`、会话 `scopes`、`systemAdmin` 与可进入的 `spaces`。空间含 `id`、`code`、`name`、`kind` 和最高有效 `role`。 | 当前有效会话和组织快照。 |
| `GET /api/v1/session` | 返回 `userId`、`displayName`、`expiresAt`、`csrfToken`、`departmentIds`、`roleAssignments`。角色条目包含 `roleId` 和 `managementDepartmentIds`。 | 当前有效 Web 会话及最新已提交组织快照。空间角色由 `/api/v1/me` 返回。 |
| `POST /api/v1/session/logout` | 撤销当前 Web 会话并清除会话 Cookie，返回 `204`。 | 当前有效 Web 会话及 `X-CSRF-Token`。 |
| `PUT /api/v1/admin/spaces/{spaceId}/roles` | 创建或更新单条空间绑定，字段为 `subjectType`（`USER`、`DEPARTMENT`、`ROLE`）、`subjectId`（本地 UUID）、`includeDescendants`、`role`。返回绑定 `id` 和已生效配置。 | `SYSTEM_ADMIN`、`X-CSRF-Token` 和 `Idempotency-Key`。校验同企业主体与类型，只有部门支持下级继承。记录 `SPACE_ROLE_SET` 审计。 |
| `DELETE /api/v1/admin/spaces/{spaceId}/roles/{bindingId}` | 撤销指定空间内的绑定，返回 `id` 和 `deleted`。 | `SYSTEM_ADMIN`、`X-CSRF-Token` 和 `Idempotency-Key`。记录 `SPACE_ROLE_REVOKE` 审计。 |
| `PUT /api/v1/items/{itemId}/policy` | 用 `If-Match` 提供当前修订号，提交 `mode`、`authorizationRef`、`agentAllowed` 和 `grants[]`。每条含 `subjectType`、本地 `subjectId`、`action`、可选 `versionId` 和 `includeDescendants`。返回资料 ID 和新修订号。 | 当前空间管理员，校验所涉已发布版本的预览权限、请求的下载权限，以及发布或启用 Agent 的依据。源端 `SOURCE` 访问快照由采集流程维护。 |

绑定写入、操作审计和幂等结果在同一事务提交。`api_idempotency.result_ref` 保存成功审计的追踪号，同员工、操作和键的结果在 24 小时内可重放。重放先验证当前会话、系统配置权和目标空间。

### 5.2 目录、文件与搜索

| 方法与路径 | 请求和返回 | 判定 |
|---|---|---|
| `GET /api/v1/spaces` | 返回当前员工可进入的空间 `id`、`code`、`name`、`role`。 | 有效员工及空间角色。 |
| `GET /api/v1/spaces/{spaceId}/items` | `parentId` 省略或为空时列根目录，支持 `cursor` 和 `limit`。默认 50 条，范围 1 到 100。返回授权子项的 `id`、`kind`、`title`、`defaultVersionId`、`revision` 及可用动作。 | 对路径和各子项校验 `VIEW`。先按授权过滤，再按名称键和 ID 分页。游标绑定员工、空间和父目录。 |
| `POST /api/v1/spaces/{spaceId}/folders` | `{parentId,title}`，创建后返回 `201` 和目录 `id`、`revision`。 | 需编辑或空间管理员角色、目录写权限、`X-CSRF-Token` 和 `Idempotency-Key`。同级名称冲突返回 `409 FOLDER_NAME_CONFLICT`。 |
| `GET /api/v1/items/{itemId}`、`GET /api/v1/items/{itemId}/versions` | 返回资料元数据和可默认打开的 `defaultVersionId`，或返回授权历史版本及版本号、格式、字节数、时间和可用动作。 | `VIEW`，按版本逐项校验。 |
| `GET /api/v1/items/{itemId}/versions/{versionId}` | 返回指定版本的编号、`contentType`、`sizeBytes`、时间和可用动作。 | 校验版本归属、已发布状态及 `VIEW`。 |
| `POST /api/v1/uploads` | `spaceId`、`parentId`、`fileName`、`contentType`、`sizeBytes`、`sha256`。追加版本传 `targetItemId` 和 `expectedVersionId`。来源导入传 `importItemId`。返回 `201`、`uploadId`、`mode`、`expiresAt` 及直传参数。 | 对创建、追加或导入执行相应权限检查，固定目标与文件声明。 |
| `POST /api/v1/uploads/{uploadId}/parts` | 提交 `partNumbers`，返回对应分片的短时上传 URL 和必需请求头。 | 当前会话发起人，上传会话有效且为分片模式。 |
| `POST /api/v1/uploads/{uploadId}/complete` | 分片模式提交 `parts[{partNumber,eTag}]`，单文件模式提交空对象。返回 `202` 并开始校验。 | 对会话和目标再次判权，后台任务提交前再检查权限和当前版本。 |
| `GET /api/v1/uploads/{uploadId}` | 返回处理状态、失败原因或成功的 `itemId`、`versionId`、`revision`。 | 发起人且在当前授权范围内。 |
| `GET /api/v1/items/{itemId}/versions/{versionId}/preview` | 返回 `READY` 时的格式和文件网关路径，生成中返回 `202`。预览失败或不支持时返回具体状态及错误码。 | `PREVIEW`，校验版本归属。 |
| `GET /api/v1/items/{itemId}/versions/{versionId}/preview-assets/{previewId}` | 返回预览文件或允许内联的原格式内容。音视频支持 `206 Partial Content`。 | 每次请求校验 `PREVIEW`，并核对预览和版本关联。 |
| `GET /api/v1/items/{itemId}/versions/{versionId}/download` | 下载原件。数据库中的文字产物按可用格式导出为 UTF-8 文本或 JSON。返回 `Content-Disposition`、`Content-Type`、长度及按需的 Range 响应。 | 每次请求校验 `DOWNLOAD`。 |
| `POST /api/v1/search` | 请求 `q`、可选 `spaceIds`、`kinds`、`from`、`to`、`cursor`、`limit`。日期按源内容时间过滤，手工件使用版本时间。返回授权结果、出处和可用摘录。 | 标题需 `VIEW`，正文检索和摘录需 `PREVIEW`，Agent 请求需 `AGENT_READ`。筛选、排序和分页都基于已授权集合。 |
| `GET /api/v1/items/{itemId}/versions/{versionId}/excerpts/{ordinal}` | 返回指定版本、索引段号及该段正文，附可用 PDF 页码或会议时间。浏览器引用用 `/kb/items/{itemId}?versionId=…&ordinal=…`。 | 每次校验 `PREVIEW`、版本归属和段号。 |

搜索请求与结果示例

```json
{
  "q": "演出调整",
  "spaceIds": ["2fe06b2c-5895-4440-a837-fedae7f02bd2"],
  "kinds": ["DOCUMENT", "MEETING_MINUTES"],
  "limit": 20
}
```

```json
{
  "data": {
    "items": [
      {
        "itemId": "367e8ae1-d5ba-4dfa-8df2-cd88a5b9da82",
        "versionId": "1e445e6a-c84e-433b-a0a6-4b173674d02b",
        "title": "演出调整会议纪要",
        "kind": "MEETING_MINUTES",
        "provider": "TENCENT_MEETING",
        "snippet": "当日场次调整以发布的运营通知为准。",
        "citation": {
          "path": "/kb/items/367e8ae1-d5ba-4dfa-8df2-cd88a5b9da82?versionId=1e445e6a-c84e-433b-a0a6-4b173674d02b",
          "startMs": 452000
        }
      }
    ],
    "nextCursor": null
  },
  "traceId": "a45c53b20fd64b519903f3bba560b635"
}
```

### 5.3 接入运维与管理员操作

| 方法与路径 | 请求和返回 | 判定 |
|---|---|---|
| `GET /api/v1/admin/spaces/{spaceId}/items` | 按 `state`、来源或 ID 查询待发布、下架和处理中的条目。 | 本空间管理员。按读权限返回资料字段。 |
| `POST /api/v1/items/{itemId}/trash`、`POST /api/v1/items/{itemId}/restore` | 请求含 `reason`，使用资源修订号，返回更新后状态。非空目录下架返回 `409 FOLDER_NOT_EMPTY`。恢复检查保留状态、父目录和现行权限。 | 本空间管理员。写审计，按现行权限恢复至 `ACTIVE` 或 `PENDING`。 |
| `POST /api/v1/items/{itemId}/publications` | 传 `versionId`、`targetSpaceId`、`targetParentId`、`authorizationRef` 和目标受众权限。返回目标资料及版本 ID。新目标返回 `201`。 | 校验来源版本查用权、获准发布的受众和操作，以及目标空间管理权限。源版本和目标空间用于幂等核对。 |
| `POST /api/v1/items/{itemId}/versions/{versionId}/release` | 传 `authorizationRef` 和目标受众权限，携带 `If-Match` 与 `Idempotency-Key`。返回发布版本和资料修订号。 | 本空间管理员须可以预览手工件当前版本。发布时明确授予新版本权限，原有受众继续使用获准的旧版本。 |
| `GET /api/v1/admin/sources`、`POST /api/v1/admin/sources`、`PUT /api/v1/admin/sources/{connectionId}` | 获取连接、授权范围和健康状态，维护平台组织、凭据引用和状态。 | 配置需 `SYSTEM_ADMIN`，空间管理员只可读取管理空间内的状态。 |
| `POST /api/v1/admin/sources/{connectionId}/scopes` | 登记 `spaceId`、`parentId`、`selector`、`historicalWindow`、`authorizationRef` 和来源权限最大时效。 | `SYSTEM_ADMIN`，记录变更与授权范围。 |
| `PUT /api/v1/admin/scopes/{scopeId}` | 更新 `state`、授权依据、授权有效期和策略时效。`REVOKED` 生效时关联内容暂停。 | `SYSTEM_ADMIN`，记录变更前后状态与原因。 |
| `PUT /api/v1/admin/sources/{connectionId}/user-links` | 用 `externalUserKey` 和 `state` 登记或撤销映射。`VERIFIED` 需 `userId`、`verificationRef`，`REVOKED` 保留已登记核验信息。 | `SYSTEM_ADMIN`，校验连接及同企业有效员工。改绑须先撤销原映射，重新核验时清除旧源授权行并等待来源采集重新授予。 |
| `POST /api/v1/admin/scopes/{scopeId}/runs` | `{kind,from,to}`，回补或增量任务，返回 `202` 与 `runId`。 | `SYSTEM_ADMIN`。拒绝超出授权范围的任务。 |
| `POST /api/v1/admin/scopes/{scopeId}/imports` | 登记获授权的来源清单，单项含来源 ID 或核验定位、产物类型、源修订及归档依据。返回 `runId`、各项的 `importItemId`。 | 本空间管理员。按项关联上传和核验。 |
| `PUT /api/v1/items/{itemId}/source-acl` | 携带 `If-Match`，提交 `authorizationRef`、`checkedAt`、`validUntil`、`agentAllowed` 和逐版本的来源员工映射及动作。可提交空版本集合以收回查用。 | 本空间管理员。仅就当前活跃范围内已归档版本、已核验的来源身份和有效时段生效。 |
| `GET /api/v1/admin/runs` | 以 `spaceId`、`cursor` 和 `limit` 查询运行列表，包含平台、窗口、状态和追踪号。 | 系统管理员、空间管理员。后者仅查看管理空间。 |
| `GET /api/v1/admin/runs/{runId}`、`GET /api/v1/admin/runs/{runId}/items` | 返回游标、数量、产物状态、获取方式、失败原因和追踪号。 | 目标空间管理员或 `SYSTEM_ADMIN`。 |
| `POST /api/v1/admin/runs/{runId}/retry` | 提交待重试产物 ID，返回 `202`。 | `SYSTEM_ADMIN`。复用原对象键、失败记录与授权检测。 |
| `GET /api/v1/admin/spaces/{spaceId}/audit` | 按类型、日期、资源 ID 查询操作和错误原因，游标分页。 | 本空间管理员，相关内容字段按资料权限返回。 |

`selector` 包含 `kind` 与明确的 `ids` 数组。协作来源按 `CONVERSATION` 或 `DOCUMENT_FOLDER` 登记。会议按 `MEETING`、`MEETING_HOST` 或对应平台的 `MINUTES` 登记。凭据引用使用 `env:` 或 `vault:`，空间管理员只能看到所属空间的状态。每次有效配置变更增加修订号，供归档提交复核。撤销后重新启用须登记新的授权依据及重新获取资料权限。

| HTTP | 业务码 | 客户端行为 |
|---|---|---|
| 400 | `INVALID_ARGUMENT` | 修正缺失、格式或不受支持的值。 |
| 401 | `LOGIN_REQUIRED` ／ `SESSION_EXPIRED` | 重新登录或授权。 |
| 403 | `ACTION_FORBIDDEN` | 当前资料可见，但操作无授权。 |
| 404 | `RESOURCE_NOT_FOUND` | 资源不存在、其他景区的受限资料或已下架资料均按此响应，收敛信息泄露。 |
| 409 | `VERSION_CONFLICT` ／ `REVISION_CONFLICT` ／ `FOLDER_NAME_CONFLICT` ／ `FOLDER_NOT_EMPTY` ／ `IDEMPOTENCY_CONFLICT` ／ `SOURCE_LINK_CONFLICT` | 刷新当前状态或修正冲突的请求后重试。 |
| 422 | `FILE_VALIDATION_FAILED` ／ `SOURCE_AUTHORIZATION_REQUIRED` | 展示明确原因并保留追踪号，修正文件或来源授权。 |
| 429 | `RATE_LIMITED` | 按响应 `Retry-After` 处理，后台记录重试计划。 |
| 502 | `DINGTALK_UPSTREAM_ERROR` | 钉钉授权交互失败，显示追踪号，重新发起授权。 |
| 503 | `AUTHORIZATION_UNAVAILABLE` ／ `SOURCE_UNAVAILABLE` | 判权服务或来源不可用，显示追踪号。 |

异步处理在接受时返回 `202`，最终失败写入任务或上传会话。读取 `FAILED` 会返回明确的错误码和追踪号。同步游标异常、授权不足、文件校验失败和转码失败各用独立原因码。

### 5.4 MCP 工具

| 工具 | 参数与结果 | 访问控制 |
|---|---|---|
| `search_knowledge` | `query`、可选 `space_ids`、`kinds` 和时间范围。返回有限条授权摘录和引用。 | `AGENT_READ`，复用搜索查询与当前员工身份。 |
| `get_knowledge_excerpt` | `item_id`、可选 `version_id` 和 `locator`。返回限定长度的正文片段和出处。 | `AGENT_READ`，逐版校验。 |
| `open_knowledge_page` | `item_id` 或 `space_id`、可选 `parent_id` 和 `action`。返回宋城网页入口。 | 先检查目标操作权限。网页对打开、上传、下载或管理操作再判权。 |

三种工具由知识库同一授权服务处理。Agent 的正文输入限于获准发送至宿主的摘录，引用使用知识库地址。大文件与管理操作由带登录态的网页承接。

使用 `/mcp` 的 Streamable HTTP JSON 响应。保护资源与授权服务元数据分别位于 `/.well-known/oauth-protected-resource/mcp` 和 `/.well-known/oauth-authorization-server`。资源请求使用 `Authorization: Bearer`，验证本服务受众、作用域、时效和在职状态。 [MCP 授权](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) · [MCP 传输](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

## 6. 六路接入验收

### 6.1 公共验收门槛

1. 每路交付授权记录、来源组织、采集方式、历史窗口和预期产物清单。对清单逐项核对来源 ID 和时间。可导出的原件能从知识库独立预览或下载，归档文件字节数和 SHA-256 与授权导出样本一致。
2. 三个协作来源各准备一次已授权历史回补和一次增量样本，至少覆盖文字消息、附件和一份文档。用同一资料验证变更追加版本。来源支持撤回或撤权时验证闭环，相关接口能力和实际延迟纳入记录。
3. 三个会议来源各准备至少一场已生成录制且已有源纪要的会议，逐项验收原件和纪要。源逐字稿存在且获授权时验证时间戳与片段关联。会议编号、复用的会议号或同名会议要按实际场次归档。
4. 用两个景区账号和集团授权账号验收可见差异。再用来源内未授权的同景区账号尝试从目录、搜索、Agent、预览和下载入口访问。同一来源数据重跑后，条目和修订数保持一致。
5. 授权清单中应交付的可导出资料全部转存后通过。`NOT_GENERATED`、`BLOCKED`、`FAILED` 和等待产物计入待核对结果。若验收要求的产物缺失，对应分路保持待通过，记录来源、对象、缺失原因、责任人与计划。

### 6.2 分路样本与通过条件

| 编号与来源 | 接入入口和授权样本 | 必须通过的核对 |
|---|---|---|
| **SRC-01 钉钉** | 宋城批准的群与钉盘或云文档目录。实测开放能力、授权方式和历史窗口。 [钉钉会话工具](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/blob/main/skills/mono/references/products/chat.md) · [钉钉开放平台](https://open.dingtalk.com/group) | 群消息保留发送人、时间、会话和消息 ID，附文件可从私有 OSS 下载。同一文档两个获授权修订落成两个版本。当前版本和原来源可追溯。 |
| **SRC-02 企业微信** | 开通会话内容存档的成员和授权会话，加微盘或在线文档批准目录。外部会话样本须包含对应的存档许可依据。 [企业微信会话存档](https://device.report/m/95dd03774973e5109b910c9e92f59afc960702c66edc871e594c6c4e1f39caa0.pdf) · [企业微信微盘接入](https://hiflow.tencent.com/document/applications/qywechat-microdisk/) | 按来源序列重跑，核对无丢消息和重复版本。归档文字、媒体和授权文档快照。未授权成员或未获许可的会话无法进入该采集范围。 |
| **SRC-03 飞书** | 获准的企业应用、会话和文档空间。核对应用权限及会话、文档本身的可访问范围。 [飞书会话历史](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list) · [飞书云文档](https://open.feishu.cn/document/server-docs/docs/docs-overview?lang=zh-CN) | 核对历史消息、增量消息、附件与云文档导出文件。记录云文档修订和格式。针对同景区受限文档，员工和 Agent 均按文档权限判定。 |
| **SRC-04 钉钉会议** | 宋城组织授权的 AI 听记及一场已录制、已生成纪要的会议。 [钉钉 AI 听记](https://n.dingtalk.com/dingding/fm-guide-page/minutes-connect-guide.html) | 归档原录音或录像和源纪要。源逐字稿按时间定位。原件和纪要挂在同一场会议下，并分别验收访问范围。 |
| **SRC-05 腾讯会议** | 企业开放接口先验证云录制和转写。对智能纪要单独用宋城实际企业授权验证接口，或由授权人导出并登记回传。 [腾讯会议录制接口](https://meeting.tencent.com/support/topic/550/) · [腾讯会议开放平台](https://meeting.tencent.com/open-api/) | 原件实际落到 OSS，源纪要单独落库并保留来源。同一场会议先收到录制、稍后获得纪要时保留处理状态，最终两项可独立对账。 |
| **SRC-06 飞书会议** | 获取授权会议与关联妙记，确认录制媒体、逐字稿和纪要的读取权限。 [飞书妙记产物说明](https://github.com/larksuite/cli/blob/main/skills/lark-meeting/scenes/query-minutes-and-artifacts.md) | 用场次和妙记标识核对原件、逐字稿和纪要的对应关系。原件从知识库可播放或下载。允许员工查看已发布纪要时，受限录制仍按其权限处理。 |

### 6.3 横向系统验收

| 编号 | 场景与通过条件 |
|---|---|
| **AC-01 登录与空间** | 景区 A 与景区 B 登录后看到不同空间。总部账号看到集团共享和已被分配的景区空间。兼岗员工的多个已授权空间均可进入。系统配置管理员按配置权限操作。 |
| **AC-02 资料与版本** | 同景区受限资料的标题、附件名、历史版本和 Agent 结果受同一资料权限约束。仅有标题权限的员工检索正文特有词时，正文命中、排序和结果数均不受受限正文影响。命中单版本授权的员工只可查用该版本。预览和下载分别验证。 |
| **AC-03 文件管理** | 在已授权目录创建文件夹、上传文件、追加第二版、预览当前版和授权历史版，并下载校验 SHA-256。两个上传会话尝试覆盖同一基准版本时，一个提交成功，另一个收到 `VERSION_CONFLICT`。管理员下架和恢复各有审计。 |
| **AC-04 撤权与关闭** | 用宋城后端样本分别触发调岗、离职或权限撤销，并独立验来源撤权和管理员下架。权限变化生效后用旧页面地址、旧版本引用、Range 请求和旧搜索候选重试。失效的授权显式拒绝。 |
| **AC-05 同步故障** | 模拟下载中断、存储校验失败、事务提交失败、重复事件和纪要延迟。管理页能够定位到产物和阶段，失败重试后最终版本去重，游标后续覆盖完整。 |
| **AC-06 Agent 可用性** | 两个员工用相同问题得到各自获准的引用。引用能定位版本和可用的页码或会议时间。员工从插件打开资料并完成网页上传、下载及预览。 |
| **AC-07 本地留存** | 用已授权样本更换或让来源临时文件链接过期，知识库仍可用自身文件副本提供已授权的预览和下载。后台可按来源对象 ID 和文件指纹对账。 |

## 7. 实施拆分与依赖

| 工作包 | 可直接拆出的任务 | 前置依赖 | 完成依据 |
|---|---|---|---|
| **KB-01 来源和权限样本** | 收集宋城登录、身份和权限接口契约及试点样本。并行准备六路租户、授权与采集窗口，验证 WorkBuddy 连接器。 | 宋城后端接口、业务授权样本和测试账号 | 两景区权限样本，以及六路自动、授权导出和阻塞项。 |
| **KB-02 身份与判权** | 接入宋城登录、人员身份和权限接口。实施知识库请求判权、资料和版本规则及审计。 | 登录、身份和权限待宋城后端接口联调。资料策略可使用本地夹具推进。 | AC-01、AC-02、AC-04 的权限校验。 |
| **KB-03 表结构与后台基础** | 建 PostgreSQL 迁移，配置私有 OSS、队列和审计。实现事务、版本约束、对象校验、幂等和失败追踪。 | 部署环境与存储配置 | 核心约束通过迁移验证，失败任务和文件引用可对账。 |
| **KB-04 文件与目录** | 目录页面和接口、直传、分片、版本列表、文件网关、预览、下架、恢复和清理。 | KB-02、KB-03 | AC-03、AC-04、AC-07。 |
| **KB-05 检索与 Agent** | 中文索引、授权检索、引用落点、WorkBuddy OAuth、MCP 工具与文件操作入口。 | KB-02、KB-03，联调依赖 KB-04 | AC-02、AC-06。 |
| **KB-06 采集与导入公共流程** | 授权范围配置、分页游标、增量事件、文件与正文处理、任务页和手工授权导入。 | KB-03，权限联调依赖 KB-02 | AC-05、AC-07，归档范围和结果可对账。 |
| **KB-07 钉钉接入** | 群消息、附件、钉盘及云文档适配与样本对账。 | KB-01、KB-06 | SRC-01。 |
| **KB-08 企业微信接入** | 会话存档 SDK 与媒体、微盘或在线文档导出适配。 | KB-01、KB-06 | SRC-02。 |
| **KB-09 飞书接入** | 会话消息与附件、云空间和文档导出适配。 | KB-01、KB-06 | SRC-03。 |
| **KB-10 钉钉会议接入** | 录音录像、转写和纪要关联，权限与产物重试。 | KB-01、KB-06 | SRC-04。 |
| **KB-11 腾讯会议接入** | 云录制、转写和纪要获取或授权导入，逐产物对账。 | KB-01、KB-06 | SRC-05。 |
| **KB-12 飞书会议接入** | 会议场次、妙记、原件和纪要适配，对接录制与纪要权限。 | KB-01、KB-06 | SRC-06。 |
| **KB-13 试点与上线** | 两景区和总部端到端验收，六路对账，验证备份恢复、撤权、回收和故障重试，补齐值班文档。 | KB-02 至 KB-12 | SRC-01 至 SRC-06、AC-01 至 AC-07 的验收记录。 |

文件校验、暂存清理、预览转换、版本事务、索引、六路适配和后台重试可用本地夹具推进。真实用户的授权读写、撤权和 Agent 串联验收在宋城后端接口联调后执行。真实采集仍需各来源单独提供授权。

## 8. 评审确认项

| 事项 | 当前方案 | 评审所需资料 |
|---|---|---|
| 登录、人员身份与权限 | 待宋城后端接口联调。按宋城授权核对景区、集团、兼岗与管理行为。 | 测试接口地址、鉴权方式、请求响应示例、稳定员工标识、权限粒度、有效期及撤权机制。 |
| 来源范围和导出能力 | 以每路获授权的群、目录、会议、历史窗口和产物清单为准。 | 各租户样本、授权依据、后台同步可用接口、实际速率与历史边界。 |
| Agent 宿主与资料用途 | 默认 WorkBuddy Enterprise，通过逐用户 OAuth 访问，正文摘录按资料授权发送。 | 宋城企业版开通情况、连接器可用性和允许进入宿主模型的资料范围。 |
| 留存、删除与服务目标 | 先下架后按规则清理。宋城权限生效时间与各来源撤权时效分别验收。 | 原件与版本留存期、回收期、保留锁流程、文件容量及撤权生效时限。 |
