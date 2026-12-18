# 宋城企业知识库 ACK 生产环境部署指南

本次部署复用生产 RDS PostgreSQL 中已有的 **`songcheng-new` 数据库**，在库内新建 **`scai_market_kb` Schema**，专门存放知识库的表、索引、函数和迁移记录。其他业务可以继续使用原有 Schema。ACK 和 RDS 位于同一 VPC，使用内网连接。以下步骤通过阿里云控制台和 DMS 完成。

| 配置位置 | 本次填写值 |
| --- | --- |
| DMS 选择的数据库、4 个 `DATABASE_URL` 的库名、两个数据库 Job 的 `--expected-database` | `songcheng-new` |
| 两个数据库 Job 的 `--expected-schema` 和 `KB_DATABASE_SCHEMA`、正式服务 ConfigMap 的 `KB_DATABASE_SCHEMA` | `scai_market_kb` |
| ACK 命名空间 | `default` |
| 项目迁移记录表 | `scai_market_kb.schema_migrations` |

## 上线顺序

**已有生产环境从第 3 节开始核对，不要重新创建数据库、Schema、用户或已有存储。** 首次安装请先完成第 1 至 4 节。确认生产集群、命名空间、数据库和备份恢复方案，逐项执行下表。Jenkins 只推送镜像和生成文件，不会登录 ACK 或迁移生产数据。不要整目录提交。

| 顺序 | 文件 | 在哪里执行 | 继续条件 |
| --- | --- | --- | --- |
| 1 | [00-employee-dws-pvc.yaml](./00-employee-dws-pvc.yaml) | ACK 存储管理，仅首次创建 | 存储类符合要求，复用已有授权数据，见 4.7 |
| 2 | [00-dws-check.yaml](./00-dws-check.yaml) | ACK 一次性任务 | 存储已绑定，DWS 离线检查和钉钉网络检查通过 |
| 3 | [01-rds-check.yaml](./01-rds-check.yaml) | ACK 一次性任务 | 目标正确，total=39，核对已执行数量 |
| 4 | [02-rds-migrate.yaml](./02-rds-migrate.yaml) | ACK 一次性任务，仅有待迁移脚本时执行 | 已备份，迁移后共 39 条记录 |
| 5 | [03-runtime-grants.sql](./03-runtime-grants.sql) | DMS 中用 kb_migrate 连接 songcheng-new | 应用账号可读写 55 张业务表、只读迁移记录 |
| 6 | [scai-market-kb.yaml](./scai-market-kb.yaml) | ACK 更新配置、挂载和三个工作负载 | 第 8 节各项检查通过，再按第 9 节验收 |

旧实例若仍在运行，先完成存储、网络和数据库只读检查。升级前安排维护窗口，暂停写入和后台消费，核实备份后再开始迁移，待三个服务和权限都验证通过后恢复流量。保留上次发布清单和原 PVC。

## 1. 在现有数据库中创建项目 Schema

### 1.1 准备账号并核对目标库

在 **RDS → 实例列表 → 生产实例** 确认 PostgreSQL 版本为 16 或以上。在 **数据库连接** 页面记录主库内网地址和实际端口，通常为 `5432`。在 **账号管理** 中准备两个独立的普通登录账号，已有专用账号可复用。当前文件按 `kb_migrate` 和 `kb_app` 两个账号配置。若实际名称不同，请同步调整本节 SQL、第 4 节连接串及 [03-runtime-grants.sql](./03-runtime-grants.sql) 中的账号名。

| 账号 | 职责 | 本次授予的权限 |
| --- | --- | --- |
| 数据库管理员（DBA） | 在 DMS 创建并持有项目 Schema，管理库连接权限 | 使用现有管理账号，不放入 ACK |
| `kb_migrate` | 运行建表和升级任务，持有自己创建的表 | 连接数据库，在项目 Schema 中使用和创建对象 |
| `kb_app` | API 和两个后台服务日常读写 | 连接数据库、使用项目 Schema，第 7 节再授予表权限 |

无需创建新数据库，也不要将已有 `songcheng-new` 库的所有权转给项目账号。请 DBA 核对两个账号已有的权限及继承角色，避免复用可读写其他业务数据的账号。

在 DMS 中使用有权创建 Schema 和授予数据库连接权限的管理账号，选中 **`songcheng-new`**，先单独执行以下只读查询。

```sql
SELECT current_database() AS db_name, current_user AS login_role,
       current_setting('server_version') AS pg_version;

SELECT nspname, pg_get_userbyid(nspowner) AS schema_owner
FROM pg_namespace
WHERE nspname = 'scai_market_kb';
```

确认第一条的库名为 `songcheng-new`。第二条应返回 0 行。若已存在同名 Schema，先核实所有者、用途和已有对象。不要删除、清空或直接接管已有 Schema。

### 1.2 创建 Schema 并授予基本权限

确认目标正确且 Schema 尚不存在后，在同一 DMS 窗口完整执行下面的代码块。SQL 中库名带连字符，作为对象名称时必须写成 `"songcheng-new"`。连接串和 Job 参数中直接填写 `songcheng-new`。

```sql
DO $kb_setup$
BEGIN
    IF current_database() <> 'songcheng-new' THEN
        RAISE EXCEPTION 'Unexpected database: %', current_database();
    END IF;

    CREATE SCHEMA scai_market_kb;
    GRANT CONNECT ON DATABASE "songcheng-new" TO kb_migrate, kb_app;
    GRANT USAGE, CREATE ON SCHEMA scai_market_kb TO kb_migrate;
    GRANT USAGE ON SCHEMA scai_market_kb TO kb_app;
END;
$kb_setup$;
```

以上操作由 DBA 持有新 Schema，`kb_migrate` 负责创建其中的项目表。无需修改共享库的默认 `search_path`（查找表的顺序），也不要变更 `public` 或其他业务 Schema 的权限。

在 DMS 执行以下查询，确认两行的 `can_connect` 和 `can_use` 均为 `true`，只有 `kb_migrate` 的 `can_create` 为 `true`。不符合时先检查已有权限和角色继承。

```sql
SELECT role_name,
       has_database_privilege(role_name, 'songcheng-new', 'CONNECT') AS can_connect,
       has_schema_privilege(role_name, 'scai_market_kb', 'USAGE') AS can_use,
       has_schema_privilege(role_name, 'scai_market_kb', 'CREATE') AS can_create
FROM (VALUES ('kb_migrate'::name), ('kb_app'::name)) AS roles(role_name);
```

项目的 `app/database.py` 根据 `KB_DATABASE_SCHEMA` 设置每次连接的查找顺序。迁移程序 `app/migrate.py` 在执行时会把历史脚本中的 `public.` 前缀替换为项目 Schema，并记录版本、文件名和内容校验值。**无需手动修改或逐个执行 `db/migrations` 下的 SQL。** 第 7 节的授权脚本已经显式指定 `scai_market_kb`，不依赖 DMS 会话的默认 Schema。

参考 PostgreSQL 16 的 [CREATE SCHEMA](https://www.postgresql.org/docs/16/sql-createschema.html) 和 [GRANT](https://www.postgresql.org/docs/16/sql-grant.html)。

## 2. 允许 ACK 通过内网访问 RDS

在 **ACK → 集群列表 → 生产集群 → 集群信息** 查看 VPC、网络插件及相关交换机。确认与 RDS 位于同一 VPC 后，到 **RDS → 白名单与安全组 → IP 白名单** 新增分组，例如 `ack_scai_market_kb`。保留已有业务的白名单。

| ACK 网络插件 | RDS 一般看到的来源 | 白名单填写范围 |
| --- | --- | --- |
| Terway | Pod 自身的内网 IP | 承载任务和应用的 Pod 交换机实际使用的网段 |
| Flannel | Pod 所在 ECS 节点的内网 IP | 可调度到的节点内网 IP 或对应的必要网段 |

覆盖两个数据库 Job 和三个常驻服务可能使用的节点或交换机。DWS 检查 Job 无需访问 RDS。不要只放行一次性任务当前的 IP，也不要放行 `0.0.0.0/0`。若集群使用自定义地址转换，以 RDS 实际看到的来源为准。确认安全组、网络策略允许访问 RDS 内网端口。

参考 [ACK 访问 VPC 内资源](https://help.aliyun.com/zh/ack/ack-managed-and-ack-dedicated/user-guide/configure-a-pod-to-access-an-external-network) 和 [RDS 白名单配置](https://help.aliyun.com/zh/rds/apsaradb-rds-for-postgresql/configure-an-ip-address-whitelist-for-an-apsaradb-rds-for-postgresql-instance)。

## 3. 确认镜像、节点和访问入口

生产 Jenkins 默认使用清华的 Debian 主仓库、安全更新仓库和 PyPI 镜像。更新流水线后先运行一次 `REFRESH_ONLY`，再重新打开参数化构建。三个地址均可修改或清空。其他参数与 DWS 离线包见仓库 `scai-market-kb/README.md` 的「构建下载配置」。这些参数不写入生产 ConfigMap 和 Secret。

生产流水线使用仓库根目录下的 `scai-market-kb/Jenkinsfile`。先确认 Jenkins 加载了包含「断网检查生产镜像并生成 ACK 清单」阶段的流水线版本，再选择包含同套部署脚本的 Git Tag。Jenkins 从流水线配置分支读取 Jenkinsfile，构建内容取自所选 Tag。只给旧流水线换 Tag 不会新增检查阶段。

1. 在 Gitee 核对目标提交和新 Tag，避免覆盖已发布标签。具有 Docker、Node.js、uv、隔离测试库和 ACR 推送凭据的 Linux 节点运行测试、构建镜像。首次构建需要能访问 GitHub 的钉钉发行包，生产 Pod 从 ACR 拉取镜像，无需从 GitHub 安装 DWS。
2. 镜像检查脚本 `deploy/k8s/check-image.sh` 在推送前按镜像 ID 启动断网、只读的临时容器，检查 linux/amd64、非 root 用户、DWS 路径、临时凭据目录读写、设备命令、应用导入及迁移数量。失败将阻止推送。这里不验证生产 NAS、钉钉出口或实际登录。
3. 成功后在 Jenkins 构建产物中下载 `pushed-image.txt` 和 `scai-market-kb/prod-deploy/`，在阿里云 ACR 确认仓库和标签一致。Jenkins 推送走公网地址，ACK 拉取走同一仓库的 VPC 地址。生成包中 3 个 Job 和 3 个常驻服务共 6 处镜像标签已统一，Job 名字带构建号。部署前再次确认实际制品与镜像匹配。
4. 若需要在本地生成清单，在项目目录运行 `python deploy/k8s/render_release.py 实际Tag 数字构建号 prod-deploy`。使用新的输出目录，避免覆盖原发布资料。仓库中的原始 YAML 含未替换的占位符，**只提交生成的清单**。同一构建重试时使用新的 Job 名称。不要将存储、迁移或凭据文件放入制品目录。

本次对应的集群内网镜像为 `scyy-prod-registry-vpc.cn-hangzhou.cr.aliyuncs.com/scai-ai/scai-market-kb:__KB_TAG__`。

- 当前命名空间为 `default`。正式清单使用已有的应用型负载均衡器（ALB）。核对集群装有 ALB Ingress Controller，名为 `alb` 的 IngressClass 指向目标 ALB，已配置 HTTPS 443 监听和匹配的证书。
- 确认 `scai.songcn.vip` 已解析到目标 ALB，现有业务未占用 `/knowledge/`。保留该前缀并转发到集群内服务的 `8000` 端口。若更换域名或路径，同步调整 `KB_PUBLIC_ORIGIN`、`KB_URL_PREFIX`、Ingress 的域名和路径、就绪探针、ALB 健康检查、OSS 跨域来源及已启用的登录回调。

参考 [ALB 监听与证书配置](https://help.aliyun.com/zh/ack/ack-managed-and-ack-dedicated/user-guide/configure-the-alb-listener-through-the-albconfig/)。

## 4. 在 ACK 逐项填写保密字典和配置项

**在 `default` 命名空间准备 5 个保密字典（Secret）。公共配置项（ConfigMap）由第 8 节的 YAML 创建，手工创建 0 个。** 下表按首次使用账号密码登录、启用私有 OSS、使用固定访问密钥的情况列出。已存在的同名保密字典先核对用途和内容，不要覆盖其他业务凭据。

| 顺序 | ACK 资源名称 | 类型 | 需要手工填写的内容 | 何时用到 |
| --- | --- | --- | --- | --- |
| 4.1 | `acr-pull-secret` | 私有镜像仓库登录密钥 | 已有可用凭据时直接复用。新建时填仓库地址、用户名、密码 | 全部任务和服务拉取镜像 |
| 4.2 | `scai-market-kb-migrate-env` | Opaque | 1 个键 | 预检、建表 |
| 4.3 | `scai-market-kb-web-env` | Opaque | 6 个键 | 网页、API |
| 4.4 | `scai-market-kb-files-env` | Opaque | 6 个键 | 文件处理 |
| 4.5 | `scai-market-kb-source-env` | Opaque | 6 个键 | 来源采集 |
| 4.6 | `scai-market-kb-config` | ConfigMap | 0 个，YAML 已写好 10 个键 | 三个常驻服务共用 |

- **只做第 5、6 节数据库预检和建表**，先准备 4.1 和 4.2 即可。第 8 节启动服务前补齐 4.3 至 4.5。
- **只验证登录和数据库，暂不使用 OSS**，4.3 至 4.5 三个 Secret 仍然都要创建，每个只填 `DATABASE_URL`。不要添加空的 OSS 键。要验收上传、预览和采集，请配齐各自的 OSS 参数。
- **需要钉钉扫码、WorkBuddy 或外部采集**，先完成基础项，再按文末附录将相应键添加到指定 Secret。未启用的功能整组跳过。

### 控制台填写方法

1. 进入 **ACK → 生产集群 → 配置管理 → 保密字典**，选择 `default`，单击 **创建**。每个小节的资源名填在顶部“名称”栏。
2. 4.1 选择“私有镜像仓库登录密钥”。4.2 至 4.5 选择“Opaque”，即自定义键值对类型。每填一行单击 **+ 添加**，左栏填“键名”，右栏只填“值”。例如左栏填 `DATABASE_URL`，右栏从 `postgresql://` 开始，不要把 `DATABASE_URL=` 也粘进去。
3. 表中 `<…>` 是占位符，连同尖括号一起替换。保留键名的大小写和下划线，值两端不要加引号、空格或换行。输入原始值时勾选 **对数据值进行 base64 编码**，由 ACK 完成存储编码。不要自行把整条连接串转成 Base64。
4. 每个 Secret 单独保存。不要把整个 `.env` 文件作为一个键，也不要将密码、连接串或密钥放进 ConfigMap、Git 或截图。

**填写数据库连接串时**，向 DBA 获取主库的 RDS 内网地址、端口和两个账号的密码。示例端口为 `5432`，按实际值调整。主机栏只放域名，不加 `https://`。只对连接串中密码的特殊字符做 URL 编码，例如 `@` → `%40`、`#` → `%23`、`%` → `%25`、`/` → `%2F`。四个连接串的库名都用 `/songcheng-new`，不用拼接 Schema。如实例强制 SSL，按实例策略追加连接参数并挂载所需证书。

### 4.1 镜像拉取凭据 `acr-pull-secret`

先在 ACK **配置管理 → 保密字典** 中切换到 `default` 命名空间，查找 `acr-pull-secret`。已有该凭据时按下表核对，保留原密码，无需重复创建。三个 Job 和三个常驻服务均已引用此名称。Jenkins 推送镜像的凭据独立管理。

| 表单字段 | 当前配置 | 核对说明 |
| --- | --- | --- |
| 名称 | `acr-pull-secret` | 与各 Pod 的 `imagePullSecrets` 一致 |
| 类型 | 私有镜像仓库登录密钥 | ACK 自动生成认证数据，无需自行添加 `.dockerconfigjson` 键 |
| 镜像仓库地址 | `scyy-prod-registry-vpc.cn-hangzhou.cr.aliyuncs.com` | 当前 YAML 的镜像域名，只填域名，不带协议、仓库路径或标签 |
| 用户名 | 有权拉取目标仓库的 ACR 用户 | 使用实际账号，无需 URL 编码 |
| 密码 | 沿用 ACK 中已保存的密码 | 仅在新建或轮换时填写配套的 ACR 登录密码，不要输入页面显示的掩码 |

若凭据只在其他命名空间存在，请在 `default` 中单独配置。确认该账号对 `scai-ai/scai-market-kb` 有拉取权限。运行第 5 节的预检任务时，查看 Pod 事件中该镜像的拉取结果。若出现 `unauthorized` 或 `denied`，优先核对凭据和仓库授权。

### 4.2 数据库迁移 `scai-market-kb-migrate-env`

类型选 `Opaque`，只添加 1 行。两个数据库 Job 从这个 Secret 读取迁移账号的连接串。Job 内已经写好 `KB_DATABASE_SCHEMA=scai_market_kb`，无需先建 ConfigMap。

| 键名 | 值 |
| --- | --- |
| `DATABASE_URL` | `postgresql://kb_migrate:<编码后的迁移密码>@<RDS内网地址>:5432/songcheng-new` |

### 三个应用共用的填写规则

从 **OSS → Bucket 列表 → 生产私有桶 → 概览** 核对桶名、地域和访问域名。以下以杭州桶为例，镜像仓库位于杭州不能证明生产桶也在杭州。请按桶的实际地域填写。三个服务使用同一数据库、同一桶和同一对象前缀，访问密钥从各自获准使用该桶的 RAM 身份获取。每一对 ID 和 Secret 必须配套，填写原值，无需 URL 编码。

### 4.3 网页和 API `scai-market-kb-web-env`

类型选 `Opaque`，按下表添加 6 行。该 Secret 供 `scai-market-kb` 的 `api` 容器使用。

| 键名 | 值 | 填写说明 |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://kb_app:<编码后的应用密码>@<RDS内网地址>:5432/songcheng-new` | 使用运行账号 `kb_app` |
| `OSS_REGION` | `cn-hangzhou` | 桶的地域 ID |
| `OSS_BUCKET` | `<生产私有桶名称>` | 仅桶名，不含域名或目录 |
| `OSS_ENDPOINT` | `https://oss-cn-hangzhou.aliyuncs.com` | HTTPS 服务地址，用户浏览器和 API 均需能访问。不要填仅 VPC 可达的地址 |
| `OSS_ACCESS_KEY_ID` | `<Web访问密钥ID>` | Web 身份的 AccessKey ID |
| `OSS_ACCESS_KEY_SECRET` | `<Web访问密钥Secret>` | 同一对 AccessKey Secret |

### 4.4 文件处理 `scai-market-kb-files-env`

类型选 `Opaque`，按下表添加 6 行。该 Secret 供 `scai-market-kb-file-worker` 使用。

| 键名 | 值 | 填写说明 |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://kb_app:<编码后的应用密码>@<RDS内网地址>:5432/songcheng-new` | 与 Web 相同 |
| `OSS_REGION` | `cn-hangzhou` | 与 Web 相同 |
| `OSS_BUCKET` | `<生产私有桶名称>` | 与 Web 相同 |
| `OSS_ENDPOINT` | `https://oss-cn-hangzhou.aliyuncs.com` | 容器可达的 OSS HTTPS 服务地址，若走内网按桶概览填写对应内网端点 |
| `OSS_ACCESS_KEY_ID` | `<文件处理访问密钥ID>` | 文件处理身份的 AccessKey ID |
| `OSS_ACCESS_KEY_SECRET` | `<文件处理访问密钥Secret>` | 同一对 AccessKey Secret |

### 4.5 来源采集 `scai-market-kb-source-env`

类型选 `Opaque`，按下表添加 6 行。该 Secret 供 `scai-market-kb-source-worker` 使用。启用具体平台采集时还需按附录补充该平台凭据。

| 键名 | 值 | 填写说明 |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://kb_app:<编码后的应用密码>@<RDS内网地址>:5432/songcheng-new` | 与 Web 相同 |
| `OSS_REGION` | `cn-hangzhou` | 与 Web 相同 |
| `OSS_BUCKET` | `<生产私有桶名称>` | 与 Web 相同 |
| `OSS_ENDPOINT` | `https://oss-cn-hangzhou.aliyuncs.com` | 容器可达的 OSS HTTPS 服务地址，若走内网按桶概览填写对应内网端点 |
| `OSS_ACCESS_KEY_ID` | `<来源采集访问密钥ID>` | 来源采集身份的 AccessKey ID |
| `OSS_ACCESS_KEY_SECRET` | `<来源采集访问密钥Secret>` | 同一对 AccessKey Secret |

**如果使用 STS 临时凭据**，在使用临时凭据的每个 Secret 中再添加第 7 行 `OSS_SESSION_TOKEN`，值为 `<本次STS签发的SecurityToken>`。该 Secret 中的 ID 和 Secret 也必须来自同一次签发。固定访问密钥不加此键。当前部署通过环境变量读取凭据，使用临时凭据前应安排到期前更新和重启，避免凭据失效。

**浏览器直传**还需要在 OSS 桶的跨域规则中允许来源 `https://scai.songcn.vip` 发起 `PUT` 请求，允许上传所需的请求头，并向浏览器暴露 `ETag` 响应头。来源只填协议和域名，不带 `/knowledge`。配置跨域不需要把桶设为公开读写。

### 4.6 公共配置项 `scai-market-kb-config`（自动创建）

第 8 节提交 [scai-market-kb.yaml](./scai-market-kb.yaml) 时，文件第一段会创建此 ConfigMap。部署后在 **ACK → 配置管理 → 配置项 → default → scai-market-kb-config** 核对以下 10 行。无需提前手工创建，也不要在三个应用 Secret 里重复填写。

| 键名 | YAML 中的实际值 | 用途 |
| --- | --- | --- |
| `KB_PUBLIC_ORIGIN` | `https://scai.songcn.vip` | 站点域名，不带路径 |
| `KB_URL_PREFIX` | `/knowledge` | 共享域名下的访问路径 |
| `KB_DATABASE_SCHEMA` | `scai_market_kb` | 三个应用在 `songcheng-new` 内使用的 Schema |
| `KB_STORAGE_BACKEND` | `oss` | 私有对象存储 |
| `DWS_EXECUTABLE` | `/opt/dws/dws` | 镜像内置的钉钉工具 |
| `DWS_EMPLOYEE_STATE_DIR` | `/var/lib/kb-employee-dws` | API 和来源进程使用的员工凭据目录 |
| `KB_DWS_REQUIRED` | `true` | 本地启动检查失败时停止 API 或来源进程，启动时不检查外网 |
| `PREVIEW_OFFICE_COMMAND` | `/usr/bin/libreoffice` | Office 文档预览 |
| `PREVIEW_FFMPEG_COMMAND` | `/usr/bin/ffmpeg` | 音视频预览 |
| `SEARCH_PDFTEXT_COMMAND` | `/usr/bin/pdftotext` | 提取 PDF 正文 |

只有生产桶使用项目子目录时才增加可选键 `OSS_OBJECT_PREFIX`。在正式清单第一段的 `data` 下添加，例如 `OSS_OBJECT_PREFIX: "scai-market-kb/prod/"`。填写实际相对目录，不带桶名或开头的 `/`。未使用前缀时省略。已有文件的环境需沿用原前缀，否则应用可能找不到旧文件。

### 4.7 准备 DWS 私有共享存储

先查看 default 中有无 `scai-market-kb-employee-dws`。已有员工授权时，先核对原存储、备份及挂载路径，复用原卷。若旧 PVC 名不同，统一修改检查 Job、API 和来源进程的 claimName。不要用空卷覆盖已有数据，不能通过删除 PVC 处理挂载问题。

首次创建时，在 ACK 的「存储 → 存储类」核对 NAS 动态存储类、独立子目录、回收策略和容量。模板采用 [阿里云 NAS 动态存储卷示例](https://help.aliyun.com/zh/ack/serverless-kubernetes/user-guide/mount-a-dynamically-provisioned-nas-volume) 的 `alicloud-nas-subpath` 和 20Gi，名称和容量须按现场调整。推荐使用 Retain 回收策略，确认目录仅供本应用使用，限制可挂载该卷的工作负载和用户。未配置 NAS 存储类时请先完成 NAS 和存储类配置。不要使用其他项目的共享根目录。

在 default 用 YAML 创建 [00-employee-dws-pvc.yaml](./00-employee-dws-pvc.yaml)，检查访问模式为 ReadWriteMany（多节点读写）。通常应显示 Bound。若存储类采用 WaitForFirstConsumer，创建下一步 Job 后再核对绑定状态。挂载目录须允许 UID/GID 10001 读写，凭据不能对其他业务开放。文件进程不挂载此卷。

### 4.8 预检钉钉出口

用生成的 [00-dws-check.yaml](./00-dws-check.yaml) 单独创建一次性任务。等待 `scai-market-kb-dws-check-__KB_BUILD__` 完成。任务先在同一 PVC 内用随机临时目录验证创建、写入、清理和 DWS 设备命令，再检查钉钉域名解析、HTTPS 连接及证书。任务使用正式镜像，不连接 RDS，不读取已有员工凭据，不发起授权。

- 预检仅从 Web Secret 读取四个可选代理键。直接访问时允许解析并连接 `login.dingtalk.com`、`api.dingtalk.com` 和 `mcp.dingtalk.com` 的 TCP 443。走代理时还需允许连接代理。若使用自建代理，在 Web 与来源 Secret 按需配置 `DWS_PROXY`、`DWS_NO_PROXY`，未指定时检查命令参考 `HTTPS_PROXY`、`NO_PROXY`。检查命令支持直连和 HTTP CONNECT 代理，其他协议不能用该命令确认。不要将代理密码写入 YAML。
- 探测仅发送无登录信息的 HEAD 请求，不跟随跳转。2xx、3xx 及 400/401/403/404/405 表示收到了 HTTPS 响应。403 也可能是网关拦截，须做业务验收。超时、证书失败、服务端故障等会返回非零退出码。Job 限时 180 秒，失败时先排查网络策略、DNS、代理和证书链。
- 三个域名不是完整下载白名单。扫码登录还可能访问 `oapi.dingtalk.com`，附件下载可能需要其他资源域名。生产 API 与来源进程的网络策略可能不同，部署后必须分别复验。网络检查独立于应用启动和健康探针，短时外网故障不会引发重启。

### 4.9 提交前核对

- [ ] 共享目录已绑定且检查 Job 成功，确认 Job 和三个服务使用同一发布版本。
- [ ] 5 个 Secret 都在 `default`。使用固定 OSS 密钥且未开启附加功能时，4 个 Opaque Secret 的键数依次是 **1、6、6、6**，合计 19 个键值对。
- [ ] 两个数据库 Job 使用 `kb_migrate`，三个服务使用 `kb_app`。4 条连接串均指向同一个 RDS 主库的 `songcheng-new`，所有占位符都已替换。
- [ ] 没有添加本地开发专用的 `POSTGRES_*`、`TEST_DATABASE_URL`，也没有单独添加 `DB_HOST`、`DB_PASSWORD` 等应用不读取的键。
- [ ] 已核对 OSS 地域、桶名、网络可达性和每个服务的凭据。若需要附录中的可选功能，已给对应 Secret 添加整组键。

后续变更保密字典或配置项后，需要在 **工作负载 → 无状态** 重启对应服务，使新环境变量生效。修改公共 ConfigMap 时三个服务都要重启。迁移 Secret 变更后，新建的 Job 会读取新值。不要在终端执行会打印全部凭据的命令。

参考 [ACK 保密字典操作](https://help.aliyun.com/zh/ack/ack-managed-and-ack-dedicated/user-guide/manage-secrets)、[OSS Python SDK V2 凭据配置](https://help.aliyun.com/en/oss/developer-reference/2-0-manual-preview-version/)、[OSS 跨域规则](https://help.aliyun.com/zh/oss/user-guide/configure-cross-origin-resource-sharing) 和 [Kubernetes ConfigMap 更新说明](https://kubernetes.io/docs/concepts/configuration/configmap/)。

## 5. 运行只读检查

1. 进入 **ACK → 生产集群 → 工作负载 → 任务 → 使用 YAML 创建资源**，选择 `default`。
2. 完整粘贴 [01-rds-check.yaml](./01-rds-check.yaml)，确认当前集群和镜像版本后创建。该文件已包含 `--check`，独立读取迁移 Secret 和 Schema 配置，无需先提交正式清单。
3. 打开任务 `scai-market-kb-check-__KB_BUILD__`，进入对应 Pod 查看日志。等待任务状态为 `Complete`，核对下列信息。

```text
migration_checked database=songcheng-new schema=scai_market_kb applied=0 total=39
```

先确认日志同时显示 `database=songcheng-new` 和 `schema=scai_market_kb`。`applied=0` 表示项目 Schema 尚未执行迁移，库中其他 Schema 可以已有数据，`total=39` 表示镜像带有 39 份脚本。此任务使用 `--check`，会检查连接、版本、目标库、Schema、建表权限和迁移历史，不执行建表。若已执行数量大于 0，先确认是否为已有项目或上次未完成的部署。不要清库重来。

## 6. 执行数据库初始化或升级

| 01 预检结果 | 操作 |
| --- | --- |
| `applied=0 total=39` | 确认为空 Schema 后运行 02 |
| `applied=37 total=39` | 核对备份并暂停旧服务后运行 02，预期 `migration_complete applied=2 total=39` |
| `applied=38 total=39` | 核对已完成的 0038 后运行 02，应新增 1 份 |
| `applied=39 total=39` | 直接核对第 7 节的运行权限，无需重复迁移 |
| 其他数量或历史校验失败 | 先核实目标库、发布版本和历史，不继续切换 |

0038 新增 `ingest_scope_check`，0039 新增 `agent_action_approval`。预检中的 applied 是库内已有数量，迁移完成日志中的 applied 仅表示本次新增数量。

只读检查通过后，在同一入口完整粘贴 [02-rds-migrate.yaml](./02-rds-migrate.yaml) 并创建。该任务使用与预检相同的镜像、迁移 Secret 和目标 Schema，**会实际写入数据库**。打开任务 `scai-market-kb-migrate-__KB_BUILD__`，确认状态为 `Complete`。首次从空 Schema 执行时，日志应包含以下内容。

```text
migration_start database=songcheng-new schema=scai_market_kb expected=39
migration_complete applied=39 total=39
```

两个任务均使用同一发布镜像，独立读取迁移 Secret，无需提前创建正式服务。每个任务限时 15 分钟，失败后不自动重试，结束 24 小时后可由集群自动清理。及时保存日志。清理任务不会删除 RDS 中的数据。

在 DMS 中用 `kb_migrate` 连接 `songcheng-new`，执行以下查询。

```sql
SELECT current_database(), current_user;

SELECT count(*) AS migration_count, max(version) AS schema_version
FROM scai_market_kb.schema_migrations;

SELECT count(*) AS table_count
FROM information_schema.tables
WHERE table_schema = 'scai_market_kb' AND table_type = 'BASE TABLE';
```

确认库名和账号正确。当前版本应有 39 条记录，最高版本为 39。仅统计 `scai_market_kb`，预期有 56 张表，包括 55 张业务表和 1 张迁移记录表。

## 7. 给应用账号授权

在 DMS 中继续用 **`kb_migrate` 连接 `songcheng-new`**，完整执行 [03-runtime-grants.sql](./03-runtime-grants.sql)，保留整个 `DO` 代码块和末尾验证查询。

脚本先检查当前库名、执行账号、`kb_app` 的连接及 Schema 权限，以及迁移版本。它只对 `scai_market_kb` 中列出的 55 张业务表授予查询、新增、修改和删除权限，对迁移记录表仅授予查询权限。数据库连接和 Schema 使用权限由 DBA 在第 1 节单独授予。

确认授权语句执行成功，末尾查询应返回以下结果。

| applied | latest_version | ledger_read | ledger_write | user_insert | scope_crud | approval_crud |
| --- | --- | --- | --- | --- | --- | --- |
| 39 | 39 | true | false | true | true | true |

`ledger_write=false` 表示应用账号不能改写迁移记录。最后两列验证两张新增表的查、增、改、删四项权限。脚本发现应用账号已有迁移表写权限会中止，请检查账号所有权、已有授权及继承角色。授权完成后，限制迁移凭据的访问范围，常驻应用只使用 `kb_app`。

## 8. 部署正式服务

1. 核对 Web、文件处理和来源采集三个 Secret 中的 `DATABASE_URL` 均为 `kb_app` 连接 `songcheng-new`。正式清单中的 `scai-market-kb-config` 已统一配置 `KB_DATABASE_SCHEMA: "scai_market_kb"`。
2. 确认共享域名的 `/knowledge/` 路由和证书已准备好。创建 Ingress 后可能立即开始接收流量。
3. 进入 **ACK → 生产集群 → 工作负载 → 无状态 → 使用 YAML 创建资源**，选择 `default`，完整粘贴 [scai-market-kb.yaml](./scai-market-kb.yaml)，保留各段之间的 `---`，确认后创建。

正式清单会创建 1 个公共配置项（ConfigMap）、3 个常驻服务（Deployment）、1 个集群内部访问入口（Service）和 1 条域名路由（Ingress）。

| Deployment | 用途 | 检查结果 |
| --- | --- | --- |
| `scai-market-kb` | 网页和 API | 就绪副本 `1/1`，健康检查通过 |
| `scai-market-kb-file-worker` | 文件校验、预览、索引等 | 就绪副本 `1/1`，日志出现 `outbox_worker_started` |
| `scai-market-kb-source-worker` | 外部来源采集 | 就绪副本 `1/1`，日志出现 `outbox_worker_started` |

打开 [生产健康检查](https://scai.songcn.vip/knowledge/healthz)，预期 HTTP 状态码为 200，响应如下。

```json
{"status":"ok","database":"ready","schemaVersion":39}
```

健康检查只显示版本号，不显示实际库名和 Schema。在 ACK 的三个容器终端分别执行以下只读命令，验证应用实际连接的目标。命令不打印连接串或密码。

```sh
python -c "from app.config import require_database_url; from app.database import connect_database; db = connect_database(require_database_url()); print(db.execute('SELECT current_database(), current_schema(), current_user').fetchone()); db.close()"
```

三个结果都应为 `('songcheng-new', 'scai_market_kb', 'kb_app')`。两个后台服务、OSS 文件处理和外部采集需分别验证。

在 API 和来源进程的 Pod 日志中分别确认 `dws_preflight_ok`，来源进程还有 `outbox_worker_started` 和 `DWS_EMPLOYEE_ARCHIVE`。分别在两个容器终端执行以下命令，核对三个域名可达。

```sh
python -m app.dingtalk.employee.preflight --network
```

健康检查成功只说明服务和数据库状态正常。经员工本人同意，在「钉钉工作台 → 我的授权」完成确认，选择一份允许测试的资料执行归档，检查任务完成、目标空间可见。确认两进程共享相同 PVC，维护窗口重建 Pod 后检查授权可复用。失败时保留追踪号，不能把授权码、令牌或私有存储内容写入工单。

## 9. 创建首个管理员并验收

1. 在 **ACK → 工作负载 → 无状态 → scai-market-kb → 容器组 → 终端** 中选择 `api` 容器。仅在首次开户时执行下面的命令，按需替换登录名和显示名。

   ```sh
   python -m app.local_accounts --login-name operator --display-name '配置管理员'
   ```

2. 从命令返回的 JSON 中取出一次性凭据 `token`。在 [生产登录页](https://scai.songcn.vip/knowledge/kb/login) 选择“激活或重置密码”，完成激活并设置密码。避免将凭据贴到工单或聊天记录中。
3. 登录后从「设置 → 空间管理」创建企业空间，在「成员」中为测试账号分配权限。上传一份无敏感内容的测试文档，确认能预览、搜索和下载。若启用了来源采集，再选一条已授权的资料验证入库。
4. 如启用钉钉扫码，回调地址为 `https://scai.songcn.vip/knowledge/auth/dingtalk/callback`。先验证管理员能扫码登录，再考虑开启仅扫码模式。员工钉钉资料授权独立于扫码登录，按第 4.7 和 4.8 节准备存储并检查出口。当前共享域名配置下不启用 `CODEX_MCP_*`。

## 10. 故障处理和后续升级

| 现象 | 优先检查 |
| --- | --- |
| Pod 为 `Pending` 或 `ImagePullBackOff` | 查看 Pod 事件，核对节点架构和资源、ACR 内网访问、镜像标签及 `default` 中的 `acr-pull-secret` |
| PVC 未绑定、FailedMount 或凭据目录不可写 | 检查实际 NAS 存储类、绑定模式、挂载点、网络和 UID/GID 10001 对独立子目录的权限。不能删除原授权卷或开放全员写权限 |
| `dws_preflight_failed` | 核对镜像版本和挂载，检查是否有旧路径覆盖，分别在 API 和来源进程运行离线检查 |
| 网络检查失败 | 按失败域名核对直连或代理出口、DNS 和证书。镜像断网检查成功不代表能联网，禁止关闭 TLS 校验 |
| `CreateContainerConfigError` | 核对命名空间、Secret 名称和 `DATABASE_URL` 键是否存在 |
| 连接超时或密码认证失败 | 核对 RDS 内网地址、端口、来源白名单、账号及密码 URL 编码 |
| `Expected database`、`Expected schema` 或 `missing or inaccessible` | 核对连接串末尾的 `/songcheng-new`、Job 两个预期参数和 `KB_DATABASE_SCHEMA`。检查项目 Schema 是否已创建及账号是否有 `USAGE` |
| `Current role cannot create tables` | 核对 Job 使用的迁移账号及其在目标 Schema 上的建表权限 |
| `is not empty and has no knowledge-base ledger` | 目标 Schema 已有对象却缺少迁移记录。先核对所选 Schema 和已有数据，不要跳过预检或手工补造记录 |
| `Check kb_app database and schema privileges` | 用第 1 节的查询复核 `kb_app` 有 `CONNECT` 和 `USAGE`、无项目 Schema 的 `CREATE`，检查继承的角色权限 |
| `DATABASE_SCHEMA_NOT_READY` 或 `permission denied for table` | 核对迁移任务日志、正式镜像版本、运行账号和第 7 步的授权结果 |
| API 显示 `Running` 但就绪为 `0/1` | 查看就绪探针事件、API 日志和数据库连接，按响应中的 `traceId` 定位 |
| 集群内正常，域名访问失败 | 检查 DNS、ALB 监听与证书、IngressClass、路由前缀和后端健康状态 |
| 登录正常但上传失败 | 检查 Web 使用的 OSS 地址是否可从浏览器访问、私有桶权限、跨域规则及 `ETag` |

项目使用独立 Schema，程序会核对其中的表、视图等对象与迁移记录是否一致。不要把其他项目的表或临时备份表放入 `scai_market_kb`。遇到 `differs from its migration history` 时先核对日志列出的缺失和额外对象，避免误删其他业务数据。

**任务失败时**，先保存日志，核对失败脚本和数据库错误码。迁移程序为每份脚本单独提交事务，先前成功的版本会保留。修复原因后，给重试任务使用新的 `metadata.name`，依次重跑检查和迁移。程序会校验已执行的版本并继续处理剩余脚本。重跑日志中的 `migration_complete applied` 表示本次新增的数量，最终版本以 DMS 查询为准。

**后续发布时**，先核对备份和恢复方案、评估新旧版本兼容性，并安排维护窗口。当前三个 Deployment 均为单副本、`Recreate` 策略，更新时可能短暂停服。更新所有镜像引用和三个 Job 的名称，重新预检、迁移、补齐新增对象的权限，再更新正式服务并复验。当前授权 SQL 仅适用于版本 39，升级时须按新版本审核授权范围。回退应用镜像不会自动回退数据库结构。

## 附录　按需启用的额外键值对

使用账号密码登录、上传、预览和搜索时，可以跳过本附录。以下均为向第 4 节已有的 Secret **追加**键值对，不要新建同名 Secret。缺少实际凭据时，先跳过整个功能组，不要保存示例占位符。

### A. Web 可选项 · `scai-market-kb-web-env`

#### 钉钉扫码登录

启用时在 Web 的 6 个基础键上再加下面 6 行，共 12 行。先用本地账号完成首个管理员激活。钉钉开放平台的登录回调地址必须与下面的值完全一致。

| 键名 | 值 | 说明 |
| --- | --- | --- |
| `KB_DINGTALK_SCAN_LOGIN` | `true` | 开启扫码登录 |
| `KB_DINGTALK_SCAN_ONLY` | `false` | 保留账号密码登录，验证管理员可扫码后才考虑设为 `true` |
| `DINGTALK_CORP_ID` | `<企业CorpId>` | 钉钉企业 ID |
| `DINGTALK_CLIENT_ID` | `<钉钉登录应用ClientID>` | 登录应用的 AppKey 或 Client ID |
| `DINGTALK_CLIENT_SECRET` | `<钉钉登录应用ClientSecret>` | 与上行配套的 AppSecret |
| `DINGTALK_REDIRECT_URI` | `https://scai.songcn.vip/knowledge/auth/dingtalk/callback` | 当前生产登录回调 |

#### WorkBuddy 企业连接器和员工本地助理

两种功能可独立启用。使用企业连接器时配齐前三项，第 4 项默认 `true`。使用员工本地助理时配齐最后三项。

| 键名 | 值 | 说明 |
| --- | --- | --- |
| `WORKBUDDY_CLIENT_ID` | `<企业连接器客户端ID>` | 与连接器注册信息一致 |
| `WORKBUDDY_CLIENT_SECRET` | `<企业连接器客户端密钥>` | 至少 24 个字符 |
| `WORKBUDDY_REDIRECT_URI` | `<企业连接器登记的完整HTTPS回调地址>` | 使用企业连接器给出的精确地址 |
| `WORKBUDDY_REQUIRE_PKCE` | `true` | 启用授权码校验 |
| `KB_WORKBUDDY_LOCAL_CLIENT_ID` | `<本地助理应用ID>` | 使用独立应用 |
| `KB_WORKBUDDY_LOCAL_CLIENT_SECRET` | `<本地助理应用密钥>` | 与上行配套 |
| `KB_WORKBUDDY_LOCAL_KEY` | `<32字节随机密钥的Base64字符串>` | 可用 `openssl rand -base64 32` 生成一次，保存输出字符串，重启沿用 |

本地助理在开放平台注册的回调为 `https://scai.songcn.vip/knowledge/oauth/workbuddy-local/callback`，应用会自动拼出该地址。当前站点使用 `/knowledge` 前缀，**不要添加** `CODEX_MCP_CLIENT_ID`、`CODEX_MCP_CURSOR_SECRET` 或 `CODEX_MCP_REDIRECT_URI`，该组合会导致 API 启动失败。

#### 网页命名提取和回收站

| 键名 | 值 | 何时添加 |
| --- | --- | --- |
| `KB_NAMING_AGENT_URL` | `<获准的命名字段提取服务HTTPS地址>` | 使用外部服务提取命名字段 |
| `KB_NAMING_AGENT_TOKEN` | `<命名服务令牌>` | 仅在服务要求认证时填，值不含 `Bearer ` 前缀 |
| `KB_RETENTION_DAYS` | `<批准的保留天数>` | 企业资料回收站保留期，填 1 到 3650 的整数。未确定前省略，个人空间固定为 7 天 |

### B. 文件处理可选项 · `scai-market-kb-files-env`

默认使用内置正文分析。仅在已批准将文档正文发送给外部标签服务时添加下列键。

| 键名 | 值 | 何时添加 |
| --- | --- | --- |
| `KB_TAG_AGENT_URL` | `<获准的标签分析服务HTTPS地址>` | 使用外部标签服务 |
| `KB_TAG_AGENT_TOKEN` | `<标签服务令牌>` | 仅在服务要求认证时填，值不含 `Bearer ` 前缀 |

### C. 钉钉资料归档 · Web 和来源采集

镜像和公共配置项已提供程序路径、员工凭据目录和严格启动检查。原先指向 `/run/kb-sources/dws` 的旧覆盖值应移除。以下仅为可选设置。企业来源的配置目录与员工授权目录独立。

| 键名 | 值 | 加到哪个 Secret |
| --- | --- | --- |
| `DWS_PROXY` | `http://代理主机:端口` | 按需分别加入 Web 和来源采集 |
| `DWS_NO_PROXY` | 逗号分隔的直连主机 | 与代理配置配套 |
| `DWS_CLIENT_ID` | `<DWS应用ID>` | DWS 使用自有应用时填入运行该工具的服务 |
| `DWS_CLIENT_SECRET` | `<DWS应用密钥>` | 与上一项成对添加 |
| `DWS_CONFIG_DIR` | `/var/lib/kb-dws` | 来源采集使用企业已授权的 DWS 配置目录时添加 |
| `DWS_APPROVED_PROFILE` | `<企业ID>:<授权用户ID>` | 企业来源采集使用，来源凭据引用填 `env:DWS_APPROVED_PROFILE` |
| `KB_DINGTALK_CONFIG_FILE` | `/run/kb-sources/dingtalk.toml` | 仅在改用已挂载的 TOML 文件时填入需要读取它的服务。使用上述环境变量时省略 |

### D. 飞书、腾讯会议和企业微信 · `scai-market-kb-source-env`

仅为实际启用的平台追加。以飞书为例，ACK 左栏填 `FEISHU_APPROVED_APP`，右栏粘贴替换好占位符的整行 JSON，知识库来源配置中的“凭据引用”填 `env:FEISHU_APPROVED_APP`。JSON 内部的双引号必须保留，外面不用再加引号。若已有来源使用其他凭据键名，Secret 中的键必须与 `env:` 后面的名字一致。

| 键名 | 值 | 用途 |
| --- | --- | --- |
| `FEISHU_APPROVED_APP` | 下方飞书 JSON | 来源引用 `env:FEISHU_APPROVED_APP` |
| `FEISHU_MEDIA_HOSTS` | `<飞书媒体域名1>,<飞书媒体域名2>` | 下载飞书会议媒体 |
| `TENCENT_MEETING_APPROVED_APP` | 下方腾讯会议 JSON | 来源引用 `env:TENCENT_MEETING_APPROVED_APP` |
| `TENCENT_MEETING_MEDIA_HOSTS` | `<腾讯会议媒体域名1>,<腾讯会议媒体域名2>` | 下载会议媒体 |
| `WECOM_APPROVED_APP` | 下方企业微信 JSON | 来源引用 `env:WECOM_APPROVED_APP` |
| `WECOM_MEDIA_HOSTS` | `<企业微信媒体域名1>,<企业微信媒体域名2>` | 下载企业微信微盘文件 |

媒体域名按实际获准的下载主机填写，多项用英文逗号分隔。只填域名，不带协议、路径或通配符。JSON 中引用的文件需事先挂载到来源采集容器，填写路径不会自动创建文件。

**飞书**

```json
{"tenant_key":"<租户标识>","app_id":"<以cli_开头的应用ID>","app_secret":"<应用密钥>"}
```

**腾讯会议**

```json
{"app_id":"<企业应用ID>","sdk_id":"<SDK标识>","operator_id":"<获准操作人ID>","secret_id":"<密钥ID>","secret_key":"<密钥>","sts_token_file":"/run/kb-sources/meeting-sts.txt"}
```

**企业微信**

```json
{"corp_id":"<企业ID>","archive_secret":"<会话存档密钥>","archive_library":"/run/kb-sources/libWeWorkFinanceSdk_C.so","private_key_files":{"1":"/run/kb-sources/wecom-key-v1.pem"},"history_days":3,"internal_room_ids":[],"drive_secret":"<微盘密钥>","drive_user_id":"<获准操作人ID>"}
```

上例同时列出会话存档和微盘的参数。按实际启用能力配置，私钥版本号和文件路径必须匹配。仅启用微盘时保留 `corp_id`、`drive_secret`、`drive_user_id` 即可。
