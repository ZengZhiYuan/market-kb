# 宋城企业知识库工程说明

## 宋城试点身份与权限分工

- 宋城后端提供登录态、当前员工身份和权限的接口。知识库负责接入接口，在目录、搜索、文件和 Agent 请求中按宋城返回的权限执行授权。接口地址、调用方式、权限粒度和撤权生效方式待双方确认。
- 当前仓库的钉钉 OAuth、通讯录同步和空间绑定是已验证的本地实现。宋城试点的身份与权限联调以宋城后端接口契约为准。
- 宋城提供的《从钉钉通讯录添加宋城客户端用户》描述管理中台的选人、开户和客户端角色分配。景区映射填写版对应本次选人联调，景区资料的查用范围由双方根据正式权限接口另行核对。

## 技术栈与入口

- 后端使用 Python 3.12+、FastAPI 和 Psycopg。`uv.lock` 锁定依赖，`app/main.py` 提供服务工厂和 `/healthz`。
- 钉钉网页 OAuth 适配在 `app/dingtalk.py`，会话与回调在 `app/web_auth.py`。组织及员工使用 `(corp_id, ding_user_id)` 校验，认证凭据仅以摘要落库。集成测试显式注入钉钉响应夹具。
- 钉钉通讯录适配在 `app/org_directory.py`，由 `python -m app.org_sync` 独立排程。同步完整读取授权目录，按差异写入，首次及每 24 小时全量对账。组织、会话撤销和快照成功审计同事务提交。身份访问使用最新已提交快照，最长有效期为 15 分钟。
- 空间判权和绑定配置在 `app/space_access.py`。`/api/v1/me` 读取当前组织快照与生效的最高空间角色。`SYSTEM_ADMIN` 授予配置权。绑定创建、更新及撤销使用独立的空间授权记录，并与幂等结果和审计同事务提交。
- 资料、版本、来源撤权和目录路径判权在 `app/item_access.py`。文件、搜索和 Agent 调用在同一请求事务内先判权，再读取标题、正文或文件对象。`app/policy_routes.py` 提供资料策略与来源身份核验，状态、审计、幂等结果及失权通知同事务提交。
- `app/catalog.py` 提供空间、目录、资料和版本接口。目录先按当前授权筛选，再按名称键与 ID 分页；新建文件夹用数据库同级唯一索引，并与创建审计、幂等结果同事务提交。
- PostgreSQL 16+ 保存组织、权限、版本、来源和任务记录。迁移 SQL 位于 `db/migrations`，执行入口为 `python -m app.migrate`。
- 后台进程用 `python -m app.worker` 运行显式注册的同步处理器。生产者在业务事务内调用 `app.outbox.enqueue` 和 `app.audit.append_audit`。处理器使用 worker 提供的连接，业务数据库写入与有效租约的完成状态同事务提交。
- 私有 OSS 用于原件和预览文件。宋城测试桶及服务身份的真实权限验证由任务清单跟踪。
- 原件上传经过 `app/uploads.py`、`app/object_storage.py` 和 `app/upload_worker.py`。浏览器签名只指向暂存对象，校验任务通过长度、格式及 SHA-256 核验后才关联最终对象与资料版本。
- `app/web/sha256-worker.mjs` 用随项目部署的 `js-sha256` 逐块计算整份文件指纹，每次最多读取 4 MiB。`app/web/kb.js` 在原标签页保存分片回执，按员工、位置、文件和摘要绑定续传会话。每次重试为当前分片重新签名，失败原因和追踪号显示在页面。
- `app/upload_cleanup.py` 排队回收到期上传的暂存件和未完成分片。文件 worker 执行前核对会话、桶、暂存键和引用，保留仍可继续校验的上传。
- `app/object_inventory.py` 只读核对 `final/` 与 `kb_blob`，报告超过指定时长的未登记对象。已登记对象的原始字节校验在 `app/pilot_restore.py`。
- `app/file_gateway.py` 按版本分别校验下载和预览权限。后台转换器在 `app/preview_worker.py`，预览通过任务提交后由授权文件流返回。
- `app/item_lifecycle.py` 和 `app/publications.py` 提供资料发布、下架、恢复与空间审计。`app/purge_worker.py` 仅清理已到期且未被保留的资料，删除 OSS 对象前重新核对引用。
- 浏览器入口为 `/kb`，静态文件位于 `app/web/`。网页和深链复用现有 Web 会话与 API，根据服务端返回的空间角色、资料动作和版本动作展示操作。`kb-ui.js` 提供 Reicon 图标和多级操作菜单。Geist 字体与 Reicon 图标由同源静态路径白名单提供。
- `app/search_index.py` 建立标题和正文索引，`app/search.py` 在同一 PostgreSQL 快照按资料及版本授权完成查询和摘录。索引可能滞后，实时权限继续决定命中、排序和内容返回。
- WorkBuddy 逐员工授权在 `app/workbuddy_auth.py`，授权码、令牌、续期凭据只存摘要。`app/mcp_api.py` 每个请求按令牌受众、作用域和实时员工状态验证，通过后复用资料判权服务。
- 来源配置在 `app/source_scopes.py`，统一适配契约在 `app/source_contract.py`。采集范围保存明确外部 ID、目标空间和批准窗口，连接仅存密钥引用。连接和范围的修订号供采集任务复核。
- `app/ingest.py`、`app/ingest_archive.py` 持久化采集发现、游标、原件与来源版本。`app/authorized_imports.py` 支持授权导入，`app/source_acl.py` 将明确的来源 ACL 关联到已归档版本。`app/ingest_ops.py` 将耗尽的队列任务与归档状态对账并记录告警。
- 来源采集处理器在 `app/source_worker.py`。钉钉协作和听记使用已授权的官方 DWS 账号配置，飞书使用企业自建应用，腾讯会议使用企业自建应用 AK/SK 与短期 STS 票据，企业微信使用官方 C SDK 和按版本配置的 RSA 私钥。录制与微盘取件由 `app/remote_media.py` 校验精确 HTTPS 主机，微盘在该主机附一次性下载 Cookie。各渠道归档后均需核验用户级来源授权才开放查用。
- `deploy/compose.pilot.yaml` 运行候选容器、组织同步和两组后台 worker。`app/pilot_bootstrap.py`、`app/source_schedule.py` 和 `app/pilot_restore.py` 分别初始化已批准的景区与系统管理员、按批准范围排程、核对恢复后的对象字节。配置在 [试点部署手册](docs/phase-1-pilot-runbook.md) 维护。
- 本地配置和验证命令见 [README](README.md)。业务和任务以 [一期技术方案](docs/phase-1-technical-design.md) 和 [一期任务清单](docs/phase-1-task-list.md) 为准。

## 实施约束

1. 失败要显式返回并留下原因。迁移、权限、入库和重试的关键步骤记录可追踪的编号、阶段和结果，日志只记录排障所需信息。
2. 修复前先定位根因。涉及事务、幂等和权限的修复要验证正常链路及对应失败路径。
3. 已执行的迁移保留原文件，通过新版本向前修改。迁移 SQL 由执行器管理事务，校验和按 UTF-8 及统一换行计算。
   Outbox 使用持久化追踪号和业务去重键。后台任务审计和日志使用编号、状态和稳定错误码，业务正文在约定的任务负载中传递。
4. 大规模重构和实验性改动在独立分支进行。关键技术栈、业务范围或入口有变化时同步更新本文件。
5. 真实来源和用户权限的通过状态需要用授权环境验证。阻塞、已通过的本地验证和真实验收结果在一期任务清单记录证据。
