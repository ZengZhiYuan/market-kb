# 宋城 AI 功能

本仓库集中维护宋城的 AI 应用。每个项目使用独立的一级目录，包含自己的源码、依赖和部署配置。

## 项目列表

| 项目 | 说明 |
| --- | --- |
| [宋城企业知识库](./scai-market-kb/) | 管理景区与个人空间、资料版本和访问权限，支持全文检索、已授权来源的采集，以及通过 WorkBuddy 或 Codex 查用资料。 |

## 宋城企业知识库本地启动

准备 Python 3.12+、`uv` 和 Docker Compose。从仓库根目录打开 PowerShell。

```powershell
Set-Location scai-market-kb
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
uv sync --locked
docker compose -p scai-market-kb-local --env-file .env up -d --wait postgres
uv run --locked --env-file .env python -m app.migrate
uv run --locked --env-file .env uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

服务启动后，打开 [知识库登录页](http://127.0.0.1:8000/kb/login)。在另一个终端请求 [健康检查](http://127.0.0.1:8000/healthz)，应看到 `status=ok`、`database=ready` 和当前 `schemaVersion`。

首次使用本地数据库时，在另一个终端进入 `scai-market-kb/`，创建配置管理员。

```powershell
uv run --locked --env-file .env python -m app.local_accounts --login-name operator --display-name '配置管理员'
```

将返回的一次性凭据输入登录页的「激活或重置密码」表单，设置密码后登录。

## 源码与部署

- [应用源码](./scai-market-kb/app/) 包含 FastAPI 服务、Web 工作台、资料权限和来源采集。
- [数据库迁移](./scai-market-kb/db/migrations/) 由 `python -m app.migrate` 按版本执行。
- [试点部署配置](./scai-market-kb/deploy/compose.pilot.yaml) 定义 API 和后台 worker。[采集运维配置](./scai-market-kb/deploy/compose.source-ops.yaml) 提供增量排程与告警。
- [环境变量模板](./scai-market-kb/.env.example) 用于本地配置。钉钉扫码、文件上传、来源采集及企业连接器需要相应的授权配置。实际凭据保存在部署环境中。

新增项目时，在仓库根目录创建独立的项目文件夹，并更新本页的项目列表。
