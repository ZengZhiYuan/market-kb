# 宋城知识库 WorkBuddy 接入

WorkBuddy 自定义连接器负责逐员工授权和 MCP 工具调用。可选的[宋城知识库技能](songcheng-knowledge/SKILL.md)指导 Agent 何时查库、如何取引用，以及什么时候打开知识库网页。四个工具由项目中的 [MCP 服务](../../app/mcp_api.py)提供，员工授权由[现有自建账号 OAuth](../../app/workbuddy_auth.py)承接。

## 配置企业连接器

在 WorkBuddy 企业控制台打开「AI 资源管理 → 连接器管理 → 新建连接器」。先把可见范围设为两名获批的试点员工。保存前核对界面显示的 Redirect URL，交给知识库部署方逐字登记。[腾讯云连接器管理](https://cloud.tencent.com/document/product/1831/134453)

| 控制台字段 | 值 |
|---|---|
| 标识 | `songcheng_knowledge`，控制台自动增加企业前缀 |
| 显示名称 | 宋城企业知识库 |
| 描述 | 搜索获准的景区和集团资料，返回版本引用和知识库操作入口 |
| 认证方式 | OAuth 2.0 授权码 |
| Client ID / Client Secret | 由知识库部署方登记并与控制台一致，通过受控渠道交付 |
| Authorization URL | `https://kb.example.com/oauth/authorize` |
| Token URL | `https://kb.example.com/oauth/token` |
| User Info Endpoint / Name Path | `https://kb.example.com/oauth/userinfo`，`name` |
| Scopes | `knowledge.read` |
| MCP Server URL / Transport | `https://kb.example.com/mcp`，HTTP（Streamable HTTP） |
| 工具权限 | 允许下列四个工具，启用后核对实际可调用的工具 |
| 首页 URL | `https://kb.example.com/kb` |

部署包含 `list_knowledge_spaces` 的知识库版本，把 `kb.example.com` 换成试点 HTTPS 域名。该域名须能从 WorkBuddy 连接器执行环境访问，员工浏览器也需能打开登录、引用和操作链接。在知识库部署环境设置 `KB_PUBLIC_ORIGIN`、`WORKBUDDY_CLIENT_ID`、`WORKBUDDY_CLIENT_SECRET` 与 `WORKBUDDY_REDIRECT_URI`。授权码默认要求 S256 PKCE。联调时先核对实际请求是否包含 PKCE，若企业租户的已登记机密客户端只支持授权码加客户端密钥，再单独确认并配置 `WORKBUDDY_REQUIRE_PKCE=false`。试点连接器按员工授权，服务端使用当前账号、空间角色和资料的 Agent 权限判断读取。

## 工具与技能

| 工具 | 在对话中如何使用 |
|---|---|
| `list_knowledge_spaces` | 获取当前可用景区和集团空间。把返回的 `id` 传给搜索的 `space_ids` 或网页入口的 `space_id`。 |
| `search_knowledge` | 按关键词及可选空间搜索，返回获准的短摘录和版本引用。 |
| `get_knowledge_excerpt` | 从获准版本读取一个段落、页码或会议时间点的内容。 |
| `open_knowledge_page` | 生成查看、预览、下载、上传或管理链接。员工进入网页后按当前权限执行操作。 |

启用连接器后，可在 WorkBuddy 客户端的「专家·技能·连接器」通过本地技能包导入[宋城企业知识库技能 ZIP](../../outputs/workbuddy/songcheng-knowledge-workbuddy-skill.zip)。技能只包含工具使用说明，团队可先直接用连接器验证四个工具，再安装技能复测自然语言触发。[腾讯云 WorkBuddy 技能说明](https://cloud.tencent.com/document/product/1831/134432)

## 双账号验收

| 场景 | 预期结果 |
|---|---|
| 员工 A 与 B 分别授权，输入「我能查哪些景区，帮我找夜场安排」 | 两名员工使用各自的知识库账号，只看到获准空间和资料。集团共享按各自角色返回。 |
| 员工打开引用并要求上传或预览 | 引用定位到获准资料的版本或会议时间点。操作进入知识库网页，按当前会话和权限执行。 |
| 将 A 调至 B，保留原 WorkBuddy 会话重问 | 同一个有效令牌查询到新空间。旧景区引用和摘录拒绝访问。 |
| 停用员工或撤销资料授权 | 停用后旧令牌和续期失效。单独撤销资料授权后，空间仍按角色显示，相应资料及旧引用失效。 |

记录环境、脱敏账号角色、期待与实际结果和 `X-Trace-Id`。本地回归使用独立 PostgreSQL 与本地客户端夹具。宋城真实 WorkBuddy 控制台、正式回调、企业分发和员工授权仍待联调。

## 豆包工作与其他宿主

可以复用同一个 MCP 工具定义及资料权限服务。豆包开放平台公开插件的受保护 MCP 使用支持动态客户端注册（DCR）的 OAuth，企业自建插件还提供静态凭据选项。宋城资料依赖逐员工权限，接入前先在目标企业后台核实逐人授权方式、回调和传输配置。现有 WorkBuddy 路径使用预登记客户端和精确回调，豆包租户接入和验签方案待确认。技能说明可作为豆包技能包的源文件。[豆包开放平台开发文档](https://open.doubao.com/document) · [飞书伙伴插件与技能管理](https://www.feishu.cn/hc/zh-CN/articles/446245180262-%E7%AE%A1%E7%90%86%E4%BC%99%E4%BC%B4%E7%9A%84%E6%8F%92%E4%BB%B6%E5%92%8C%E6%8A%80%E8%83%BD)
