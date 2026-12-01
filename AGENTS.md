# 宋城企业知识库工程说明

## 宋城试点身份与权限分工

- 一期试点采用知识库自建账号和本地景区角色。宋城组织管理员确认开户名单、调岗和停用，知识库管理员执行并审计。后续人员接口可提供名单变更。
- 员工以稳定的本地 `user_id` 绑定经核验的各平台租户人员 ID。来源凭据授权采集，资料 ACL、版本和景区角色共同决定查用。Web 和 Agent 使用同一本地主体。
- 默认入口已接自建开户、Web 会话、跨平台账号绑定、景区与集团授权、资料策略与来源 ACL 写入，以及 WorkBuddy 的搜索、引用、上传和资料管理入口。下文的钉钉 OAuth、通讯录同步及部门角色绑定描述 `0013` 旧夹具基线。新表、接口和验收条件见 [一期技术方案](docs/phase-1-technical-design.md) 和 [一期任务清单](docs/phase-1-task-list.md)。

## 技术栈与入口

- 后端使用 Python 3.12+、FastAPI 和 Psycopg。`uv.lock` 锁定依赖，`app/main.py` 提供服务工厂和 `/healthz`。
- 自建 Web 会话与登录在 `app/local_auth.py`，账号管理在 `app/local_accounts.py`。`/kb/login` 和 `/kb/admin/users` 使用本地会话。激活与重置密码须为 8 至 128 个字符，使用 Argon2id 散列。认证凭据摘要落库，登录和激活使用 `0017` 的 PostgreSQL 频控桶。重置和停用与凭据撤销及审计同事务提交。
- 自建来源绑定在 `app/local_source_links.py`。写入校验平台、租户和有效账号，撤销与来源 ACL 清理、历史撤销记录、审计和事件同事务提交。自建资料接入使用 `ItemAccess` 的本地来源身份模式，旧连接映射的撤销保护延续到发布件。
- 自建用户空间配置在 `app/local_spaces.py`，按用户修订号原子更新景区和集团角色。`/api/v1/me` 和只读目录共用 `app/space_access.py` 的本地授权查询。`0020` 为个人空间保存唯一的本地用户所有者。`POST /api/v1/me/personal-space` 在首次进入时创建并审计，个人目录的读写权限仅来源于所有者。已撤销和停用空间不参与核权，系统配置权独立于资料读取权。
- `0021` 新增模块权限目录、模板、员工策略及明细。`app/module_permissions.py` 提供系统管理员配置接口，`app/module_access.py` 在 Web、Agent、上传后台按当前策略检查模块。模板套用写入员工快照，与审计同事务。模块权限与空间角色、个人所有权和来源 ACL 同时生效。`/api/v1/me` 提供当前账号的生效模块，业务开关可独立配置，系统管理员保有配置恢复入口。现状及上线缺口见 [一期完整性复核](docs/phase-1-completeness-review.md)。
- 钉钉网页 OAuth 适配在 `app/dingtalk.py`，会话与回调在 `app/web_auth.py`。组织及员工使用 `(corp_id, ding_user_id)` 校验，认证凭据仅以摘要落库。集成测试显式注入钉钉响应夹具。
- 钉钉通讯录适配在 `app/org_directory.py`，由 `python -m app.org_sync` 独立排程。同步完整读取授权目录，按差异写入，首次及每 24 小时全量对账。组织、会话撤销和快照成功审计同事务提交。身份访问使用最新已提交快照，最长有效期为 15 分钟。
- 空间判权和绑定配置在 `app/space_access.py`。`/api/v1/me` 读取当前组织快照与生效的最高空间角色。`SYSTEM_ADMIN` 授予配置权。绑定创建、更新及撤销使用独立的空间授权记录，并与幂等结果和审计同事务提交。
- 资料、版本、来源撤权和目录路径判权在 `app/item_access.py`。文件、搜索和 Agent 调用在同一请求事务内先判权，再读取标题、正文或文件对象。`app/policy_routes.py` 和 `app/source_acl.py` 使用现行空间管理员角色保存资料策略和逐版本 ACL。授权、版本状态、审计、幂等结果及变更事件同事务提交。
- `app/item_web_access.py` 统一建立 Web 目录、搜索和文件网关的会话与判权上下文。搜索游标绑定当前会话，每个后续请求重新检查权限。下载和预览产物在返回文件头或打开私有对象前核对版本和相应操作，包括 HEAD 与 Range。
- `app/catalog.py` 提供空间、目录、资料和版本接口。目录先按当前授权筛选，再按名称键与 ID 分页；新建文件夹用数据库同级唯一索引，并与创建审计、幂等结果同事务提交。
- PostgreSQL 16+ 保存组织、权限、版本、来源和任务记录。迁移 SQL 位于 `db/migrations`，执行入口为 `python -m app.migrate`。
- 后台进程用 `python -m app.worker` 运行显式注册的同步处理器。生产者在业务事务内调用 `app.outbox.enqueue` 和 `app.audit.append_audit`。处理器使用 worker 提供的连接，业务数据库写入与有效租约的完成状态同事务提交。
- 私有 OSS 用于原件和预览文件。宋城测试桶及服务身份的真实权限验证由任务清单跟踪。
- 原件上传经过 `app/uploads.py`、`app/object_storage.py` 和 `app/upload_worker.py`。浏览器签名只指向暂存对象。校验任务在关联最终对象与资料版本前复核当前本地账号、空间角色、目录及基准版本，并核对长度、格式及 SHA-256。身份迁移后排队的旧身份任务记录失败原因。
- `app/web/sha256-worker.mjs` 用随项目部署的 `js-sha256` 逐块计算整份文件指纹，每次最多读取 4 MiB。`app/web/kb.js` 在原标签页保存分片回执，按员工、位置、文件和摘要绑定续传会话。每次重试为当前分片重新签名，失败原因和追踪号显示在页面。
- `app/upload_cleanup.py` 排队回收到期上传的暂存件和未完成分片。文件 worker 执行前核对会话、桶、暂存键和引用，保留仍可继续校验的上传。
- `app/object_inventory.py` 只读核对 `final/` 与 `kb_blob`，报告超过指定时长的未登记对象。已登记对象的原始字节校验在 `app/pilot_restore.py`。
- `app/file_gateway.py` 按版本分别校验下载和预览权限。后台转换器在 `app/preview_worker.py`，预览通过任务提交后由授权文件流返回。
- `app/item_lifecycle.py` 和 `app/publications.py` 提供资料发布、下架、恢复与空间审计。`app/purge_worker.py` 仅清理已到期且未被保留的资料，删除 OSS 对象前重新核对引用。
- 浏览器入口为 `/kb`，自建账号模式下进入 `/kb/workspace`。个人资料位于 `/kb/workspace?view=personal`，可在工作台中上传、搜索和管理个人目录。个人资料只参加明确限定个人空间的 Web 搜索，来源采集、跨空间发布和 Agent 工具均拒绝个人空间。我的账号位于 `/kb/account`，通过工作台右上角进入。静态文件位于 `app/web/`。网页和深链复用现有 Web 会话与 API，根据服务端返回的空间角色、资料动作和版本动作展示操作。收藏只在当前浏览器按本地用户 UUID 保存资料 ID，打开收藏时重新向服务端请求当前获准的资料。`kb-ui.js` 提供 Reicon 图标和多级操作菜单。Geist 字体与 Reicon 图标由同源静态路径白名单提供。
- `app/search_index.py` 建立标题和正文索引，`app/search.py` 在同一 PostgreSQL 快照按资料及版本授权完成查询和摘录。索引可能滞后，实时权限继续决定命中、排序和内容返回。
- WorkBuddy 逐员工授权在 `app/workbuddy_auth.py`，默认使用自建账号。授权码、令牌及刷新凭据只存摘要。`app/mcp_api.py` 按当前账号、令牌受众和作用域判权，空间查询复用 Web 有效角色，资料读取使用 `AGENT_READ`。网页链接继续按当前会话判权，上传及资料管理进入 `/kb/workspace`。企业连接器配置和技能源文件见 [WorkBuddy 接入说明](integrations/workbuddy/README.md)。
- Codex 启用后通过 `/codex/mcp` 复用同四个工具和自建员工账号。`CodexConfig` 使用独立的 OAuth 发行者和受众，要求预登记公开客户端、精确的回环回调及 S256 PKCE。搜索游标签名密钥留在服务端。本机私有插件提供 `/kb` 图形入口并复用已授权的 MCP 连接。客户端配置与私有插件模板见 [Codex 接入说明](integrations/codex/README.md)。
- 来源配置在 `app/source_scopes.py`，统一适配契约在 `app/source_contract.py`。采集范围保存明确外部 ID、目标空间和批准窗口，连接仅存密钥引用。连接和范围的修订号供采集任务复核。
- 自建账号登录后的「采集工作台」进入 `/kb/workspace?view=jobs`。`app/ingest_routes.py` 提供采集发起、授权导入、任务查看和定向重试。系统管理员配置来源和重试，空间管理员导入并审核所属空间的来源版本。`app/web/kb-ingest.js` 绑定连接和范围修订号提交采集与导入，同一表单请求重试沿用幂等键。
- `app/ingest.py`、`app/ingest_archive.py` 持久化采集发现、游标、原件与来源版本。`app/authorized_imports.py` 支持授权导入，`app/source_acl.py` 将明确的来源 ACL 关联到已归档版本。`app/ingest_ops.py` 将耗尽的队列任务与归档状态对账并记录告警。
- 来源采集处理器在 `app/source_worker.py`。钉钉协作和听记使用已授权的官方 DWS 账号配置，飞书使用企业自建应用，腾讯会议使用企业自建应用 AK/SK 与短期 STS 票据，企业微信使用官方 C SDK 和按版本配置的 RSA 私钥。录制与微盘取件由 `app/remote_media.py` 校验精确 HTTPS 主机，微盘在该主机附一次性下载 Cookie。各渠道归档后均需核验用户级来源授权才开放查用。
- `deploy/compose.pilot.yaml` 运行自建账号 API 和两组后台 worker。旧部署升级前先停掉旧版 `org-sync`。`app/pilot_bootstrap.py --local-spaces` 校验并审计批准的空间初始化，`app.local_accounts` 负责首位配置管理员开户。`app/source_schedule.py` 按批准范围排程，`app/pilot_restore.py` 核对恢复后的对象字节。部署和回滚见 [试点部署手册](docs/phase-1-pilot-runbook.md)。
- `deploy/compose.source-ops.yaml` 可单独启用来源运维进程 `app.source_maintenance`。进程按批准清单排程与对账，增量发现最终失败后保留游标并等待同窗口人工补跑。`0019` 持久化告警和确认状态，日志以固定告警 ID 与追踪号关联值班处理记录。
- 本地配置和验证命令见 [README](README.md)。业务和任务以 [一期技术方案](docs/phase-1-technical-design.md) 和 [一期任务清单](docs/phase-1-task-list.md) 为准。

## 实施约束

1. 失败要显式返回并留下原因。迁移、权限、入库和重试的关键步骤记录可追踪的编号、阶段和结果，日志只记录排障所需信息。
2. 修复前先定位根因。涉及事务、幂等和权限的修复要验证正常链路及对应失败路径。
3. 已执行的迁移保留原文件，通过新版本向前修改。迁移 SQL 由执行器管理事务，校验和按 UTF-8 及统一换行计算。
   Outbox 使用持久化追踪号和业务去重键。后台任务审计和日志使用编号、状态和稳定错误码，业务正文在约定的任务负载中传递。
4. 大规模重构和实验性改动在独立分支进行。关键技术栈、业务范围或入口有变化时同步更新本文件。
5. 真实来源和用户权限的通过状态需要用授权环境验证。阻塞、已通过的本地验证和真实验收结果在一期任务清单记录证据。
