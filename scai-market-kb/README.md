# 宋城企业知识库

[返回 AI 功能项目列表](../README.md)

面向宋城景区和集团团队，统一管理资料、版本和访问权限。员工在工作台上传、搜索和查阅获准资料，也可通过已配置的 WorkBuddy 或 Codex 连接器搜索并引用资料。

## 功能范围

- **账号与空间**支持员工开户、激活和停用，配置景区与集团角色，并为员工提供个人资料空间。试点可启用钉钉扫码登录，扫码绑定与采集账号授权分别配置。
- **资料管理**支持上传、版本追加、预览、下载和搜索。资料查用按当前账号、空间角色和来源授权校验。
- **来源采集**支持配置已获授权的钉钉、企业微信、飞书及会议来源，执行历史回补、增量采集和授权导入。归档版本经来源权限审核后向获准员工开放。

## 本地启动

在 **`scai-market-kb/` 目录**（包含 `pyproject.toml` 和 `compose.yaml`）打开 PowerShell。首次使用按下面的顺序操作。已有本地账号时，直接从[日常启动](#日常启动)开始。服务已在运行时，见[修改代码后查看效果](#修改代码后查看效果)。

### 首次准备

安装 Python 3.12+、`uv` 和带 Compose 的 Docker Desktop。只调试首页、登录和搜索时，无需配置钉钉或对象存储（OSS），也无需单独启动前端服务。

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
uv sync --locked
```

默认 PostgreSQL 地址为 `127.0.0.1:55432`。上面的命令会保留已有的 `.env`。如果复用旧配置，请先确认 `DATABASE_URL` 指向本地开发库，因为下一步会更新数据库表结构。

如果需要在本机上传文件，启动前在 `.env` 中设置 `KB_STORAGE_BACKEND=local`，再按[本地文件上传](#本地文件上传)启动文件处理进程。

### 日常启动

先打开 Docker Desktop，等引擎就绪。在 **终端 1** 逐行执行下面三条命令，分别启动 PostgreSQL、更新数据库表结构、启动开发服务。第二条命令只执行尚未应用的迁移。

```powershell
docker compose -p scai-market-kb-local --env-file .env up -d --wait postgres
uv run --locked --env-file .env python -m app.migrate
uv run --locked --env-file .env uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --reload --reload-dir app
```

看到 `Application startup complete` 后，保持终端 1 运行。已有账号可直接打开[登录页](http://127.0.0.1:8000/kb/login)，登录后进入[知识库工作台](http://127.0.0.1:8000/kb/workspace)。

首次启动或遇到问题时，在同一项目目录另开 **终端 2**，检查数据库连接和迁移状态。

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/healthz'
```

正常时返回 `status=ok`、`database=ready` 和当前 `schemaVersion`。

- 如果启动数据库时提示无法连接 `dockerDesktopLinuxEngine`，确认 Docker Desktop 已启动并使用 Linux 容器，然后重试第一条命令。
- 如果健康检查返回 `503`，检查终端 1 中数据库启动和迁移命令的输出，再用响应中的 `traceId` 查询服务日志。

### 首次开户

新数据库只需在 **终端 2** 创建一次管理员。已有管理员的数据库跳过这一步。

```powershell
uv run --locked --env-file .env python -m app.local_accounts --login-name operator --display-name '配置管理员'
```

复制命令输出中 `token` 的值（不含引号）。打开[登录页](http://127.0.0.1:8000/kb/login)，点击「激活或重置密码」，粘贴一次性凭据并设置密码。随后用登录名 `operator` 和新密码登录。需要开通其他员工时，进入[账号管理](http://127.0.0.1:8000/kb/admin/users)。

| 入口 | 用途 |
| --- | --- |
| [知识库工作台](http://127.0.0.1:8000/kb/workspace) | 浏览空间、管理资料和搜索 |
| [采集工作台](http://127.0.0.1:8000/kb/workspace?view=jobs) | 查看来源任务，按权限配置采集、授权导入或重试 |

### 本地文件上传

开发时在项目根目录的 `.env` 中设置以下两行。第一行开启本地存储，第二行指定目录，可省略。相对路径从项目根目录算起。

```dotenv
KB_STORAGE_BACKEND=local
KB_LOCAL_STORAGE_DIR=.local-storage
```

修改配置后重新启动 Web 服务和文件处理进程。两者应使用同一份 `.env`，本机 Web 服务只运行一个进程并监听 `127.0.0.1`。在 **终端 2** 运行以下命令并保持窗口打开，按 `Ctrl+C` 可停止。

```powershell
$events = (Get-Content -Raw -Encoding UTF8 ./deploy/worker-events.json | ConvertFrom-Json).events
$handlers = foreach ($event in $events) {
    if ($event.owner -eq 'file-worker') {
        '--handler'
        "$($event.eventType)=$($event.handler)"
    }
}
uv run --locked --env-file .env python -m app.worker --lease-seconds 1200 @handlers
```

在[个人空间](http://127.0.0.1:8000/kb/workspace?view=personal)选择「上传文件」。出现「版本已入库」后可在详情页下载原件。若一直显示「正在校验并入库」，请先检查终端 2 是否在运行。

上传时先写入 `.local-storage/staging/`，校验通过后原件保存在 `.local-storage/final/uploads/`。系统用内部编号和文件摘要保存原件，原文件名和权限记录在数据库中。备份时请同时保留数据库和存储目录。默认目录已被 Git 忽略。

测试和生产部署使用 `KB_STORAGE_BACKEND=oss`。未设置时也默认使用 OSS，缺少 OSS 配置会提示「尚未配置文件存储」。切换模式不会迁移已有文件。

### 修改代码后查看效果

**改首页时，保存文件后在[知识库工作台](http://127.0.0.1:8000/kb/workspace)按 `Ctrl+R` 刷新即可。** 例如，调整搜索框和日期筛选的布局时，可以修改 [index.html](./app/web/index.html) 或 [kb.css](./app/web/kb.css)，刷新后输入关键词检查效果。页面还会加载 [secondary.css](./app/web/secondary.css)。

| 修改内容 | 保存后怎么做 |
| --- | --- |
| `app/web/` 下直接加载的 HTML、CSS、JS、MJS | 刷新对应页面，无需重启或打包。仍显示旧内容时按 `Ctrl+Shift+R` 强制刷新。 |
| `app/` 下已有的 Python 服务文件 | `--reload` 会监听文件修改。等终端 1 再次出现 `Application startup complete`，再刷新页面或重新发起请求。浏览器不会自动刷新。 |
| `.env` 或 `dingtalk.toml` | 在终端 1 按 `Ctrl+C`，重新执行上面的 `uvicorn` 启动命令。若切换了数据库，重新执行[日常启动](#日常启动)全部步骤。 |
| `db/migrations/` 新增 SQL 文件 | 停止 Web 服务，重新执行[日常启动](#日常启动)，让数据库和服务都使用最新表结构。 |
| `frontend/secondary-runtime.js` 或前端依赖 | 按下方命令重新打包，再刷新页面。不要直接修改 `app/web/vendor/secondary-*` 生成文件。 |

**如果 Python 改动没生效**，例如终端一直停在 `Reloading...`，按 `Ctrl+C` 停止服务，等终端返回命令提示符后，重新执行[日常启动](#日常启动)中的第三条命令。数据库仍在运行时，无需重复启动数据库。

**重新打包前端依赖**需要 Node.js 和 npm。在终端 2 从项目目录执行以下命令。首次打包或依赖变化时执行两行，以后只改 `frontend/secondary-runtime.js` 时执行第二行即可。

```powershell
npm --prefix frontend ci
npm --prefix frontend run build
```

### 停止本地服务

在终端 1 按 `Ctrl+C` 停止 Web 服务。需要一并停止 PostgreSQL 时，执行以下命令。数据库中的账号和资料会保留。

```powershell
docker compose -p scai-market-kb-local --env-file .env stop postgres
```

### 钉钉相关表的迁移约定

新建钉钉相关表时，在同一份迁移 SQL 中用 `COMMENT ON TABLE` 说明表的业务用途，用 `COMMENT ON COLUMN` 说明每个字段的含义。已有表新增字段或修改字段含义时，同步写入对应注释。已发布的迁移按内容校验，历史表的注释通过新编号迁移补充。SQL 中沿用 `public.` 前缀，执行时由 `app.migrate` 替换成配置的 schema。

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

#### 企业空间与成员

系统管理员需要「配置景区和集团角色」模块权限。打开首页左侧「管理企业空间」，或从头像菜单进入「设置 → 空间管理」。首次配置时即使还没有企业空间也能进入。创建时填写名称、唯一编码和类型，创建人自动获得该空间的管理员角色。编码与类型固定，名称可编辑。

点击「成员」，按姓名或登录名搜索，选择员工后保存查看者或空间管理员角色。清空搜索并点击「搜索员工」可返回当前成员。选择「移出空间」仅撤销这个空间的角色。停用空间会从成员首页移除入口，保留资料与角色，启用后按原有分配恢复。需要停采时请另行检查「采集运维 → 来源与范围」的采集配置。

「资料管理」和「审计记录」只覆盖当前账号有管理角色且已启用的企业空间。「采集任务」展示来源任务，「采集运维」集中显示失败和待处理项。不同模块需要单独的功能权限。

#### 安装 DWS 与启动检查

在项目目录使用 Python 3.12 执行下列安装程序。它从钉钉官方 GitHub 发行页下载固定版本 1.0.73，校验 SHA-256 后将可执行文件装入项目下的 `.local-dws/bin`。支持 Windows 和 Linux 的 amd64、arm64 平台。离线安装可用 `--archive` 指定对应的官方压缩包。

```powershell
uv run --locked python deploy/install_dws.py
```

将输出的 `DWS_EXECUTABLE=...` 写入本机 `.env`。设置 `DWS_EMPLOYEE_STATE_DIR` 为当前服务用户私有的持久目录，例如 Windows 用户目录下的 `AppData/Local/scai-market-kb/employee-dws`，请填写完整绝对路径。设置 `KB_DWS_REQUIRED=true` 可在配置无效时阻止 Web 和员工归档进程启动。未启用严格检查时仍会记录警告，员工在「我的授权」也能看到服务异常提示。更新后重启相关进程。

```powershell
uv run --locked --env-file .env python -m app.dingtalk.employee.preflight
```

检查会在临时凭据目录运行设备授权帮助命令并自动清理。检查通过表示程序可以运行且目录可写，实际授权还需联网并由员工确认。

Docker 镜像已内置 `/opt/dws/dws`，默认启用严格检查。构建节点的镜像源、重试和离线安装见[构建下载配置](#构建下载配置)。清除旧环境文件里指向其他位置的无效覆盖值。Compose 发布时使用相同项目名和部署环境文件，保持已有 `employee_dws` 卷。用实际文件路径替换示例路径。

```sh
docker compose --env-file /path/to/deploy.env -f deploy/compose.pilot.yaml run --rm --no-deps api python -m app.dingtalk.employee.preflight
docker compose --env-file /path/to/deploy.env -f deploy/compose.pilot.yaml run --rm --no-deps source-worker python -m app.dingtalk.employee.preflight
docker compose --env-file /path/to/deploy.env -f deploy/compose.pilot.yaml up -d api source-worker
```

Jenkins 测试发布参见 [JENKINS-TEST.md](./JENKINS-TEST.md)。生产环境按 [ACK 上线顺序](./deploy/k8s/README.md) 逐项使用 Jenkins 构建产物 `scai-market-kb/prod-deploy/`。首次部署核实 NAS 存储类并创建共享卷，已有授权沿用原卷。先执行 DWS 网络与数据库检查，确认迁移和授权到版本 39 后再切换三个服务。生产容器用 `python -m app.dingtalk.employee.preflight --network` 单独检查钉钉 HTTPS 出口。

#### 授权与资料归档

停用员工账号、绑定或解绑钉钉身份，请使用账号管理或钉钉工作台。应用在同一事务内变更身份、撤销对应授权并清理失效申请。直接修改账号或身份表会绕过这些业务操作。

从带 DWS 触发器的旧版升级时，先停止旧版 Web 和员工归档 worker，使用新版代码执行数据库迁移，再启动新版服务。迁移 `0028` 清理旧版的三个 DWS 触发器及两个函数，保留授权、绑定和归档记录。新库从头建表时也使用应用层的授权逻辑。

在独立配置文件的 `[dws]` 节设置 `executable` 和 `employee_state_dir`，或在本地 `.env` 中设置对应的 `DWS_EXECUTABLE` 和 `DWS_EMPLOYEE_STATE_DIR`。前者是已安装的 DWS 可执行文件绝对路径，后者是运行账号私有、可写、重启后保留的目录。Web 和来源 worker 需要使用同一系统账号、相同绝对路径和凭据存储。Windows 上凭据受当前用户 DPAPI 保护。容器部署时为 API 和来源 worker 提供对应平台的 DWS；使用文件配置时，以只读方式挂载到容器内 `/srv/kb/dingtalk.toml`，文件中的路径使用容器内路径。修改 DWS 设置后重启 Web 和来源 worker。

1. 员工登录知识库后进入[钉钉工作台](http://127.0.0.1:8000/kb/dingtalk)。未绑定的密码账号在「我的授权」阅读代办说明，点「绑定并授权钉钉」和「前往钉钉确认」，使用本人的企业钉钉账号确认一次。核验成功后，系统同时保存身份绑定和工作台授权。已有绑定的员工使用原绑定账号确认即可。
2. 员工在「群聊」「单聊」「会议听记」中查看本人可访问的内容。管理员从看板选择一名已授权员工后代办。直接浏览和下载原件可独立使用。
3. 勾选要保存的消息、附件、AI 纪要或逐字稿，核对操作人、授权员工和目标空间。默认保存到所属员工的个人空间，保存到共享空间需要写权限，归档后的共享资料沿用来源审核。
4. 在项目目录另开终端运行下列 worker 消费归档请求。保存二进制附件时使用与 Web 服务相同的存储配置。任务状态可在工作台查看。停止 worker 使用 Ctrl+C。已有试点来源 worker 已注册此处理器。

```powershell
uv run --locked --env-file .env python -m app.worker --lease-seconds 1200 --handler DWS_EMPLOYEE_ARCHIVE=app.dingtalk.employee.archive:handle_selection
```

#### 排查网页已确认但知识库仍未授权

以「我的授权 → 钉钉资料读取」的最终状态为准。钉钉网页确认后，后台还要换取凭据、核对企业权限、保存凭据并核验账号。失败时只需向管理员提供页面上的授权追踪号和发生时间。不要发送授权链接、设备码、账号标识、原始命令输出或令牌。

管理员在 **API 容器** 的日志中按 `dws_auth_failed` 和追踪号查找。审计事件 `DWS_AUTH_CONFIRMATION_FAILED` 使用同一个追踪号。刷新查询有自己的请求号，页面保留的是原授权申请的追踪号。旧版已经发生的失败无法补出当时未记录的信息。

| 字段 | 如何判断 |
| --- | --- |
| `stage` | 最后识别的步骤。申请设备码为 `request`，等待确认为 `wait`，已收到确认为 `confirmed`，换取凭据为 `exchange`，企业权限检查为 `permission`，保存为 `persist`，回执解析为 `receipt`，凭据核验为 `verify`，账号核对为 `identity` |
| `reason` | 只有明确识别出错误才给出具体分类。例如 `DEVICE_PERMISSION_DENIED` 表示权限被拒，`DEVICE_PERMISSION_CHECK_FAILED` 表示检查本身失败。仅有 `stage=permission` 不能判定企业拒绝了授权 |
| `exit_code`、`elapsed_ms` | 对应命令退出码和后台处理毫秒数。未取得退出码时显示 `None`。通用错误 `DEVICE_LOGIN_FAILED` 表示没有足够信息判断具体原因 |

## 部署与后台任务

| 文件 | 用途 |
| --- | --- |
| [本地环境变量模板](./.env.example) | PostgreSQL、本地应用和可选集成的配置示例 |
| [试点 Compose](./deploy/compose.pilot.yaml) | API、文件 worker、来源 worker 和受控运维服务 |
| [来源运维 Compose](./deploy/compose.source-ops.yaml) | 按批准清单排程、对账并记录授权到期、积压和失败告警 |
| [来源排程清单样例](./deploy/source-schedule.example.json) | 声明采集范围 ID、起始时间、窗口长度和延迟 |

本机开发可使用[本地文件上传](#本地文件上传)。测试和生产环境需配置私有 OSS 和相应的后台进程，来源采集还需获准的来源账号。部署时由环境配置注入实际凭据。启用钉钉扫码前需登记企业应用及回调地址。线上 Web 入口使用 HTTPS，并将 `KB_PUBLIC_ORIGIN` 设为用户实际访问的站点。

增量发现任务耗尽重试后，从采集工作台按原窗口补跑。处理失败时，使用任务 ID、错误码和 `traceId` 核对后台日志。

### 构建下载配置

测试任务和生产打包任务使用同一套参数。先让 Jenkins 加载新版 `Jenkinsfile.test` 或 `Jenkinsfile`，勾选 `REFRESH_ONLY` 执行一次，再重新打开参数化构建，选择包含 `deploy/build/` 和新版 Dockerfile 的 Tag。旧 Tag 没有构建脚本时，继续按原 Dockerfile 构建，下载参数不生效。无需修改运行服务的 `.env`、ACK Secret 或数据库。

**测试和生产 Jenkins 默认使用清华镜像下载 Debian 软件包、安全更新和 Python 包。** 可在参数化构建中单独修改或清空任一地址。清空 Debian 地址会沿用基础镜像配置，清空 PyPI 地址会使用官方 PyPI。直接执行 Docker 构建时仍沿用原默认源。请使用可信镜像，避免在参数中填写账号、令牌或签名 URL。

| Jenkins 参数 | 直接 docker build 对应参数 | Jenkins 默认值或说明 |
| --- | --- | --- |
| `KB_PYTHON_IMAGE` | `PYTHON_IMAGE` | 默认 `python:3.12-slim`。可用内部同步的 Debian slim 完整镜像名，支持按 SHA-256 摘要指定 |
| `KB_DEBIAN_MIRROR` | `DEBIAN_MIRROR` | `https://mirrors.tuna.tsinghua.edu.cn/debian` |
| `KB_DEBIAN_SECURITY_MIRROR` | `DEBIAN_SECURITY_MIRROR` | `https://mirrors.tuna.tsinghua.edu.cn/debian-security` |
| `KB_PYPI_INDEX` | `PIP_INDEX_URL` | `https://pypi.tuna.tsinghua.edu.cn/simple`，用于 uv 和项目依赖 |
| `KB_DEPENDENCY_INDEX` | `PYTHON_INDEX_URL` | 只有项目依赖和 uv 安装包需要分开下载时才填，留空跟随上一项 |
| `KB_DWS_BASE_URL` | `DWS_BASE_URL` | 默认 GitHub 官方发布目录。填内部 HTTPS 根地址，例如 `https://artifacts.example.com/dws`，程序追加 `/v1.0.73/dws-linux-amd64.tar.gz`（以安装脚本中的版本和架构为准） |
| `KB_DOWNLOAD_RETRIES` | `DOWNLOAD_RETRIES` | 默认 5 次额外重试，范围 0 至 10，0 表示不重试 |
| `KB_DOWNLOAD_TIMEOUT` | `DOWNLOAD_TIMEOUT` | 默认 90 秒，范围 1 至 600，控制包下载的读取超时，不代表流水线总时长 |

Jenkins 需要 Bash、Docker BuildKit 和 Buildx。镜像仓库连接中断时构建脚本会退避重试。APT、pip、uv 和 DWS 分别处理下载重试，校验不匹配会停止构建。切换 Python 镜像时，脚本从 `uv.lock` 离线导出精确版本与文件哈希，向指定镜像请求这些文件。它不会修改锁文件或静默切回官方源。升级 uv 时同步核对 `deploy/build/uv.txt` 的 Linux wheel 校验值。

**离线 DWS 包。** 在受控的 Linux 构建节点放置对应版本和架构的官方压缩包，在节点环境中设置 `KB_DWS_ARCHIVE` 为其绝对路径，并留空 `KB_DWS_BASE_URL`。脚本只将这一份包交给 BuildKit，仍按代码内的 SHA-256 验证。离线包只解决 DWS 下载，基础镜像和其他依赖仍需可用的下载源或缓存。

```sh
# 在项目目录运行，使用与 Jenkins 相同的参数校验和重试逻辑。
KB_PYPI_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple \
  bash deploy/build/jenkins.sh image scai-market-kb:local "$(git rev-parse HEAD)"

# 直接使用 Docker 时，离线目录只放一份名为 dws.tar.gz 的包。
docker build --build-context dws-archive=/path/to/offline-dir \
  --build-arg DWS_OFFLINE=1 --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  -t scai-market-kb:local .
```

**查看缓存。** 第一次切换到新 Dockerfile 会重新建立缓存。相同构建节点、基础镜像和参数下，仅修改业务代码时，日志中 `system`、`dependencies`、`dws` 的安装步骤应显示 `CACHED`。升级 DWS 时系统和 Python 依赖继续复用。更新锁文件时会重新同步 Python 依赖，已下载的文件由 BuildKit 管理。换节点、修改基础镜像或清理构建缓存都可能需要重新下载。不要使用 `--no-cache` 验证缓存命中。

## 目录结构

- [`app/`](./app/) 包含 FastAPI 服务、Web 工作台、权限与采集适配。
- [`app/dingtalk/`](./app/dingtalk/) 集中维护钉钉客户端和扫码登录。[`capture/`](./app/dingtalk/capture/) 负责企业来源采集，[`employee/`](./app/dingtalk/employee/) 负责员工授权、管理员代办、聊天、听记与归档。
- [`app/web/dingtalk/`](./app/web/dingtalk/) 保存钉钉员工工作台的页面、脚本和样式。
- [`db/migrations/`](./db/migrations/) 保存 PostgreSQL 迁移，由 `python -m app.migrate` 顺序执行。
- [`deploy/`](./deploy/) 保存试点部署和来源运维配置。
- [`integrations/`](./integrations/) 保存 WorkBuddy 与 Codex 的接入模板。
