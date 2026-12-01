# 宋城企业知识库一期技术方案

**状态** 自建 Web、资料授权及 WorkBuddy OAuth／MCP 读取已本地验证。宋城试点、六路真实租户、WorkBuddy 企业连接器和私有 OSS 待联调。

**更新日期** 2026-11-30

## 1. 一期交付范围

一期以**员工使用知识库自建账号登录，按景区和资料授权查用**为首要验收目标。钉钉、企业微信、飞书的聊天和文档，以及钉钉会议、腾讯会议、飞书会议的会议原件和纪要，都按宋城确认的授权清单归档。原件指源平台可提供并允许转存的录音、录像及会议附件。云文档保存源平台支持的导出快照，登记源格式、导出格式和修订标识。

采用宋城管理的 **PostgreSQL、私有 OSS、知识库服务和后台任务进程**。知识库负责本地开户、登录、会话、外部账号绑定和景区角色配置。宋城组织管理员确认试点名单、岗位变更和停用指令，各平台管理员提供采集及资料授权。首个 Agent 宿主按 WorkBuddy Enterprise 设计，以企业自建连接器和逐用户授权可用为前提。插件提供检索、问答引用和资料操作入口，Web 承接文件夹、上传下载、预览、历史版本和管理员操作。 [WorkBuddy Enterprise 连接器](https://cloud.tencent.com/document/product/1831/134453)

首批试点用两个景区和一个集团共享空间。授权清单要明确源组织、群或目录、会议范围、历史起止时间、资料负责人、可转存产物和员工可见范围。宋城各租户的接口权益、历史窗口、纪要获取路径和宿主部署能力，用真实账号和授权样本确认。

```mermaid
flowchart LR
  S["六路授权来源"] --> W["采集与处理任务"]
  W --> D["PostgreSQL"]
  W --> O["私有 OSS"]
  A["知识库账号、平台身份映射和空间授权"] --> K["知识库服务"]
  D --> K
  O --> K
  K --> P["WorkBuddy 插件"]
  K --> B["知识库 Web"]
```

## 2. 自建身份与权限

### 2.1 职责与授权依据

| 环节 | 一期做法 | 权威依据 |
|---|---|---|
| 自建登录 | 管理员按批准名单开户或停用。员工凭一次性激活凭据设置密码，之后用本地账号登录。Web 和 WorkBuddy OAuth 使用同一个不可变 `user_id`。 | 知识库 `kb_user` 与会话。宋城组织管理员确认名单、调岗、离职和停用。 |
| 跨平台账号绑定 | 管理员根据获准名单核验外部 ID。一个本地用户可绑定多个连接，同一连接内的外部身份同一时间只归属一人。用户可在没有任何来源绑定时登录和查用获准的手工资料。 | `source_user_link`。`connection_id` 指向已登记的平台及租户，`external_user_key` 为该连接所用标识。协作与会议的 ID 按各连接分别核验，同名或同手机号仅供人工核对。 |
| 景区权限 | 一期由管理员把 A 景区、B 景区和集团共享空间的角色直接授予本地用户。兼岗分别配置，调岗按一笔配置变更收回旧空间并授予新空间。 | 知识库 `kb_space_role`。集团空间单独授权。`SYSTEM_ADMIN` 可配置账号、绑定和采集，无景区角色时读取请求被拒绝。 |
| 来源授权 | 六路连接器使用已有的企业应用授权或平台支持的明确委托，在批准范围内采集。查用时核对当前来源范围、资料或版本的授权及人员映射。 | 应用凭据引用、`source_scope` 和逐资料版本 ACL。来源权限暂缺时先按已获准的范围归档，资料保留 `PENDING`，补齐核验后开放。 |

一期使用宋城确认的名册与变更单人工维护，登录和请求判权在知识库内完成。宋城人员接口可作为后续的人员变更输入。仓库现有钉钉登录、通讯录快照和部门角色绑定是旧实现及回归基线。切换后钉钉继续承担来源归档，试点登录与判权使用本节定义的本地主体。

### 2.2 权限矩阵

每个空间配置 `VIEWER`、`EDITOR`、`SPACE_ADMIN`。集团管理员对需要管理的集团或景区空间分别获授 `SPACE_ADMIN`。`SYSTEM_ADMIN` 是系统配置权限，可以叠加空间角色。矩阵中的「按资料」要求命中第 2.3 节的访问规则。

下表用于验收应用行为。角色按本地用户与空间的授权记录计算。A、B、集团和兼岗的实测分配以宋城确认的名单为准。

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
| 管理账号、景区授权、外部身份、连接和采集任务 | 拒绝 | 拒绝 | 拒绝 | 查看本空间采集结果 | 可配置及调度，按最小字段查看状态 |

### 2.3 访问判定

自建身份在既有数据授权外增加 `0021` 模块权限。19 个业务模块可以分别启用，生效时还要检查账号、空间角色、个人所有权、版本和来源 ACL。系统管理员配置他人的模块并保留恢复入口。套用模板复制模块集合并保存模板版本，修改模板只影响后续套用。权限关闭后，后续请求和待入库上传按当前状态执行。模块分组与试点缺口见 [一期完整性复核](phase-1-completeness-review.md)。

- 通用条件为**账号有效、会话有效、空间角色允许操作、目标及目录路径授权通过**。请求读取本地当前状态，来源授权过期或判权服务异常时受影响的请求显式失败。账号停用与凭据重置撤销 Web 会话、MCP 访问和刷新凭据及未使用授权码，重新启用后重新登录和授权。调岗只调整受影响的空间角色，旧会话在下一次请求按当前授权处理。
- 资料策略为 `INHERIT`、`SOURCE` 或 `PUBLISHED`。`INHERIT` 沿用祖先目录和空间权限。`SOURCE` 还要求有效的来源授权快照，用户命中该连接上已核验的来源人员及相应版本、动作。`PUBLISHED` 依据批准的发布范围按本地用户开放，并校验原件和来源状态。受限祖先目录需要通过 `VIEW` 和所请求的读操作授权，写入需要目标可见且目录允许人工写入。
- `PREVIEW`、`DOWNLOAD` 都以 `VIEW` 为前提。`AGENT_READ` 还要求 `PREVIEW` 及资料级 Agent 使用许可。搜索标题要求 `VIEW`，正文参与匹配、排序及摘录要求 `PREVIEW`。Agent 检索只在具备 `AGENT_READ` 的范围执行。版本、预览文件和下载流沿用资源权限，历史版本按具体版本授权判断。
- 发布授权必须记录允许的受众、操作及版本范围。授权限定版本时，新版本先归档，获准后才标记发布并更新当前版本指针。员工的默认打开版本取其获准查看的最新已发布版本。景区资料获准发布到集团时，在目标集团目录建立发布件，保留原来源对象与获准版本关联，可复用已核验的文件对象。播放文件和预览文件沿用所属版本的访问范围。
- 原始资料先以 `PENDING` 归档，确认员工可见范围后转 `ACTIVE`。员工离职、空间解绑、来源成员撤权、范围撤销或管理员下架生效后，后端在下一次访问拒绝对应操作。批量搜索与索引的候选结果同样查当前状态。来源范围被撤销时，关联发布件也暂停，按保留的转存和发布授权依据复核。
- 管理权限和阅读权限分别判定。有管理权限的人员可按资源 ID 处置其空间内的受限文件。此时管理列表仅返回 ID、类型、日期、同步和归档状态。文件名、内容、原链接和访问对象名单继续按各自读权限返回。

共用资料判权在请求事务内核对本地用户状态、空间、目录路径和指定版本。授权动作与版本都在取正文、文件对象和预览产物前检查，续传的新 Range 请求重复执行。集团发布件依照目标空间与获准版本读权限开放，同时校验原版、原空间、消息状态和来源范围。读取者在相关连接上的来源身份已撤销时，其关联发布件也暂停访问。来源临时链接到期后，获准用户可以继续从知识库读取已归档副本，判定使用资料当前授权。

## 3. PostgreSQL 表结构

除标注 `?` 的列外，字段必填。实体主键 `id` 为系统生成的 `uuid`，所有时间字段为 `timestamptz`，绝对时间按 UTC 保存。状态字段使用 `text` 和 `CHECK` 约束，来源扩展字段使用 `jsonb`。以下字段字典和约束按 PostgreSQL 16+ 评审。 [PostgreSQL 约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

### 3.1 自建账号、会话与空间授权变更

本节描述分批新增和调整的结构。`0014_local_identity.sql` 完成账号、会话及空间授权迁移。`0015_catalog_identity_refs.sql` 切换目录、版本、资料授权、上传、幂等和审计的用户引用。`0016_source_identity_refs.sql` 切换来源映射和采集的用户引用。

| 表及变更 | 字段或引用 | 约束与索引 |
|---|---|---|
| 新增 `kb_user` | `id`、`login_name text?`、`login_name_key text?`、`display_name text`、`password_hash text?`、`status text`、`revision bigint`、`created_at`、`updated_at` | `id` 是应用 `user_id`。归一化用户名唯一。状态 `PENDING` ／ `ACTIVE` ／ `DISABLED`，`ACTIVE` 需要用户名与密码哈希。仅保留了历史引用的停用主体可没有用户名。密码存带盐 Argon2id 哈希，停用或改名后保留主体 ID 与历史审计。 |
| 新增 `auth_enrollment` | `id`、`user_id uuid`、`kind text`、`token_digest text`、`expires_at`、`consumed_at?`、`revoked_at?`、`issued_by uuid`、`created_at` | 类型 `ACTIVATE` ／ `RESET`。`user_id`、`issued_by` 指向 `kb_user`，凭据摘要唯一，按用户索引。重发撤销旧凭据，消费时原子核对用途、状态和期限。 |
| `0017` 新增 `auth_attempt_bucket` | `key_digest text`、`attempts integer`、`expires_at` | 桶键摘要为 PK，按到期时间索引。登录按规范化账号及客户端地址限流，激活和重置完成按客户端地址限流。 |
| 调整 `auth_session`、`auth_request` | `user_id` 外键改指 `kb_user`，新增 `identity_source`。保留客户端标识、会话及刷新凭据摘要、到期和撤销时间。 | 迁移撤销 `DINGTALK` 会话并消费旧请求。新签发显式写 `LOCAL`，请求种类限 `OAUTH_CODE` 和 `MCP_LOGIN`。签发、换码与续期在事务内核对账号状态，停用和凭据重置与撤销同事务提交。 |
| 调整 `kb_space_role`、`kb_system_admin` | 用户及授予人外键改指 `kb_user`，新增 `revoked_at`。保留 `kb_space`，空间类型继续为 `PARK` ／ `GROUP`。 | 读取有效授权时要求 `revoked_at IS NULL`。每个用户在同一空间最多一条有效角色。旧授权均标记撤销，保留 ID 与部门继承信息用于核对。首个管理员经受控部署命令创建。 |
| 调整 `kb_item_grant`、`source_user_link` | `kb_item_grant.user_id`、`source_user_link.user_id` 和 `verified_by` 改指 `kb_user`。来源身份继续使用原映射 ID，并登记撤销时间及核验依据。 | 新授权选本地用户或来源身份。保留资料、版本、动作与来源连接归属约束。身份改绑先撤销，清除旧 ACL 并等待重新核验。 |
| 调整其余业务与审计外键 | `kb_item.created_by`、`kb_version.created_by`、`upload_session.user_id`、`api_idempotency.user_id`、`ingest_run.requested_by`、`audit_event.actor_user_id` 改指 `kb_user`。 | 保留用户 UUID、历史操作和文件引用。工作进程及系统原有空操作者语义沿用。 |
| 保留旧组织表 | `org_sync_state`、`org_user`、`org_unit`、`org_membership` 用于历史核对和旧基线回归。 | 试点切换后停用组织同步写入。旧部门、角色及其下级继承按批准清单转为本地个人授权。 |

`0014` 逐条保留旧目录主体的原 UUID，并初始停用。人工确认后使用原 UUID 开户和重授角色。`0015` 保留原业务记录和授权依据，将仍在生效且依赖旧部门或角色授权的资料设为 `PENDING`，子项继续按祖先路径拒绝查用。每个暂停的条目记录 `ITEM_POLICY_MIGRATION_REVIEW_REQUIRED`。存在缺少本地用户的历史引用时，外键校验中止整次迁移。试点切换前检查外键、条目与审计计数、授权差集和资料指纹，演练恢复后再开放新入口。试点回滚使用已验证的兼容候选版或切换前恢复点，并核对切换后产生的业务记录及撤权，避免旧凭据或旧授权复活。

### 3.2 目录、资料、正文和文件

| 表 | 字段 | 主键、外键和索引 |
|---|---|---|
| `kb_item` | `id`、`space_id uuid`、`parent_id uuid?`、`kind text`、`title text`、`name_key text`、`state text`、`access_mode text`、`policy_evidence_ref text?`、`policy_checked_at timestamptz?`、`policy_valid_until timestamptz?`、`agent_allowed boolean`、`allow_manual_write boolean`、`current_version_id uuid?`、`source_object_id uuid?`、`meeting_id uuid?`、`message_source_object_id uuid?`、`revision bigint`、`created_by uuid?`、`created_at timestamptz`、`updated_at timestamptz`、`trashed_at timestamptz?`、`retain_until timestamptz?`、`retention_hold boolean` | UQ `(space_id, id)` 和非空 `(space_id, source_object_id)`。索引 `(space_id, parent_id, state, name_key, id)`。空间、来源、会议及消息均使用外键。`message_source_object_id → kb_message.source_object_id` 关联附件所属消息。 |
| `kb_item_grant` | `id`、`item_id uuid`、`user_id uuid?`、`unit_id uuid?`、`source_user_link_id uuid?`、`include_descendants boolean`、`action text`、`version_id uuid?`、`created_at timestamptz` | 主体恰选其一，旧 `unit_id` 仅用于迁移核对。`action = VIEW / PREVIEW / DOWNLOAD / AGENT_READ`。版本为空表示授权覆盖该资料的版本集合。索引 `(item_id, action, version_id)`，同一资源、操作、版本和授权对象按空值相等去重。 |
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
| `source_user_link` | `id`、`connection_id uuid`、`external_user_key text`、`user_id uuid?`、`state text`、`verification_ref text?`、`verified_by uuid?`、`verified_at timestamptz?`、`revoked_at timestamptz?` | UQ `(connection_id, external_user_key)`。状态 `PENDING` ／ `VERIFIED` ／ `REVOKED`。`VERIFIED` 需要本地用户、核验依据、核验人和核验时间。索引 `(user_id, state)`。外部身份相同的不同连接分别核验。 |
| `source_user_revocation` | `connection_id uuid`、`user_id uuid`、`revoked_at timestamptz` | `0018` 新增，PK `(connection_id, user_id)`，分别关联来源连接与本地用户。改绑后保留旧用户在原连接的撤销记录，供来源衍生发布件判权。 |
| `source_object` | `id`、`connection_id uuid`、`scope_id uuid`、`kind text`、`external_key text`、`source_url text?`、`source_state text`、`first_seen_at timestamptz`、`last_seen_at timestamptz`、`source_updated_at timestamptz?` | UQ `(connection_id, kind, external_key)`。复合 FK `(connection_id, scope_id) → source_scope (connection_id, id)`。状态 `ACTIVE` ／ `RECALLED` ／ `REMOVED` ／ `REVOKED`。同一来源对象跨范围重叠时显式核对归属和授权。 |
| `kb_conversation` | `id`、`connection_id uuid`、`external_conversation_id text`、`kind text` | UQ `(connection_id, external_conversation_id)`。`kind` 区分来源会话类型。 |
| `kb_message` | `source_object_id uuid`、`conversation_id uuid`、`external_message_id text`、`sender_external_key text`、`sent_at timestamptz` | `source_object_id` 为 PK 及来源对象 FK，UQ `(conversation_id, external_message_id)`，索引 `(conversation_id, sent_at, source_object_id)`。多个授权发布件可追到同一条消息。 |
| `kb_meeting` | `id`、`connection_id uuid`、`external_meeting_key text`、`subject text`、`organizer_external_key text?`、`started_at timestamptz`、`ended_at timestamptz?` | UQ `(connection_id, external_meeting_key)`。录制、逐字稿、纪要和附件通过 `kb_item.meeting_id` 关联。 |
| `kb_transcript_segment` | `version_id uuid`、`segment_no integer`、`start_ms bigint`、`end_ms bigint`、`speaker_external_key text?`、`body_text text` | PK `(version_id, segment_no)`。FK 到逐字稿版本，`0 <= start_ms <= end_ms`。 |
| `ingest_run` | `id`、`scope_id uuid`、`kind text`、`state text`、`window_start timestamptz?`、`window_end timestamptz?`、`cursor_before jsonb?`、`cursor_after jsonb?`、`attempt_count integer`、`lease_until timestamptz?`、`lease_revision bigint`、`requested_by uuid?`、`started_at timestamptz?`、`finished_at timestamptz?`、`trace_id text`、`error_code text?` | FK 到采集范围。一条范围最多一个执行中的任务。`kind = BACKFILL / INCREMENTAL / IMPORT`，`state = QUEUED / RUNNING / COMPLETED / NEEDS_ATTENTION / FAILED`。索引 `(scope_id, state, started_at)`。 |
| `ingest_item` | `id`、`run_id uuid`、`source_object_id uuid?`、`discovered_key text`、`artifact_kind text`、`source_revision_key text?`、`acquisition_mode text`、`state text`、`item_id uuid?`、`version_id uuid?`、`attempt_count integer`、`next_retry_at timestamptz?`、`error_code text?`、`error_detail text?`、`provider_request_id text?`、`updated_at timestamptz` | UQ `(run_id, discovered_key, artifact_kind)`。索引 `(run_id, state)`、`(state, next_retry_at)`。`acquisition_mode = API / AUTHORIZED_EXPORT`。一次会议的各项产物独立登记结果。 |

`provider` 值为 `DINGTALK`、`WECOM`、`FEISHU`、`DINGTALK_MEETING`、`TENCENT_MEETING`、`FEISHU_MEETING`。会议使用源平台可稳定追踪的场次 ID，重复会议中的不同场次各自归档。导入清单包含获授权的源 ID、产物类型和目标目录。缺少源 ID 时，用受控的源定位记录明确身份并标记待核对。

`0016` 保留既有的映射 ID、外部标识、历史核验字段、原件关联及采集游标。旧已核验映射和仍挂旧 ACL 的待核验映射标为 `REVOKED`，登记本次撤销时间并写入 `SOURCE_LINK_MIGRATION_REVIEW_REQUIRED`。旧已撤销记录的未知时间留空。重新核验时清除关联的旧授予，归档版本按新的来源 ACL 开放。待核验的映射无法申请来源 ACL。缺少本地主体的历史引用由外键校验拒绝，迁移事务回滚。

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
- 自建身份在开户、重置、绑定、调岗、停用和 ACL 更新时记录审计。宋城试点记录批准变更至知识库提交、提交至首次拒绝旧访问的时间，以及失败追踪号。各来源 ACL 的最大时效在授权清单中逐路配置。

## 5. 核心接口契约

Web 使用知识库会话，已登录的写请求校验跨站请求保护凭据。MCP 使用面向知识库的逐用户访问令牌。资源端点按本地用户和当前空间、资料授权解析业务 ID、目录和文件对象。

`/api/v1` 的 JSON 成功响应采用 `{"data": ...,"traceId": "..."}`，失败响应采用 `{"error":{"code":"...","message":"..."},"traceId":"..."}`。登录跳转、OAuth 和文件流使用各自的协议响应。列表返回 `items` 和 `nextCursor`。需写入的业务接口接收 `Idempotency-Key`，同一键和同一请求经当前权限校验后返回原结果，同键异参返回 `409 IDEMPOTENCY_CONFLICT`。修改资料策略、下架和恢复携带 `If-Match`，值是读取时返回的资源修订号。

### 5.1 登录、账号与权限配置

下表定义一期新增和调整的接口。`/auth/dingtalk/login` 与 `/auth/dingtalk/callback` 用于旧基线夹具。默认入口使用自建登录，WorkBuddy 授权流程由浏览器绑定的续接凭据恢复，登录后需确认授权。授权码、访问令牌和刷新凭据使用本地用户 UUID，数据库仅保存凭据摘要。

| 变更 | 方法与路径 | 请求和返回 | 判定 |
|---|---|---|---|
| 新增 | `GET /kb/login`、`POST /api/v1/session/login` | `/kb/login` 提供登录、激活及重置表单。登录传 `{loginName,password}`，成功设置会话 Cookie，返回 `userId`、`displayName`、`expiresAt` 和 `csrfToken`。 | 仅 `ACTIVE` 可登录，校验来源站点，失败统一 `401 INVALID_CREDENTIALS`，频控触发 `429 RATE_LIMITED`。Cookie 使用 `HttpOnly`、`Secure` 和 `SameSite`，跳转限站内允许路径。 |
| 新增 | `POST /api/v1/session/enrollment/complete` | `{token,newPassword}`，消费激活或重置凭据，成功返回 `204`，随后正常登录。 | 校验用途、期限与账号状态，事务内单次消费。失败返回稳定错误码和追踪号。 |
| 新增 | `GET /api/v1/admin/users`、`POST /api/v1/admin/users` | 分页查用户状态。创建传 `loginName`、`displayName`，可附 `existingUserId` 开通已核验的历史 UUID，返回 `PENDING` 和修订号。 | `SYSTEM_ADMIN`。使用 NFKC 和大小写归一化的登录名唯一，冲突返回 `409 LOGIN_NAME_CONFLICT`。 |
| 新增 | `GET /api/v1/admin/users/{userId}` | 返回账号状态、修订号、`spaceRoles` 和 `sourceLinks`。每条空间角色包含绑定 ID、空间身份、启用状态和角色。 | `SYSTEM_ADMIN`，仅返回管理绑定所需的字段。 |
| 新增 | `PATCH /api/v1/admin/users/{userId}`、`POST /api/v1/admin/users/{userId}/enrollment` | 更新显示名、开停用及原因。登记 `{kind,reason}` 后一次性返回激活或重置凭据及有效期，交由管理员经受控渠道送达。 | `SYSTEM_ADMIN`，账号状态写入带 `If-Match`。停用撤销已有凭据。重置登记后立即撤销旧密码及 Web／MCP 凭据，凭新密码完成后重新登录。首次激活后才能进入 `ACTIVE`。 |
| 调整 | `GET /api/v1/session`、`POST /api/v1/session/logout` | 返回本地用户、系统配置权、到期时间及 CSRF 凭据。退出撤销当前 Web 会话并清除 Cookie，返回 `204`。 | 读取当前本地账号状态，退出校验 `X-CSRF-Token`。MCP 单独撤销由 `/oauth/revoke` 处理。 |
| 调整 | `GET /api/v1/me` | 返回 `userId`、`displayName`、会话 `scopes`、`systemAdmin`、`spaces`、`personalSpace` 和生效的 `modules`。空间含 `id`、`code`、`name`、`kind`、`role`。 | 通过有效会话读取本地空间角色和模块策略。 |
| 新增 | `GET /api/v1/admin/module-permissions` | 返回模块代码、名称、默认值和模板列表。 | `SYSTEM_ADMIN`。 |
| 新增 | `GET`、`PUT /api/v1/admin/users/{userId}/module-permissions` | 读取当前模块与修订号。保存传 `reason` 和 `modules`，或传 `templateId` 与 `templateRevision` 套用快照。 | `SYSTEM_ADMIN`，保存使用 CSRF、`If-Match` 与 `Idempotency-Key`，与审计同事务。 |
| 新增 | `POST /api/v1/admin/module-templates`、`PUT /api/v1/admin/module-templates/{templateId}` | 新建或更新自定义模板，传 `name`、`modules` 和 `reason`。 | `SYSTEM_ADMIN`，更新校验修订号，内置模板可套用或另存。 |
| 新增 | `GET /api/v1/admin/spaces` | 分页返回已登记空间的 ID、编码、名称、类型和启用状态。 | `SYSTEM_ADMIN`，仅提供配置所需的空间元数据。 |
| 调整 | `PUT /api/v1/admin/spaces/{spaceId}/roles`、`DELETE /api/v1/admin/spaces/{spaceId}/roles/{bindingId}` | 新增、更新或收回某空间的个人角色。设置请求提交 `subjectType=USER`、`subjectId`、`role`，返回绑定 ID 和用户新修订号。 | `SYSTEM_ADMIN`，使用 `If-Match` 和 `Idempotency-Key`，审计 `SPACE_ROLE_SET` ／ `SPACE_ROLE_REVOKE`。 |
| 新增 | `PUT /api/v1/admin/users/{userId}/space-roles` | 提交 `roles[{spaceId,role}]` 和 `reason`，按用户 `If-Match` 原子替换该人空间角色。空集合表示收回全部空间授权。 | `SYSTEM_ADMIN`，逐项校验空间、角色和重复项。与单条绑定写入使用同一用户修订号，确保并发配置和调岗可追踪。 |
| 调整 | `PUT /api/v1/items/{itemId}/policy` | 传 `mode`、`authorizationRef`、`agentAllowed` 和 `grants[]`。发布受众使用已启用的本地 `USER`、`subjectId`、`action` 和可选 `versionId`。`SOURCE` 授权由第 5.3 节 ACL 接口维护。 | 校验自建会话、Origin、CSRF、`If-Match`、`Idempotency-Key` 和本空间管理员角色。扩大授权须核对涉及版本与操作，收窄已有发布授权可由空间管理员执行。 |
| 调整 | `GET /oauth/authorize`、`POST /oauth/token`、`POST /oauth/revoke`、`GET /oauth/userinfo` | 授权码绑定本地 `user_id`、客户端、回调和 `/mcp` 资源。访问令牌限定 `knowledge.read`、资源受众与有效期，刷新凭据轮换。 | 默认要求 S256 PKCE，换码、刷新和 MCP 请求读取当前账号状态，拒绝停用、已撤销或重放凭据。 |

已登录的管理员写入校验 CSRF 和当前授权。账号状态、授权、审计及适用的幂等结果同事务提交。激活和重置的明文凭据仅在签发响应中展示一次，响应标记 `Cache-Control: no-store`。幂等重放只返回编号及状态，需再次交付时重新签发并撤销前一份。日志以追踪号记录失败阶段和错误码，排除密码、会话或外部访问凭据。切换前后都复查旧 URL、旧会话、下载续传和 Agent 令牌的边界。

默认 Web 入口提供本地账号登录、激活和员工账号管理。首个管理员通过 `python -m app.local_accounts` 受控开通，设置密码后获得账号配置权。一次性凭据有效 30 分钟，Web 会话最长 8 小时。激活和重置密码须使用 8 至 128 个字符，存储使用带随机盐的 Argon2id 散列。非回环环境校验配置的 `KB_PUBLIC_ORIGIN`，以 HTTPS 入口发放 `Secure` Cookie。 [Argon2 密码散列接口](https://argon2-cffi.readthedocs.io/en/stable/api.html)

员工账号管理页可一次保存某人的全部空间授权。调岗撤销旧角色、设置新角色、增加账号修订号和写入审计均在一个事务内完成。`/api/v1/me`、目录、版本元数据、Web 搜索及摘录和文件流读取用单次请求内的一致快照核对当前权限。目录和 Web 搜索游标绑定会话及筛选条件，继续分页重新判权。预览状态、下载和预览文件在处理字节范围、输出元数据或打开存储对象之前核对所属版本及操作权限。撤权提交后的新请求，包括旧直链、HEAD、Range 和 `If-Range` 续传，均按当前权限执行。资料策略和来源 ACL 的授权、修订号、审计、权限变更事件与幂等记录同事务提交。MCP 在同一次请求中校验令牌、账号及资料权限。引用链接定位资料、版本和段号，浏览器以自建 Web 会话重新判权。

### 5.2 目录、文件与搜索

| 方法与路径 | 请求和返回 | 判定 |
|---|---|---|
| `GET /api/v1/spaces` | 返回当前员工可进入的空间 `id`、`code`、`name`、`role`。 | 有效员工及空间角色。 |
| `GET /api/v1/spaces/{spaceId}/items` | `parentId` 省略或为空时列根目录。`kinds` 可重复传入，按任一指定资料类型匹配。支持 `cursor` 和 `limit`，默认 50 条，范围 1 到 100。返回授权子项的 `id`、`kind`、`title`、`defaultVersionId`、`revision`、可用动作和 `sourcePlatform`。无直接来源时 `sourcePlatform` 为 `null`。 | 对路径和各子项校验 `VIEW`。先按类型和授权筛选，再按名称键和 ID 分页。游标绑定员工、空间、父目录和筛选类型。 |
| `POST /api/v1/spaces/{spaceId}/folders` | `{parentId,title}`，创建后返回 `201` 和目录 `id`、`revision`。 | 需编辑或空间管理员角色、目录写权限、`X-CSRF-Token` 和 `Idempotency-Key`。同级名称冲突返回 `409 FOLDER_NAME_CONFLICT`。 |
| `PATCH /api/v1/items/{itemId}` | 提交 `title`、`parentId` 至少一项。`parentId: null` 表示移到本空间根目录。返回 `itemId`、`parentId`、`revision`。 | 沿用手工写权限，需 `X-CSRF-Token`、`Idempotency-Key` 及 `If-Match`。移动限同空间继承权限的可写路径，拒绝自身、下级目录及受限路径。同名和陈旧修订号返回 `409`。 |
| `POST /api/v1/spaces/{spaceId}/items/batch-move` | 提交 `parentId` 和 `items[]`。`parentId: null` 表示空间根目录，`items` 含同一原目录下 1–50 个不同的 `itemId` 和 `revision`。返回目标目录、移动数量及逐项新修订号。 | 需 `X-CSRF-Token` 和 `Idempotency-Key`。复用单项移动判权，逐项校验修订号和循环。整批事务提交，同名或其他任一失败则回滚。成功写 `ITEM_BATCH_MOVE`，失败响应带追踪号。 |
| `GET /api/v1/items/{itemId}`、`GET /api/v1/items/{itemId}/versions` | 返回资料元数据（含 `sourcePlatform`）和可默认打开的 `defaultVersionId`，或返回授权历史版本及版本号、格式、字节数、时间和可用动作。 | `VIEW`，按版本逐项校验。 |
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
| `GET /api/v1/admin/sources`、`POST /api/v1/admin/sources`、`PUT /api/v1/admin/sources/{connectionId}` | 获取连接、授权范围和健康状态，维护平台组织、凭据引用和状态。自建账号更新时用 `If-Match`。 | 配置需 `SYSTEM_ADMIN`，空间管理员只可读取管理空间内的状态。系统管理员可显式请求 `includeConfiguration=true` 读取有效凭据引用。 |
| `POST /api/v1/admin/sources/{connectionId}/scopes` | 登记 `spaceId`、`parentId`、`selector`、`historicalWindow`、`authorizationRef` 和来源权限最大时效。 | `SYSTEM_ADMIN`，记录变更与授权范围。 |
| `PUT /api/v1/admin/scopes/{scopeId}` | 更新 `state`、授权依据、授权有效期和策略时效。`REVOKED` 生效时关联内容暂停。自建账号更新时用 `If-Match`。 | `SYSTEM_ADMIN`，记录变更前后状态与原因。 |
| `PUT /api/v1/admin/sources/{connectionId}/user-links`（调整） | 传 `provider`、`providerTenantKey`、`externalUserKey`、本地 `userId` 和 `state`。`VERIFIED` 额外传核验依据 `verificationRef`，`REVOKED` 需对应当前绑定用户。 | `SYSTEM_ADMIN`，校验 CSRF、幂等键及平台租户。重复归属返回 `409 SOURCE_LINK_CONFLICT`，错租户返回 `409 SOURCE_CONNECTION_MISMATCH`。先撤销再改绑。 |
| `POST /api/v1/admin/scopes/{scopeId}/runs` | `{kind,from,to}`，回补或增量任务，返回 `202` 与 `runId`。自建账号提交范围的 `If-Match` 和 `X-Source-Connection-Revision`。 | `SYSTEM_ADMIN`。核对当前修订及授权窗口。 |
| `POST /api/v1/admin/scopes/{scopeId}/imports` | 登记获授权的来源清单，单项含来源 ID 或核验定位、产物类型、源修订及归档依据。返回 `runId`、各项的 `importItemId`。自建账号提交范围的 `If-Match` 和 `X-Source-Connection-Revision`。 | 本空间管理员。核对当前修订，按项关联上传和核验。 |
| `PUT /api/v1/items/{itemId}/source-acl` | 携带 `If-Match` 和 `Idempotency-Key`，提交 `authorizationRef`、`checkedAt`、`validUntil`、`agentAllowed` 和逐版本的来源员工映射及动作。空版本集合收回资料查用并将资料置为 `PENDING`。 | 校验自建会话、Origin、CSRF 和本空间管理员角色。仅对当前有效范围内的已归档版本生效，快照时间须晚于或等于相应来源账号的最新核验时间。 |
| `GET /api/v1/admin/runs` | 以 `spaceId`、`cursor` 和 `limit` 查询运行列表，包含平台、窗口、状态和追踪号。 | 系统管理员、空间管理员。后者仅查看管理空间。 |
| `GET /api/v1/admin/runs/{runId}`、`GET /api/v1/admin/runs/{runId}/items` | 返回游标、数量、产物状态、获取方式、失败原因和追踪号。 | 目标空间管理员或 `SYSTEM_ADMIN`。 |
| `POST /api/v1/admin/runs/{runId}/retry` | 提交待重试产物 ID，返回 `202`。 | `SYSTEM_ADMIN`。复用原对象键、失败记录与授权检测。 |
| `GET /api/v1/admin/spaces/{spaceId}/audit` | 按类型、日期、资源 ID 查询操作和错误原因，游标分页。 | 本空间管理员，相关内容字段按资料权限返回。 |

员工账号管理页读取已登记来源连接和员工绑定状态。连接列表分页返回平台、租户和连接状态。管理员用获准名单核验该连接对应的外部 ID。撤销时同事务清除绑定对应的来源 ACL、保存旧用户撤销记录、写审计并登记 `SOURCE_USER_LINK_CHANGED` 事件。改绑后的来源 ACL 必须基于新绑定核验后的来源观察时间，旧衍生发布件继续拒绝被撤销的旧用户。自建 Web 资料读取已使用本地来源判权规则，核对有效空间角色、来源范围、核验后的绑定和有效的逐版本授权。

`selector` 包含 `kind` 与明确的 `ids` 数组。协作来源按 `CONVERSATION` 或 `DOCUMENT_FOLDER` 登记。会议按 `MEETING`、`MEETING_HOST` 或对应平台的 `MINUTES` 登记。凭据引用使用 `env:` 或 `vault:`，空间管理员只能看到所属空间的状态。每次有效配置变更增加修订号，供归档提交复核。撤销后重新启用须登记新的授权依据及重新获取资料权限。

| HTTP | 业务码 | 客户端行为 |
|---|---|---|
| 400 | `INVALID_ARGUMENT` | 修正缺失、格式或不受支持的值。 |
| 401 | `INVALID_CREDENTIALS` ／ `LOGIN_REQUIRED` ／ `SESSION_EXPIRED` | 核对登录输入、重新登录或授权。 |
| 403 | `ACTION_FORBIDDEN` | 当前资料可见，但操作无授权。 |
| 404 | `RESOURCE_NOT_FOUND` | 资源不存在、其他景区的受限资料或已下架资料均按此响应，收敛信息泄露。 |
| 409 | `VERSION_CONFLICT` ／ `REVISION_CONFLICT` ／ `FOLDER_NAME_CONFLICT` ／ `FOLDER_NOT_EMPTY` ／ `IDEMPOTENCY_CONFLICT` ／ `SOURCE_LINK_CONFLICT` ／ `LOGIN_NAME_CONFLICT` | 刷新当前状态或修正冲突的请求后重试。 |
| 422 | `FILE_VALIDATION_FAILED` ／ `SOURCE_AUTHORIZATION_REQUIRED` | 展示明确原因并保留追踪号，修正文件或来源授权。 |
| 429 | `RATE_LIMITED` | 按响应 `Retry-After` 处理，后台记录重试计划。 |
| 503 | `AUTHORIZATION_UNAVAILABLE` ／ `SOURCE_UNAVAILABLE` | 判权服务或来源不可用，显示追踪号。 |

异步处理在接受时返回 `202`，最终失败写入任务或上传会话。读取 `FAILED` 会返回明确的错误码和追踪号。同步游标异常、授权不足、文件校验失败和转码失败各用独立原因码。

### 5.4 MCP 工具

| 工具 | 参数与结果 | 访问控制 |
|---|---|---|
| `list_knowledge_spaces` | 无参数。返回当前员工可用空间的 `id`、`code`、`name`、`kind` 和 `role`。供搜索和网页入口选定空间。 | 复用 Web 的当前有效空间角色，系统配置权限单独计算。 |
| `search_knowledge` | `query`、可选 `space_ids`、`kinds` 和时间范围。返回有限条授权摘录和引用。 | `AGENT_READ`，复用搜索查询与当前员工身份。 |
| `get_knowledge_excerpt` | `item_id`、可选 `version_id` 和 `locator`。返回限定长度的正文片段和出处。 | `AGENT_READ`，逐版校验。 |
| `open_knowledge_page` | `item_id` 与可选 `version_id`，或 `space_id` 与可选 `parent_id`，另可指定 `action`。上传、管理链接进入 `/kb/workspace`，自建登录后回到指定位置。 | 工具先检查目标权限，工作区按自建 Web 会话再次判权。上传继续检查目录及追加基准，后台到数据库提交前再判权。资料管理、下架、恢复及审计要求当前空间管理员角色。 |

四种工具由知识库同一授权服务处理。Agent 的正文输入限于获准发送至宿主的摘录，引用使用知识库地址。大文件与管理操作由带登录态的网页承接。[WorkBuddy 企业连接器与技能](../integrations/workbuddy/README.md)

使用 `/mcp` 的 Streamable HTTP JSON 响应。保护资源与授权服务元数据分别位于 `/.well-known/oauth-protected-resource/mcp` 和 `/.well-known/oauth-authorization-server`。资源请求使用 `Authorization: Bearer`，验证本服务受众、作用域、时效和在职状态。 [MCP 授权](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) · [MCP 传输](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

Codex 通过 `/codex/mcp` 使用同一工具集及资料判权。授权发行者为知识库源下的 `/codex`，令牌绑定各自的客户端与资源。Codex 使用预登记公开客户端、精确回环回调和 S256 PKCE，WorkBuddy 沿用独立的机密客户端配置。[Codex 客户端接入](../integrations/codex/README.md)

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
| **AC-01 登录与空间** | 管理员开通本地账号，验证激活、登录、退出、到期和重置。景区 A 与 B 登录后看到不同空间，总部账号看到已授权的集团及景区，兼岗访问分别授予的空间。仅配置管理员可配置且无法读取资料。未绑定来源的员工仍能登录和查用获准的手工资料。 |
| **AC-02 资料与版本** | 同景区受限资料的标题、附件名、历史版本和 Agent 结果受同一资料权限约束。仅有标题权限的员工检索正文特有词时，正文命中、排序和结果数均不受受限正文影响。命中单版本授权的员工只可查用该版本。预览和下载分别验证。 |
| **AC-03 文件管理** | 在已授权目录创建文件夹、上传文件、追加第二版、预览当前版和授权历史版，并下载校验 SHA-256。两个上传会话尝试覆盖同一基准版本时，一个提交成功，另一个收到 `VERSION_CONFLICT`。管理员下架和恢复各有审计。 |
| **AC-04 撤权与关闭** | 分别提交调岗、停用、空间收权、来源账号解绑、资料 ACL 撤销和管理员下架。提交后用旧 Web 会话、旧版本引用、Range、旧搜索候选和 Agent 令牌重试，检查对应权限已收回。停用后刷新、换码也失败。只撤一个来源时，其他获准空间及资料仍可查用。 |
| **AC-05 同步故障** | 模拟下载中断、存储校验失败、事务提交失败、重复事件和纪要延迟。管理页能够定位到产物和阶段，失败重试后最终版本去重，游标后续覆盖完整。 |
| **AC-06 Agent 可用性** | 两个员工用相同问题得到各自获准的引用。引用能定位版本和可用的页码或会议时间。员工从插件打开资料并完成网页上传、下载及预览。 |
| **AC-07 本地留存** | 用已授权样本更换或让来源临时文件链接过期，知识库仍可用自身文件副本提供已授权的预览和下载。后台可按来源对象 ID 和文件指纹对账。 |

### 6.4 自建身份与权限的本地验收

以下为新方案的待验用例。使用独立 PostgreSQL、浏览器、MCP 客户端和六路来源夹具，试点账号与真实平台授权在后续联调核对。

| 对应任务 | 夹具与操作 | 本地通过条件 |
|---|---|---|
| KB-02-T01 自建登录与空间 | 创建同名人员、未激活账号、未绑平台的本地账号及 A／B／集团／兼岗／仅配置管理员账号。测试激活和并发重放、错密与限流、退出、过期、凭据重置、跨站写入、调岗和停用。 | 每人 `user_id` 唯一稳定。一次性凭据只能成功消费一次，错密与不存在账号对外响应一致。跨景区读写被拒，配置权无法读资料。调岗事务提交后旧会话收回 A 并可进入已授 B，停用后旧 Web、MCP 令牌、授权码和刷新全部失效。 |
| KB-02-T02 绑定及来源授权 | 用同一员工绑定四个平台，钉钉和飞书按协作及会议连接各设 ID。再构造跨租户同 ID、待核验映射、重复绑定、改绑、范围撤销和版本 ACL 到期。 | 同连接同 ID 只能核验给一人，跨连接 ID 各自判定。有效绑定但无资料 ACL 的人读不到资料。范围撤销、ACL 到期和解绑后旧链接、索引、Range 与 Agent 引用失权。改绑后新用户须等资料重新获授，其他连接的有效授权可继续使用。 |
| KB-03-T01 迁移与旧凭据 | 从空库及 `0013` 夹具分别升级。后者含现有账号、部门继承、既有私有文件、版本、来源绑定、任务和审计。注入缺失映射和迁移故障。 | 原 UUID、版本、文件 SHA-256 与操作记录可对账；未复核主体保持停用，未转换限制保持关闭。新旧凭据边界清晰，迁移错误可追踪并可重复演练恢复。 |
| KB-05-T02 与 KB-13-T01 Web 和 Agent 联合回归 | 用两个本地账号各自授权 WorkBuddy 流程，查询同一问题并打开引用。使用保留的浏览器会话、令牌和版本地址，复验允许、调岗、停用、来源撤权、下架恢复。 | Web 和 MCP 对应同一用户。每个入口按当前权限返回；被拒绝的 Range 不读 OSS，旧搜索候选和引用无内容泄露。变更与失败证据含追踪号。 |

## 7. 实施拆分与依赖

| 工作包 | 可直接拆出的任务 | 前置依赖 | 完成依据 |
|---|---|---|---|
| **KB-01 来源和权限样本** | 准备宋城获准人员名册、景区角色、停用样本和外部 ID 对照。并行准备六路租户、授权与采集窗口，验证 WorkBuddy 连接器。 | 真实联调需宋城确认人员及授权样本 | 两景区和集团权限样本，以及六路自动、授权导出和阻塞项。 |
| **KB-02 身份与判权** | 实施自建登录和会话、平台账号核验、景区角色及资料版本判权与审计。 | KB-03 的账号与引用迁移。研发和本地验收使用本地夹具。 | AC-01、AC-02、AC-04 的权限校验。 |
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

自建登录、身份绑定、景区及资料授权可先用本地夹具实施。真实试点在取得批准名单、景区角色和平台 ID 对照后，进行开户、授权读写、撤权及 Agent 串联验收。真实采集仍需各来源单独提供授权，另需验证私有 OSS 和 WorkBuddy 环境。

## 8. 评审确认项

| 事项 | 当前方案 | 评审所需资料 |
|---|---|---|
| 开户、人员变更与景区角色 | 知识库负责账号、会话和授权配置。首轮由宋城确认人员和变更单，未来可接人员同步。 | A、B、集团、兼岗、配置管理员样本，确认开通及停用责任人、景区角色和变更时限。 |
| 外部身份与资料授权 | 各连接单独核验外部身份，按资料、版本及动作登记授权。 | 各平台租户和实际使用的人员 ID，至少一组允许、未授权、撤销及重新核验样本。 |
| 来源范围和导出能力 | 以每路获授权的群、目录、会议、历史窗口和产物清单为准。 | 各租户样本、授权依据、后台同步可用接口、实际速率与历史边界。 |
| Agent 宿主与资料用途 | 默认 WorkBuddy Enterprise，通过逐用户 OAuth 访问，正文摘录按资料授权发送。 | 宋城企业版开通情况、连接器可用性和允许进入宿主模型的资料范围。 |
| 留存、删除与服务目标 | 先下架后按规则清理。宋城权限生效时间与各来源撤权时效分别验收。 | 原件与版本留存期、回收期、保留锁流程、文件容量及撤权生效时限。 |
