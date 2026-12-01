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
- [`db/migrations/`](./db/migrations/) 保存 PostgreSQL 迁移，由 `python -m app.migrate` 顺序执行。
- [`deploy/`](./deploy/) 保存试点部署和来源运维配置。
- [`integrations/`](./integrations/) 保存 WorkBuddy 与 Codex 的接入模板。
