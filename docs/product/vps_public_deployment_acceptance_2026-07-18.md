# VPS Public 部署与验收记录（2026-07-17—2026-07-18）

## 1. 结论

本轮已完成代码合并、VPS 云端更新脚本拆分、Public 多 Adapter 安装、Public 更新模式、固定容器地址、云端用户绑定以及非交易主流程验收。

截至 2026-07-18：

| 项目 | 状态 | 说明 |
| --- | --- | --- |
| `alpaca_adapter` 合并到 `main` | 完成 | `main` 已包含分支提交并推送 |
| 根仓库 `requirements.txt` 恢复 | 完成 | `aa0e8dc1` |
| VPS 更新脚本仅更新 Cloud | 完成 | `/home/ubuntu/deploy_update.sh` 来源于仓库脚本，不再更新本地交易系统 |
| VPS Public 多 Adapter 安装 | 完成 | `sim`、`ibkr_paper`、`alpaca_paper` 均安装并配置；活动 Adapter 为 `alpaca_paper`；未使用 demo 模式 |
| Public 更新模式 | 完成 | 从 GHCR 拉取 `latest`，确认后先备份数据库，再更新容器 |
| `unzip` 自动检测/安装 | 完成 | 安装脚本在缺失时自动安装 |
| Cloud 固定地址 | 完成 | 所有相关服务均使用 `172.21.0.*` |
| 云端 Alpaca 缓存 | 完成 | AAPL `5m/1h/1d`，共写入 1,031 行，三个数据集均为 `ready` |
| 云端 IBKR 缓存 | 暂缓 | IB Gateway 检测到已有会话，连接超时；按“休市期间略过交易相关验证”处理 |
| Demo Studio 非交易主流程 | 部分完成 | 工作流、模板、回测结果、临时 CRUD 通过；Agents 被现行管理员边界拒绝 |
| 本地交易系统非交易验收 | 完成（交易验证暂缓） | ati-guest 登录、绑定、Adapter 状态通过；Orders schema 已重置并恢复健康，休市期间未执行下单验证 |

## 2. Git 与部署脚本

VPS 上可归入源代码的修改均先提交、推送，再同步部署机。关键提交如下：

- 根依赖恢复：`aa0e8dc1 fix(build): restore root Python requirements`
- Public 安全更新模式：public `54c741e`，根指针 `0f8e0264`
- 自动安装 unzip：public `6c17460`，根指针 `c2fa50c3`
- Watchdog license 使用稳定 Redis key：public `47e7e06`，根指针 `ea4582b9`
- 更新时保留 runtime 数据：public `980bafc`、`1b4e0ca`、`ad50aeb`、`b77a7fd`、`3258375`；对应根指针均已推送
- Cloud 固定地址：cloud `168a955`，根指针 `6824c96e`
- Cloud-only VPS 更新脚本：根 `d6bfd947`
- IB Gateway settings 权限修复：public `67da857`，根指针 `391ea6ba`
- Public Watchdog maintenance 配置：public `c3969fc`，根指针 `e6ee0432`
- Public 更新时启用受限的旧 Orders schema 离线预检：public `156582f`，根指针 `8420ca73`

VPS 当前相关仓库版本：

- 根仓库：`main`（Orders 恢复基线 `8420ca73`，并包含本文及后续状态提交）
- Public 子仓库：`156582f`
- Cloud 子仓库：`b3d2ba3`（固定地址 `168a955` 加缓存目录忽略规则）

`/home/ubuntu/deploy_update.sh` 已替换为 `scripts/deploy/deploy_update_cloud.sh` 的部署副本。脚本使用 `ff-only` 更新根仓库和 Cloud 子仓库，只重建 Cloud compose 与 Caddy，不执行 reset/clean，也不更新 `/home/ubuntu/ati-local-runtime`。

旧脚本备份：`/home/ubuntu/deploy_update.sh.backup-20260717T1823Z`。

## 3. 固定网络地址

所有地址均属于外部 Docker 网络 `stack` 的 `172.21.0.0/16`。

### Cloud

| 服务 | 地址 |
| --- | --- |
| cloud-platform | `172.21.0.50` |
| cloud-studio-market-data | `172.21.0.51` |
| cloud-strategy-studio-service | `172.21.0.52` |
| cloud-agents-service | `172.21.0.53` |
| cloud-gateway | `172.21.0.54` |
| cloud-frontend | `172.21.0.55` |
| cloud-official-site | `172.21.0.56` |
| cloud-frontend-studio | `172.21.0.57` |
| cloud-service-watchdog | `172.21.0.58` |

Strategy Studio worker 使用 `172.21.0.10x` 地址，仍保持相同 `172.21.0` 前缀。

### Public 与基础服务

| 服务 | 地址 |
| --- | --- |
| backend / account / orders | `.10` / `.11` / `.12` |
| market-data / risk / strategy | `.13` / `.14` / `.15` |
| simulation / strategy-spec | `.16` / `.17` |
| broker-runner / watchdog / frontend | `.25` / `.26` / `.27` |
| Redis / MariaDB / IB Gateway | `.30` / `.31` / `.32` |

## 4. Public 安装与更新

安装目录：`/home/ubuntu/ati-local-runtime`。

有效配置：

- `BROKER_RUNNER_ENABLED_ADAPTERS=sim,ibkr_paper,alpaca_paper`
- 活动 Adapter：`alpaca_paper`
- Alpaca feed：`iex`
- 匿名访问关闭
- Adapter switch 与 asset capability gate 开启
- 网络前缀：`172.21.0`
- 未启用 demo 模式

Adapter 注册表验收：

| Adapter | installed | configured | active | configuration |
| --- | --- | --- | --- | --- |
| sim | true | true | false | valid |
| ibkr_paper | true | true | false | valid |
| alpaca_paper | true | true | true | valid |

更新模式已多次实际执行。最终一次更新先创建数据库备份，再拉取 GHCR `latest` 并重建容器；日志中凭据字段均脱敏。

数据库备份：

- 安装前全库：`/home/ubuntu/ati-backups/pre-public-20260717T1100Z/all-databases.sql`
- 更新验证：`/home/ubuntu/ati-local-runtime-backups/update-20260717T143418Z/all-databases.sql`
- maintenance 配置更新：`/home/ubuntu/ati-local-runtime-backups/update-20260717T150659Z/all-databases.sql`
- Orders schema 直接重置前：`/home/ubuntu/ati-local-runtime-backups/manual-orders-reset-20260718T011500Z/all-databases.sql`（27,152,595 bytes，另存 SHA-256 校验文件）

IB Gateway 的 `tws_settings` 在更新保留后曾变为 root ownership，导致 `jts.ini: Permission denied`。安装脚本现会在启动 IB 前自动确保目录为 UID/GID `1000:1000`；现有 VPS 目录也已修复，权限错误不再出现。

## 5. Cloud 缓存

使用 Cloud super admin 通过 Gateway 配置：

- Alpaca connection：凭据来自指定 env，写入 secret store，`credentialConfigured=true`；equity/ETF 路由使用 IEX。
- IBKR connection：`ib-gateway:4004`，只读 client ID `91`；future 路由使用 IBKR。

Alpaca AAPL bootstrap：

| 周期 | 状态 | 行数 | 覆盖范围（UTC） |
| --- | --- | --- | --- |
| 5m | ready | 929 | 2026-07-01 12:10 — 2026-07-16 20:50 |
| 1h | ready | 91 | 2026-07-01 12:00 — 2026-07-16 20:00 |
| 1d | ready | 11 | 2026-07-01 04:00 — 2026-07-16 04:00 |

任务 `studio-md-job-770a56a8c3104f368ff974316b1dae22` 完成，`completedDatasets=3`、`fetchedRows=1031`。

第一次 Alpaca 请求因源 env 值保留外层引号而返回 401；按 dotenv 语义去除外层引号并更新 secret store 后重试成功。凭据值未写入本文或命令输出。

IBKR MNQ 1d 任务 `studio-md-job-b67a2940faf447088afd7b15bfd2ca4b` 失败。服务日志为 `API connection failed: TimeoutError()`；IB Gateway UI 同时显示 `Existing session detected`。没有绕过登录或强占已有会话。

## 6. Cloud Demo Studio 验收

用户身份、Pro plan、Studio/Agents/local trading entitlements 均可通过 Gateway 正常读取。

已通过：

- 工作流列表：2 条
- simulation templates：3 条
- 回测列表：7 条，其中 1 条既有 passed run
- Studio run constraints/config
- 工作流校验：HTTP 200，`ok=true`
- 节点配置安全投影、版本列表
- risk templates：26 条；EE templates：5 条
- 既有 passed backtest 的 summary、curves、trades（总计 7,655）、logs（87）
- 临时工作流创建、校验、删除；删除成功，未留下测试工作流

未通过或未执行：

- `/agents/chat/sessions` 与 `/agents/runs` 对 demo 用户返回 403。Cloud Gateway 当前对所有 `/agents/*` 明确设置 `require_platform_admin=True`，与 demo 用户的 `agents.access`/`agents.enabled` entitlement 不一致。该项作为现行授权边界问题记录，未擅自放宽安全策略。
- 仿真列表可读，但没有既有 run；未为 smoke test 消耗用户 credits 创建新仿真。
- App 内 Browser 访问 Studio 时遇到 `ERR_SSL_UNRECOGNIZED_NAME_ALERT`；API Gateway 验收不受影响。

## 7. Cloud 与本地用户绑定

demo 云用户已绑定本地环境，稳定环境 ID 为 `env_150ceb8bbd56`，状态 `active`。本地 Watchdog 的 license state 已同步到相同环境，Watchdog 重建后仍可恢复 active license，证明稳定 Redis key 生效。

本地 ati-guest 非交易验收：

- VPS 内网 `/login`：HTTP 200
- `/auth/me`：HTTP 200，用户角色为 admin
- `/runtime/broker-adapters`：HTTP 200，三个 Adapter 均 valid，`alpaca_paper` 为活动 Adapter

从 VPS 访问公开域名登录接口时收到 Cloudflare `Just a moment...` challenge（HTTP 403）；VPS 内网应用登录成功，因此该结果归类为边缘防护对数据中心来源 IP 的挑战，不是账号或后端认证失败。

## 8. Orders schema 恢复

Public Orders 首次更新后因保留数据库仍是旧 IB 专用 schema 而退出。启动校验报告旧字段仍存在、通用 adapter 字段缺失，导致 backend 无法通过容器 DNS 访问已经退出的 `orders-service`。

标准 Watchdog 维护预检结果为：broker open orders `0`、local active orders `0`、enabled traditional strategies `0`、running Strategy Spec deployments `0`；唯一阻塞项是非零持仓 `2` 个来源计数，实际为同一 Alpaca Paper `TSLA` 持仓 1 股，分别由 broker 与 account 报告。MNQ deployment `1` 已通过正式停止流程写为 `stopped`；其后置 Risk Runtime 清理因旧 `exitEngineSpec` 校验失败返回 500，但停止状态已经持久化。

用户随后明确授权忽略持仓安全门槛并直接 reset schema。执行结果：

- reset 前新增完整 MariaDB 逻辑备份及 SHA-256 校验文件；
- reset 时 `orders=0`、`order_fills=0`，没有可删除的订单或成交历史；
- 删除 Orders 的旧 IB 字段与索引；
- 新增 `adapter_id`、`adapter_order_id`、`adapter_order_ref`、`adapter_metadata`、`adapter_execution_id` 及相应唯一索引；
- 通过 Watchdog action 重启 `algo-trader-orders`；
- 容器 DNS 恢复为 `orders-service -> 172.21.0.12`；
- `/healthz` 返回 `status=ok`，Redis 与 database dependencies 均为 `true`；
- 管理员登录后的 `/services` 返回 Orders `status=online`、`healthy=true`、HTTP `200`，页面使用的状态源已恢复；
- Orders 内部列表接口返回 HTTP 200、`total=0`；数据库复核 `orders=0`、`order_fills=0`；
- `TSLA` 持仓未平仓、未删除或改写；
- `SERVICE_WATCHDOG_PHASE1_OFFLINE_ORDERS_PREFLIGHT` 已恢复为 `0`，Watchdog 已重建并回到默认 fail-closed 配置。

Orders 启动后的 broker sync 对已存在于 Alpaca、但不存在于重置后空库中的历史订单记录输出 `Contextual match unavailable` warning；服务没有因此降级或退出。休市期间未执行新下单、撤单或成交验证。

## 9. 安全清理

完成验证后已删除：

- `/home/ubuntu/.ati-install-secrets`
- `/home/ubuntu/ati-local-runtime.failed-20260717T1330Z`
- `/home/ubuntu/ati-local-runtime.failed-20260717T1340Z`
- `/tmp` 中本轮生成的登录、session、provider、工作流与任务临时 JSON

上述删除不可恢复；正式 runtime env、Cloud secret store、Git 仓库和三份数据库备份均保留。
