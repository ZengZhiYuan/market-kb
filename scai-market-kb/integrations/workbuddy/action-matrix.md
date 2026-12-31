# 对话内资料管理动作矩阵（任务 17）

本文件对应 `knowledge.manage` 独立授权与一次性批准试点。第一版仅开放以下 3 个动作，全部复用网页目录写操作的权限判断与写函数；未获员工在独立可信网页页面确认时不执行写入。批量移动、发布、删除、恢复、权限调整及个人空间资料操作不在试点范围，继续留在网页完成。

## 1. 授权与开关

- OAuth 独立范围：`knowledge.manage`。必须由员工在同意页单独确认；它与 `knowledge.read` 一同授予（可同时带 `knowledge.upload`），旧只读令牌或原上传令牌不会自动获得该范围。
- 环境开关：`KB_AGENT_KNOWLEDGE_MANAGE_PILOT=true` 时才在 OAuth 元数据 `scopes_supported`、同意页文案和 MCP `tools/list` 中声明 `knowledge.manage` 与 `prepare_knowledge_action` / `execute_knowledge_action`；关闭后 MCP 新工具不可发现也不可调用，网页目录操作、现有查询和授权上传保持原样。
- 工具发现还要求当前令牌实际包含 `knowledge.manage`；只读令牌和上传令牌既看不到也调不动新工具（实际调用返回 `insufficient_scope`）。
- 员工还必须开通对应客户端模块（`workbuddy` 或 `codex`）及动作模块：`create_folder`、`rename`、`move`（由权限页的“新建、重命名和移动”展开）。
- 整个链路只支持本地账号身份；`workbuddy`/`codex` 外部连接器走本地 OAuth 同意流程，不混用旧钉钉适配器或 `KB_WORKBUDDY_LOCAL_*`。

## 2. 动作矩阵

| 动作 | 工具参数（`prepare_knowledge_action`） | 原 Web 模块 | 复用的业务检查与写函数 | 来源/资料限制 | 确认时固定的信息 | 确认页面展示 | 执行后撤销/失败处理 |
|---|---|---|---|---|---|---|---|
| 新建目录 `create_folder` | `action=create_folder`、`space_id`、可选 `parent_id`、`title` | `create_folder`（`require_module` 与 `lock_item_web_actor(module="create_folder")` 一致） | `folder_title()` 规范化名称；`require_folder_creation()`；`lock_folder_destination()`；`store_folder()` | 仅集团/景区等企业空间；父目录必须是同空间继承权限、可手工写目录；根目录需空间管理员；个人空间、带来源/发布副本的目录不可用 | 空间、父目录 ID、父目录修订号（根目录为 0）、NFC 规范化标题及 `nameKey`；`target_revision` 存父目录修订号 | 空间、父目录、规范化名称、父目录修订号、到期时间、摘要、批准编号 | 模块/空间权限撤销、父目录被改名/移动导致修订变化、同名冲突、父目录或空间停用均拒绝；取消、超时或已消费后不可执行 |
| 重命名 `rename` | `action=rename`、`item_id`、`title`（新名称）；可选 `space_id` | `rename` | `folder_title()` 标题校验与规范化；`access.require_manual_write()` 手工写权限；`lock_folder_destination()` 锁空间；`update_item()`；文档改名同步 `update_title_terms()` | 仅同空间手工可写继承目录/资料；`SOURCE` 来源资料、发布副本、带派生版本的资料、个人空间均不可执行 | 原资料 ID、当前版本 ID、资料修订号、原父目录、原名/原 `nameKey`、新标题/新 `nameKey`；`target_revision` 存资料修订号 | 原名称、新名称、资料位置、当前版本、资料修订号、到期时间、摘要、批准编号 | 确认后资料被改名/移动/追加版本（修订号或版本变化）、权限撤销、模块撤销、来源策略变化均拒绝；重新准备新批准 |
| 同空间移动 `move` | `action=move`、`item_id`、必填可空 `target_parent_id`（`null` 表示根目录）；可选 `space_id` | `move` | `validate_move()`（含目录循环、继承权限边界、`require_folder_creation()`）；`access.require_manual_write()`；`lock_folder_destination()` 锁空间；按 ID 排序锁源/目标父目录和资料行；`update_item()` | 仅同一企业空间内继承权限且手工可写的目录/资料；不允许跨空间、来源资料、发布副本、派生版本、个人空间 | 资料 ID、当前版本 ID、原位置、目标目录、资料修订号、源/目标父目录修订号、受影响后代数量、原名称；`target_revision` 存资料修订号 | 源目录、目标目录、资料标题与版本、资料及目录修订号、受影响后代数量、到期时间、摘要、批准编号 | 确认后资料或源/目标目录修订变化、后代数变化（影响范围变化）、资料移动/版本变化、权限或模块撤销、跨空间目标均拒绝；取消、超时、已消费不可执行 |

## 3. 批准、确认与执行流程

1. **准备**：助理调用 `prepare_knowledge_action`（需 `knowledge.manage`、客户端模块和动作模块）。服务端只做权限/参数校验并写入 `agent_action_approval` 待确认记录，返回 `approvalId`、`status=PENDING_CONFIRMATION`、规范化 `params`、`targetRevision`、`digest`、`expiresAt`（默认 600 秒）和 `confirmationPath=/kb/actions/<approvalId>`；**准备阶段不写业务数据**。
2. **本人确认**：员工在已登录本人账号的网页打开确认页面 `/kb/actions/<approvalId>`（或调用同一网页会话接口 `GET /api/v1/agent-actions/{id}`、`POST /api/v1/agent-actions/{id}/confirm`、`POST /api/v1/agent-actions/{id}/cancel`）。接口使用员工网页会话、Origin 与 CSRF 校验；只有批准所属员工可查看、确认或取消。MCP **不提供**任何代确认工具，只读/上传令牌均不能确认。
3. **执行**：助理调用 `execute_knowledge_action`，只接受 `approval_id` 与 `request_key`（1–128 个可见 ASCII 非空格字符）。服务端在独立可写事务中重新核验令牌范围、客户端编号/模块、员工模块、空间与手工写权限，然后锁定批准行；只有已确认、未取消、未过期且摘要一致的批准才进入目标修订校验与写入。
4. **一次性与重放**：
   - 业务写入、批准消费（`consumed_at`/`consumed_key`/`result`）和审计在同一事务提交；任一检查或写入失败全部回滚，批准保持未消费。
   - 同一批准同一请求键重放返回第一次成功结果，不重复写入；同一批准不同请求键返回冲突；并发请求由批准行锁串行化，最多成功一次。
   - 已成功执行的同键重放在批准过期后仍返回原结果；未执行的过期/取消/未确认批准拒绝执行。
5. **目标或参数变化**：批准保存规范化参数与内容 SHA-256 摘要；执行时重新计算摘要并比对目标修订、版本、父目录、标题及移动影响范围。确认后更换目标、修改参数、更换客户端、撤权或撤模块均终止执行。
6. **审计**：准备、确认、取消、执行分别记录 `AGENT_ACTION_PREPARE`、`AGENT_ACTION_CONFIRM`、`AGENT_ACTION_CANCEL`、`AGENT_ACTION_EXECUTE` 审计（员工身份、批准编号、动作、摘要/结果）；不记录令牌或正文。

## 4. 关闭试点与撤销办法

- 撤销某员工的能力：在账号模块权限中移除 `create_folder`/`rename`/`move` 或 `workbuddy`/`codex`；在 OAuth 撤销端点撤销 MCP 令牌；在空间角色中移除写权限。
- 取消未执行批准：员工在确认页面点击“取消批准”或调用取消接口；管理员也可等待批准到期（600 秒）或关闭试点开关。
- 关闭试点：移除 `KB_AGENT_KNOWLEDGE_MANAGE_PILOT` 并重启服务，MCP 工具列表隐藏新工具且执行入口拒绝 `AGENT_ACTIONS_PILOT_DISABLED`；已准备的批准不能再执行或确认。网页目录操作、只读查询、连续阅读试点与授权上传不受影响。
- 回退：关闭试点开关即可停止新动作；已写入的目录/改名/移动记录保留，不直接回滚业务表。`agent_action_approval` 表保留审计与重放证据。

## 5. 明确不在本试点内

批量移动、发布、删除、恢复、权限/授权调整、个人资料（个人空间）写入、跨空间移动、跨租户/跨客户端代理确认、在 MCP 中代员工确认批准。需要这些操作时继续使用网页工作台；若宿主无法提供可验证本人的网页确认入口，则保持试点关闭。
