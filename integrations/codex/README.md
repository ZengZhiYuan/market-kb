# 宋城知识库 Codex 接入

Codex 作为独立 MCP 宿主连接 `/codex/mcp`，通过本地员工账号逐人授权。四个资料工具与 WorkBuddy 共用，两个宿主使用独立的授权地址、OAuth 客户端和令牌受众。员工打开资料链接后继续使用知识库 Web 会话。

## 服务端部署

试点知识库配置 `KB_PUBLIC_ORIGIN` 为 Codex 和员工浏览器均可访问的实际 HTTPS 源，在服务端另行设置以下环境变量。

| 变量 | 填写 |
|---|---|
| `CODEX_MCP_CLIENT_ID` | 预登记的公开客户端 ID，例如 `songcheng-kb-codex`，与 Codex 配置一致 |
| `CODEX_MCP_REDIRECT_URI` | 固定回环回调，例如 `http://127.0.0.1:14567/callback` |
| `CODEX_MCP_CURSOR_SECRET` | 由服务端注入的独立高强度密钥，用于签名搜索分页游标 |

Codex 用 S256 PKCE 完成授权码流程。客户端配置只填写公开 ID、回调和服务地址。搜索游标签名密钥留在知识库服务端。启用后，受保护资源元数据为 `/.well-known/oauth-protected-resource/codex/mcp`，授权服务元数据为 `/.well-known/oauth-authorization-server/codex`。

## Codex CLI 直连

把 [TOML 配置样例](config.toml.example)的内容合并到 Codex 配置。把域名换成实际试点 HTTPS 域名，客户端 ID、回调和端口与服务端登记一致。回调端口在员工设备上监听。Codex 从受保护资源元数据获取资源 URI。

```sh
codex mcp login songcheng_kb
codex mcp list
```

在浏览器用知识库自建账号登录并确认授权。回到 Codex 后，在新会话输入「先列出我能访问的景区，然后找该景区的夜场安排，附知识库版本链接」。终端无法打开浏览器时，CLI 支持 `--no-browser` 方式完成同一授权流程。[Codex MCP 指南](https://developers.openai.com/codex/mcp) · [Codex 配置参考](https://developers.openai.com/codex/config-reference)

## Codex 桌面端图形入口

本机已安装并启用「宋城企业知识库」插件。打开 Codex 左侧「插件」，在「宋城知识库（本机）」来源下查找。如果当前窗口还没有显示新来源，重开 Codex 后查看。

在对话中输入「打开宋城企业知识库图形界面」，或打开[本机知识库](http://127.0.0.1:8000/kb)。网页可在 Codex 右侧浏览器中使用，登录后可以按当前权限切换景区、搜索、预览和管理资料。本机插件复用已授权的 `songcheng_kb` MCP 连接。可用以下命令核对安装状态。

```sh
codex plugin list --marketplace songcheng-kb-local --json
```

## Codex 插件模板

[插件目录](songcheng-knowledge)和[插件模板 ZIP](../../outputs/codex/songcheng-knowledge-codex-plugin-template.zip)提供 Codex 兼容清单、`.mcp.json` 和技能源文件。分发前把 MCP URL 改为实际试点地址，并核对公开客户端 ID 和回调。可通过私有本地插件市场分发测试。选择插件方式时，由插件提供连接配置。[OpenAI 插件打包说明](https://developers.openai.com/plugins/build/plugins)

## 试点验收

- 员工 A、B 分别登录同一 Codex 宿主配置并授权，核对各自只能列出获准景区和集团空间，使用同一问题比对结果与引用。
- 用 `list_knowledge_spaces` 到 `search_knowledge` 验证按景区限定搜索。用 `get_knowledge_excerpt` 核对版本，用 `open_knowledge_page` 打开当前用户有权操作的网页入口。
- 用原令牌复验调岗、停用和来源撤权。WorkBuddy 的令牌只能在其对应接口使用，Codex 的令牌只能在 Codex 接口使用。
- 记录请求追踪号和客户端版本。宋城试点 HTTPS、正式员工授权和插件安装待联调。
