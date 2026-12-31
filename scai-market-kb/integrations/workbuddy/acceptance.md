# WorkBuddy 与 Codex 试点验收记录

本文记录任务 14（现有 MCP 工具的授权、搜索和上传能力）的配置边界、自动核对项和实机验收模板。**当前仓库环境没有可安装的 WorkBuddy 个人版/企业版客户端，也没有已配置的隔离 PostgreSQL 测试库，因此实机核对尚未执行；下表中的客户端版本、测试员工和追踪号留待具备真实宿主环境后填写，不能把自动化用例或接口返回成功当作实机通过。**

## 1. 配置与入口边界

### WorkBuddy

| 配置项 | 要求 |
|---|---|
| 环境变量 | `WORKBUDDY_CLIENT_ID`、`WORKBUDDY_CLIENT_SECRET`、`WORKBUDDY_REDIRECT_URI`，以及 `KB_PUBLIC_ORIGIN` |
| 客户端密钥 | 至少 24 个字符；与网页本地助理使用的 `KB_WORKBUDDY_LOCAL_CLIENT_ID/SECRET/KEY` 完全分开，未配置 WorkBuddy 变量时 `WorkBuddyConfig.from_env()` 返回空，不会回落到本地助理配置 |
| 回调地址 | 必须与配置完全一致；仅允许 HTTPS 或回环 HTTP。不能带 `code`、`state`、`error`、`iss` 查询参数、片段、用户信息或非可打印字符 |
| 公共源/受众 | 公共源为 `KB_PUBLIC_ORIGIN`；受众为 `{公共源}{部署前缀}/mcp`，授权请求 `resource` 和令牌请求都必须与受众一致 |
| PKCE | 默认要求 PKCE；`WORKBUDDY_REQUIRE_PKCE=true/false`，启用时只接受 `code_challenge_method=S256`，验证器 43–128 位合法字符 |
| 客户端认证 | `client_secret_basic` 和 `client_secret_post`（取其一，不能同时传） |
| 授权范围 | 只读 `knowledge.read`；同时勾选上传时同意页和令牌返回 `knowledge.read knowledge.upload`，不能只申请上传而不带只读范围 |
| 入口 | `{公共源}{部署前缀}/mcp`；受保护资源元数据 `{公共源}{部署前缀}/.well-known/oauth-protected-resource/mcp`；授权服务器元数据 `{公共源}{部署前缀}/.well-known/oauth-authorization-server` |
| 客户端模块 | 本地账号必须开通 `workbuddy` 模块，否则授权页/令牌/每次 MCP 请求均返回权限不足；上传操作还会另外核验 `upload` 模块和空间写权限 |

### Codex（独立入口）

Codex 使用同一套 OAuth/MCP 实现，但必须作为独立连接器配置，不能与 WorkBuddy 共用客户端编号、回调地址、受众或 `KB_WORKBUDDY_LOCAL_*`。

| 配置项 | 要求 |
|---|---|
| 环境变量 | `CODEX_MCP_CLIENT_ID`、`CODEX_MCP_CURSOR_SECRET`、`CODEX_MCP_REDIRECT_URI`，以及 `KB_PUBLIC_ORIGIN` |
| 回调地址 | 精确为 `http://127.0.0.1:<端口>/callback`（仅回环 IPv4，路径和查询固定） |
| PKCE | 强制启用 S256，不能关闭 |
| 客户端认证 | `none`（本地回环回调；令牌交换和撤销只校验 `client_id`，不接受客户端密钥） |
| 路径前缀 | 不设置 `KB_URL_PREFIX`（使用独立公共源根路径；设置部署前缀时 `create_app` 会拒绝启用 Codex 元数据发现） |
| 元数据与入口 | 元数据 `/.well-known/oauth-authorization-server/codex`、`/.well-known/oauth-protected-resource/codex/mcp`；MCP 入口 `/codex/mcp`；上传代理 `/codex/agent/...` |
| 客户端模块 | 必须开通 `codex` 模块（上传工具还要求 `upload` 模块）；未启用 WorkBuddy 时根 `/mcp` 返回 503，不会借用 Codex 配置 |

## 2. 工具集合与授权

只读授权（令牌仅含 `knowledge.read`，员工有 `workbuddy` 或 `codex` 模块）时 `tools/list` 仅列出 4 个只读工具：

- `list_knowledge_spaces`
- `search_knowledge`
- `get_knowledge_excerpt`
- `open_knowledge_page`

同时满足“本地账号模式 + 令牌含 `knowledge.upload` + 员工有对应 Agent 模块”时，再增加 `app/agent_upload_tools.py` 中 `OPERATIONS` 的 7 个上传工具（共 11 个）：

- `list_upload_tags`
- `get_upload_naming_rule`
- `start_knowledge_upload`
- `sign_upload_parts`
- `finish_knowledge_upload`
- `get_upload_status`
- `decide_upload_tag`

说明：任务 16 的连续阅读只读试点工具 `read_knowledge_document` 默认不在工具列表中声明，只有在服务端显式配置 `KB_AGENT_DOCUMENT_READ_PILOT=true` 时才出现并可调用；默认的现有只读 4 个工具与上传 7 个工具集合不变。任务 17 的 `knowledge.manage` 范围和管理工具同样默认关闭，需显式设置 `KB_AGENT_KNOWLEDGE_MANAGE_PILOT=true` 并在 OAuth 同意页单独授权，详见 `action-matrix.md`。

工具发现和实际执行分别独立判权：

- 只读令牌调用上传工具会作为未知工具拒绝（`-32602`）。
- 上传工具被列出后撤销 `upload` 模块，`tools/call` 返回 `MODULE_FORBIDDEN` 工具错误。
- 撤销 `workbuddy`/`codex` 模块后，即使是已发现的只读工具，下一次调用也返回 `403 insufficient_scope`。
- 上传工具分别使用固定创建键与完成请求键（`key` 参数映射为 `Idempotency-Key`），同一键重试返回原结果。

## 3. 自动核对（代码层面）

`tests/test_mcp_capabilities.py` 验证：

- WorkBuddy/Codex 环境变量解析、密钥长度、回调与公共源校验、PKCE 默认值、Codex 精确回调和 `none` 客户端认证、授权请求参数/受众/状态/范围校验和 S256 校验。
- WorkBuddy 与 Codex 元数据、受保护资源元数据、无令牌 401 `WWW-Authenticate` 挑战、错误 Origin 拒绝。
- `initialize → notifications/initialized（202）→ tools/list → tools/call` 流程：只读 4 个工具、上传授权增加 7 个工具并与 `TOOLS`/`OPERATIONS` 集合逐项比对。
- 撤权场景（列出工具后撤销模块仍拒绝执行）、个人空间拒绝、错误受众、过期/撤销/错误客户端令牌、缺范围令牌。
- 未配置隔离库时数据库用例全部跳过；本地只运行了不依赖数据库的配置静态用例（3 项），数据库集成用例（5 项）需要在设置 `TEST_IDENTITY_ADMIN_DATABASE_URL` 指向隔离 PostgreSQL 的管理员连接后执行：

```bash
./.venv/Scripts/python.exe -m unittest tests.test_mcp_capabilities -v
./.venv/Scripts/python.exe -m tests.run_kb_checks
```

## 4. 实机核对记录（待执行）

> 以下每一行在真实客户端完成“安装 → 登录/授权 → 只读调用 → 上传（如支持） → 撤权”流程后填写。当前全部标记为未执行/阻塞，不能据此放行。

| 客户端 | 客户端版本 | 分发方式 | 连接路径 | 测试员工 | 工具集合 | 实际调用结果 | 撤权结果 | 追踪号 | 结论/阻塞 |
|---|---|---|---|---|---|---|---|---|---|
| WorkBuddy 个人版 | 待记录 | 待记录（个人安装包/应用市场以实际宿主为准） | 待记录（`{origin}{prefix}/mcp`） | 待记录 | 待核对（预期只读 4 / 含上传 11） | 未执行 | 未执行 | 无 | 阻塞：当前环境无 WorkBuddy 个人版客户端与隔离测试库，实机验收未开始 |
| WorkBuddy 企业版 | 待记录 | 待记录（企业分发以实际管理员配置为准） | 待记录（`{origin}{prefix}/mcp`） | 待记录 | 待核对（预期只读 4 / 含上传 11） | 未执行 | 未执行 | 无 | 阻塞：当前环境无 WorkBuddy 企业版客户端/企业租户与隔离测试库，实机验收未开始 |
| Codex | 待记录 | 待记录 | 待记录（`{origin}/codex/mcp`，根域发现） | 待记录 | 待核对（预期只读 4 / 含上传 11） | 未执行 | 未执行 | 无 | 阻塞：当前环境无 Codex 宿主与隔离测试库，实机验收未开始 |

### 每版实机核对步骤清单

1. **安装与登录**：个人版、企业版各独立安装并登录；记录客户端版本号、安装来源、操作系统、连接入口与是否设置部署前缀；确认 `KB_WORKBUDDY_LOCAL_*` 未被用作外部客户端配置。
2. **只读工具演示**：
   - 用 `list_knowledge_spaces` 获取可用景区/集团空间 ID（在景区与集团各放一份不同内容的同名文件）。
   - 按空间调用 `search_knowledge` 查找同名文件，记录两个命中的 `itemId`、`versionId` 和引用路径；确认只返回当前员工有权查用的空间。
   - 用 `get_knowledge_excerpt` 按段号、页码或会议时间定位摘录，核对内容与版本引用一致。
   - 用 `open_knowledge_page` 打开原版本/空间网页入口，确认网页再次判权；记录返回的 `url`/`path`。
3. **上传与命名（有上传授权时）**：
   - 用 `list_upload_tags` 读取目标空间标签库，用 `get_upload_naming_rule` 读取模板与 `fieldRules`，按 `agent` 字段说明提取取值并提交 `namingValues`/`namingRevision`。
   - 用 `start_knowledge_upload` 固定创建键提交；按签名 PUT 文件或先用 `sign_upload_parts` 分片并保存 ETag。
   - 用 `finish_knowledge_upload` 固定完成键提交；用 `get_upload_status` 查询入库和标签建议；记录新标签名称、理由，向员工确认后分别以 `accept=true/false` 调用 `decide_upload_tag`，核对仅上传人可决定。
   - 若当前客户端不能直接上传，确认 `open_knowledge_page` 网页入口可用，并在记录中单列“仅网页上传”限制，不放宽协议或授权。
4. **反例与撤权**：
   - 指向个人空间、错误受众、过期令牌、已撤销令牌、错误客户端或缺失模块，记录实际错误码、HTTP 状态和追踪号；确认未发生数据写入或越权读取。
   - 在工具列表已缓存的情况下撤销 `workbuddy`/`codex` 模块或 `upload` 模块，随后再次 `tools/call`，确认仍被服务端拒绝。
   - 记录令牌撤销（`/oauth/revoke`）后旧令牌失效的结果。
5. **每版证据**：客户端版本、分发方式、连接路径、测试员工（仅记录受控编号/姓名代码，不记录令牌或密钥）、工具集合、各步骤实际调用结果、撤权结果及每次 `traceId`；无法完成时只记录实际阻塞点和界面/握手差异，另行评估适配，不降低回调、PKCE、受众或模块校验。

### 当前限制与未验证项

- 个人版、企业版实机安装/登录、同名文件演示、摘录回跳、原件打开、分片上传、标签确认和撤权均未在当前环境执行，原因：缺少真实客户端安装、企业租户、隔离 PostgreSQL 与测试对象存储。
- 无法确认宿主侧边栏/选择事件能力；如宿主不支持直接上传或指定引用，先记录阻塞点，不修改 OAuth 回调和授权边界。
- 自动核对只在具备隔离数据库的环境给出数据库流程结果；本轮仅静态配置测试有本地执行证据，数据库集成用例为未执行，详见进度文档。
