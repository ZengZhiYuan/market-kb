# 宋城企业知识库

[返回 AI 功能项目列表](../README.md)

面向宋城景区和集团团队，统一管理资料、版本和访问权限。员工在工作台上传、搜索和查阅获准资料，也可通过已配置的 WorkBuddy 或 Codex 连接器搜索并引用资料。

## 功能范围

- **账号与空间**支持员工开户、激活和停用，配置景区与集团角色，并为员工提供个人资料空间。试点可启用钉钉扫码登录，扫码绑定与采集账号授权分别配置。
- **资料管理**支持上传、版本追加、预览、下载和搜索。资料查用按当前账号、空间角色和来源授权校验。
- **来源采集**支持配置已获授权的钉钉、企业微信、飞书及会议来源，执行历史回补、增量采集和授权导入。归档版本经来源权限审核后向获准员工开放。

## 本地启动

安装 Python 3.12+、`uv` 和 Docker Compose。以下 PowerShell 命令从 **`scai-market-kb/` 项目目录**执行。

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
uv sync --locked
docker compose -p scai-market-kb-local --env-file .env up -d --wait postgres
uv run --locked --env-file .env python -m app.migrate
uv run --locked --env-file .env uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

PostgreSQL 默认监听 `127.0.0.1:55432`。服务启动后，在另一个终端检查数据库和迁移状态。

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/healthz'
```

健康响应包含 `status=ok`、`database=ready` 和当前 `schemaVersion`。如果返回 `503`，检查数据库连接和迁移状态，再用响应中的 `traceId` 查询服务日志。

### 钉钉相关表的迁移约定

新建钉钉相关表时，在同一份迁移 SQL 中用 `COMMENT ON TABLE` 说明表的业务用途，用 `COMMENT ON COLUMN` 说明每个字段的含义。已有表新增字段或修改字段含义时，同步写入对应注释。已发布的迁移按内容校验，历史表的注释通过新编号迁移补充。SQL 中沿用 `public.` 前缀，执行时由 `app.migrate` 替换成配置的 schema。

### 首次开户

首次使用本地数据库时，在另一个终端进入项目目录，创建配置管理员。

```powershell
uv run --locked --env-file .env python -m app.local_accounts --login-name operator --display-name '配置管理员'
```

打开[登录页](http://127.0.0.1:8000/kb/login)，在「激活或重置密码」中输入命令返回的一次性凭据，设置密码后登录。需要开通其他员工时，进入[账号管理](http://127.0.0.1:8000/kb/admin/users)。

| 入口 | 用途 |
| --- | --- |
| [知识库工作台](http://127.0.0.1:8000/kb/workspace) | 浏览空间、管理资料和搜索 |
| [采集工作台](http://127.0.0.1:8000/kb/workspace?view=jobs) | 查看来源任务，按权限配置采集、授权导入或重试 |

### 钉钉员工工作台

#### 开通钉钉扫码登录

1. 在钉钉开放平台打开对应的企业内部应用，核对「凭证与基础信息」中的 Client ID，并在「开发配置 → 安全设置 → 重定向 URL（回调域名）」登记站点地址。本机示例为 `http://127.0.0.1:8000`；项目的 `redirect_uri` 填完整地址 `http://127.0.0.1:8000/auth/dingtalk/callback`。在「版本管理与发布」核对已发布版本及可见范围。部署时改用员工可访问的 HTTPS 站点并保留回调路径。[钉钉官方网页登录教程](https://open.dingtalk.com/document/orgapp/tutorial-obtaining-user-personal-information)
2. 配置企业应用后重启 Web 服务。可选以下任一方式，也可以混用。企业应用需要能取得扫码用户的身份，并通过该用户的 unionId 查询企业内的员工 ID。

   **独立文件**。将项目目录中的 [dingtalk.example.toml](./dingtalk.example.toml) 复制为 `dingtalk.toml`，填写 `[login]` 节中的企业 ID、应用 ID、密钥、站点与回调地址，再将 `enabled` 设为 `true`。默认文件已加入 Git 忽略清单。其他位置的文件可通过 `KB_DINGTALK_CONFIG_FILE` 指定，支持绝对路径或相对于项目根目录的路径。

   **环境变量**。继续使用服务环境或通过 `uv run --env-file .env` 加载以下变量。同名参数按字段优先采用环境变量，包括显式设置为空的值。例如，在 TOML 中填写应用 ID，在 `.env` 中填写 `DINGTALK_CLIENT_SECRET`。仅使用环境变量时，无需创建 TOML 文件。

   ```dotenv
   KB_DINGTALK_SCAN_LOGIN=true
   KB_PUBLIC_ORIGIN=http://127.0.0.1:8000
   DINGTALK_REDIRECT_URI=http://127.0.0.1:8000/auth/dingtalk/callback
   DINGTALK_CORP_ID=<企业 CorpId>
   DINGTALK_CLIENT_ID=<企业应用 Client ID>
   DINGTALK_CLIENT_SECRET=<企业应用 Client Secret>
   ```

3. 给新员工开通扫码时，管理员进入「员工账号管理」的「从钉钉通讯录开户」，打开员工所在部门，选中本人，再确认开户。页面按部门实时读取钉钉通讯录。确认时系统重新核对员工状态和部门，生成本地登录名并绑定该员工的企业钉钉身份。已有账号可在「钉钉登录绑定」中维护，员工首次成功扫码后，账号会切换为钉钉登录。
4. 员工打开[登录页](http://127.0.0.1:8000/kb/login)，选择钉钉登录，即可进入本人的工作台。首次使用时阅读资料授权范围，发起并在钉钉确认 DWS 授权；后续登录会复用有效授权。从特定资料或连接器发起登录时会回到原入口。

企业应用需获准读取目标部门的子部门列表、部门员工详情列表和指定员工详情。浏览仅用于选人，确认开户才保存本地账号及登录绑定。选人和扫码登录均无需运行全量通讯录同步。

新开钉钉账号的默认登录名是姓名的小写全拼，例如「史高宇」对应 `shigaoyu`。已占用时依次生成 `shigaoyu2`、`shigaoyu3`。开户成功提示会显示实际登录名，员工使用本人钉钉扫码，无需设置密码。

若二维码出现前钉钉官网显示 `900103 应用不存在`，先在同一个企业应用中核对以上配置。此时还没有回调到知识库，员工是否开户可在二维码正常展示后验证。

#### 授权与资料归档

停用员工账号、绑定或解绑钉钉身份，请使用账号管理或钉钉工作台。应用在同一事务内变更身份、撤销对应授权并清理失效申请。直接修改账号或身份表会绕过这些业务操作。

从带 DWS 触发器的旧版升级时，先停止旧版 Web 和员工归档 worker，使用新版代码执行数据库迁移，再启动新版服务。迁移 `0028` 清理旧版的三个 DWS 触发器及两个函数，保留授权、绑定和归档记录。新库从头建表时也使用应用层的授权逻辑。

在独立配置文件的 `[dws]` 节设置 `executable` 和 `employee_state_dir`，或在本地 `.env` 中设置对应的 `DWS_EXECUTABLE` 和 `DWS_EMPLOYEE_STATE_DIR`。前者是已安装的 DWS 可执行文件绝对路径，后者是运行账号私有、可写、重启后保留的目录。Web 和来源 worker 需要使用同一系统账号、相同绝对路径和凭据存储。Windows 上凭据受当前用户 DPAPI 保护。容器部署时为 API 和来源 worker 提供对应平台的 DWS；使用文件配置时，以只读方式挂载到容器内 `/srv/kb/dingtalk.toml`，文件中的路径使用容器内路径。修改 DWS 设置后重启 Web 和来源 worker。

1. 员工登录知识库后进入[钉钉工作台](http://127.0.0.1:8000/kb/dingtalk)。未绑定的密码账号在「我的授权」阅读代办说明，点「绑定并授权钉钉」和「前往钉钉确认」，使用本人的企业钉钉账号确认一次。核验成功后，系统同时保存身份绑定和工作台授权。已有绑定的员工使用原绑定账号确认即可。
2. 员工在「群聊」「单聊」「会议听记」中查看本人可访问的内容。管理员从看板选择一名已授权员工后代办。直接浏览和下载原件可独立使用。
3. 勾选要保存的消息、附件、AI 纪要或逐字稿，核对操作人、授权员工和目标空间。默认保存到所属员工的个人空间，保存到共享空间需要写权限，归档后的共享资料沿用来源审核。
4. 在项目目录另开终端运行下列 worker 消费归档请求。本地保存二进制附件另需配置私有 OSS；任务状态可在工作台查看。停止 worker 使用 Ctrl+C。已有试点来源 worker 已注册此处理器。

```powershell
uv run --locked --env-file .env python -m app.worker --lease-seconds 1200 --handler DWS_EMPLOYEE_ARCHIVE=app.dingtalk.employee.archive:handle_selection
```

## 部署与后台任务

| 文件 | 用途 |
| --- | --- |
| [本地环境变量模板](./.env.example) | PostgreSQL、本地应用和可选集成的配置示例 |
| [试点 Compose](./deploy/compose.pilot.yaml) | API、文件 worker、来源 worker 和受控运维服务 |
| [来源运维 Compose](./deploy/compose.source-ops.yaml) | 按批准清单排程、对账并记录授权到期、积压和失败告警 |
| [来源排程清单样例](./deploy/source-schedule.example.json) | 声明采集范围 ID、起始时间、窗口长度和延迟 |

本地启动命令提供登录、目录和健康检查。完整的上传、预览及来源采集还需私有 OSS、相应 worker 和获准来源账号。部署时由环境配置注入实际凭据。启用钉钉扫码前需登记企业应用及回调地址。线上 Web 入口使用 HTTPS，并将 `KB_PUBLIC_ORIGIN` 设为用户实际访问的站点。

增量发现任务耗尽重试后，从采集工作台按原窗口补跑。处理失败时，使用任务 ID、错误码和 `traceId` 核对后台日志。

## 目录结构

- [`app/`](./app/) 包含 FastAPI 服务、Web 工作台、权限与采集适配。
- [`app/dingtalk/`](./app/dingtalk/) 集中维护钉钉客户端和扫码登录。[`capture/`](./app/dingtalk/capture/) 负责企业来源采集，[`employee/`](./app/dingtalk/employee/) 负责员工授权、管理员代办、聊天、听记与归档。
- [`app/web/dingtalk/`](./app/web/dingtalk/) 保存钉钉员工工作台的页面、脚本和样式。
- [`db/migrations/`](./db/migrations/) 保存 PostgreSQL 迁移，由 `python -m app.migrate` 顺序执行。
- [`deploy/`](./deploy/) 保存试点部署和来源运维配置。
- [`integrations/`](./integrations/) 保存 WorkBuddy 与 Codex 的接入模板。
