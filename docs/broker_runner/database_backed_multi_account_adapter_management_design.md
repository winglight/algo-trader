> 当前运行约定（2026-10-01）：Broker profile 的启用、策略下单和执行设置编辑不以
> validate/verify 或 `current_broker_account_id` 已绑定为前置条件。没有账户绑定时，
> 执行设置使用 `execution.profile.<profile_id>` 保存，执行快照的 `accountId` 为 null；
> 已有账户设置继续按 `execution.account.<account_id>` 读取。切换时不预先连接目标
> adapter 做验证；连接、行情或订单失败由实际运行路径返回具体错误。切换后的
> 进程启动检查仅确认当前 profile 身份，不要求券商连接成功或账户已验证。

# Broker Runner 数据库化多账户 Adapter 管理设计

> 2026-10-21 更新：下文的账户 verified 生命周期、验证接口和启用门槛已废止。
> 运行实现无需账户验证，连接回调自动登记唯一账户身份；当前规则以运维手册为准。

Phase A–F 的部署、迁移、IBKR 单例换号、备份恢复与故障处置见 [数据库化 Broker Profile 运维手册](database_backed_broker_profile_operations.md)。

> 状态：`LOCAL_IMPLEMENTATION_VALIDATED_PENDING_RELEASE`
>
> 初始方案日期：2026-08-25
>
> 修订日期：2026-08-31
>
> 适用仓库：`algo-trader`、`algo-trader/frontend`、`algo-trader-ib`（主项目中的 `public/` 软链接）
>
> 实施补记：2026-08-31 已按人工指令完成 Phase H，以及 Phase I 的“当前账户设置/状态隔离”子集，并使用 Sim Adapter 完成本地验证；组合级跨账户 FX 汇总、portfolio gate 和 enforcement owner 切换仍未发布。

## 1. 目标与最终结论

本方案把 Broker Runner 当前“由环境变量定义一个 Adapter Profile”的模式升级为“已安装 Adapter Type + 数据库化 Broker Account Profile”，但不把 Adapter 软件安装、Docker 编排或 IB Gateway 凭据管理开放给网页。

目标模型：

```text
Installed Adapter Type（安装/更新流程部署的软件能力）
  ├── API-managed Profile（Alpaca、CCXT、ProjectX/Topstep 等，可创建多个账户）
  │     └── Broker Account + Credential + Fund State + Equity History
  └── Deployment-managed Singleton Profile（IBKR）
        └── 单个 IB Gateway + 单个 Broker Account
```

核心决定：

1. Adapter 软件只能在一键安装脚本中由用户选择并安装，或在后续 `--update` 操作中追加安装；网页不能安装、下载或启用未安装 Adapter。
2. 页面中的“新增账户”只实例化已安装的 Adapter Type，不执行 `pip`、镜像拉取、Compose 修改或容器创建。
3. Alpaca、CCXT、ProjectX/Topstep 等不依赖本地 Broker Gateway 的 Adapter 支持同类型多个账户 Profile，并可通过 Broker Runner 安全切换。
4. IBKR 依赖本地单例 `ib-gateway` 容器。本期明确不支持 IB 多账户，也不采用“每个 IB 账户一个 Gateway 容器”的方案。
5. 更换 IB 账户属于部署维护：用户运行受控脚本修改 IB Gateway 环境配置并重建相关容器，网页只显示说明和当前绑定状态。
6. 每个 Broker Account 独立维护最新资金状态、原始权益快照和按纽约自然日聚合的权益台账。
7. 资金数据必须由 Adapter 调用 Broker account API 获得；禁止用订单累计 PnL 推导账户权益或填补权益曲线。
8. 本期多账户改造对 Broker Runner 之外的模块保持透明，仍维持任一时刻只有一个活动交易 Profile。
9. PnL Calendar 的账户分享/权益曲线作为 Phase H 独立实施；Risk Service 先完成当前账户的设置与状态隔离，完整跨账户 portfolio/global gate 继续留在 Phase I 后续子阶段。
10. 多账户管理入口放在顶部 Adapter 下拉框中，打开独立的 Broker Accounts 配置弹窗；不得并入或复用系统 Configuration 弹窗。
11. Broker Accounts 弹窗业务状态独立，但视觉必须复用系统现有 Modal、设计 token、按钮层级、状态标签、表单和卡片规范；不得形成独立视觉语言。

## 2. 范围与非目标

### 2.1 本期范围

- 建立 Installed Adapter Catalog，区分“软件已安装”和“账户已配置”；
- Broker Runner 增加数据库化 Profile CRUD、凭据管理、连接验证和活动 Profile 切换；
- API 型 Adapter 支持同类型多个账户；
- IBKR 只保留一个 deployment-managed Profile；
- 为每个账户采集 Broker 资金状态、持久化权益快照和纽约日台账；
- 主 API 提供只面向已安装 Adapter 的账户管理聚合接口；
- 顶部 Adapter 下拉框新增“管理账户”入口，并提供独立 Broker Accounts 配置弹窗；不新增 Settings 路由，也不复用系统 Configuration 弹窗；
- 弹窗的布局密度、颜色、字体、按钮、表单、卡片、状态反馈和响应式行为与现有主程序保持一致；
- Public 新安装和 `--update` 流程负责 Adapter artifact/plugin/image 的实际安装；
- 提供旧环境变量账户配置的一次性迁移方案；
- 保留现有 Adapter switch gate、preflight、验证和失败回滚。

### 2.2 明确不做

- 不允许网页安装任意 wheel、package、镜像、entrypoint 或容器模板；
- 不允许网页修改 Compose、宿主机路径、Docker command、volume 或 container env；
- 不支持两个 IB 账户并存或在网页中切换 IB 登录；
- 不为每个 IB Profile 创建独立 IB Gateway；
- 不支持多个 Profile 同时接受新订单；
- 不在浏览器返回已保存的明文 credential；
- 不使用订单、成交或策略 PnL 重建 Broker account equity；
- 不在本期改造 Orders、Account、Risk、Strategy、PnL Calendar 的业务合同；
- 不自动平仓、撤单或停止策略来强行完成账户切换；
- 不因删除 Profile 而删除历史权益、审计或未来关联的订单历史。

## 3. 当前实现基线与问题

### 3.1 Adapter 安装和 Registry

当前 Public 安装器已经具备 Adapter 多选和 `--update` 模式：

- `setup_and_run.sh` 交互选择 `sim`、`ibkr_paper`、`alpaca_paper`、`ccxt_crypto`；
- `BROKER_RUNNER_ENABLED_ADAPTERS` 表示已启用类型；
- update 会备份 MariaDB、拉取镜像、安装所选插件并重建容器；
- 每种 Adapter 目前只有一套固定环境变量 namespace。

`projectx_topstep` 并未被删除：它是 Broker Runner 的 built-in Profile，已有 `dry_run`、`read_only` 和受控 `provider_api` 三种 execution mode、专项配置、验证脚本和测试。当前 Public README 明确把 ProjectX/Topstep 排除在公开安装器选项之外，因此“代码已内置”目前不等于“用户已通过安装器安装/启用”。本设计必须显式保留这个 Adapter，并解决安装状态与发行等级的区分。

问题是“插件是否已安装”和“某个 Broker 账户是否已配置”仍被同一组环境变量表达，导致同类型 API Adapter 无法创建多个账户。

### 3.2 IB Gateway

Public 部署只有一个固定 `ib-gateway` service，Broker Runner 通过固定 network alias 和端口连接。IB 登录信息保存在部署环境配置中，修改后必须 recreate Gateway 才会生效。

因此 IB 与 Alpaca/CCXT/ProjectX 的账户管理能力不能被抽象成完全相同的网页 CRUD。前者是本地有状态依赖服务，后者可以由进程按 Profile 创建隔离 client；其中 ProjectX 还必须隔离 dry-run、provider risk 和 pending-intent 持久化状态。

### 3.3 资金状态、PnL Calendar 与全局风控

当前系统已有账户快照和 Redis 日内权益 ledger，但仍存在以下缺口：

- 日权益主要是 runtime cache，不是可长期查询的账户级数据库历史；
- Risk runtime 以单一 active scope 工作，不能同时维护和汇总多个账户；
- PnL Calendar 的 cumulative PnL 和 drawdown 由 Orders 的 `realized_pnl` 按日累计；
- 订单累计 PnL 无法反映入出金、手续费调整、利息、融资、未实现盈亏和 Broker 修正，不能代表真实账户权益；
- 多账户切换后，订单型累计曲线还可能错误地把不同账户串成一条曲线。

## 4. 领域模型与能力分类

### 4.1 Installed Adapter Type

Adapter Type 是随发行包安装并经过审核的软件能力，例如 `sim`、`ibkr_paper`、`alpaca_paper`、`ccxt_crypto`、`projectx_topstep`。

Catalog 至少声明：

| 字段 | 含义 |
| --- | --- |
| `adapter_type` | 稳定的软件类型 ID |
| `installed_version` | 本机实际安装版本 |
| `protocol_version` | Broker SDK 合同版本 |
| `management_mode` | `api_multi_account` 或 `deployment_singleton` |
| `release_tier` | `public` 或 `controlled`；不能用“代码 built-in”代替发行批准 |
| `config_schema_version` | 账户配置 schema 版本 |
| `secret_fields` | 需要加密保存的账户 secret |
| `capabilities` | orders/account/positions/stream 等能力 |
| `available` | artifact、依赖和协议校验是否通过 |

Catalog 只允许安装/更新流程写入或 seed。普通账户 CRUD 无权把 `available=false` 改为 true。

### 4.2 Broker Profile

Broker Profile 是 Broker Runner 内部可切换的账户连接实例。

| 字段 | 含义 |
| --- | --- |
| `id` | 数据库 UUID |
| `profile_id` | 不可变实例 ID，例如 `alpaca_paper_main` |
| `adapter_type` | 已安装的软件类型 |
| `display_name` | 用户可修改名称 |
| `environment` | `SIMULATED/PAPER/LIVE/PROP_FIRM` |
| `management_mode` | 从 Catalog 固化的能力快照 |
| `enabled` | 是否可验证和切换 |
| `lifecycle_status` | draft/validating/ready/degraded/disabled/error/deleted |
| `revision` | 乐观锁版本 |

约束：

- `api_multi_account` 类型允许多个 Profile；
- `deployment_singleton` 类型最多一条未删除 Profile；
- 每个 Profile 绑定且只绑定一个 Broker Account；
- Profile 创建本身不改变活动交易账户；
- 同一时刻仍只有一个 active Profile；
- 创建 Profile 前必须验证 `adapter_type` 已安装且可用，否则返回 `ADAPTER_NOT_INSTALLED`，并提示运行安装器 update。

### 4.3 下游身份合同

本期不重定义现有跨服务 `adapter_id`：

- 下游事件和 API 中的 `adapter_id` 继续表示 Adapter Type；
- `profile_id` 和数据库 `broker_account_id` 先作为 Broker Runner 内部身份；
- Broker 已有的 `account`/masked account 字段继续按现有合同发布；
- 不要求 Orders、Risk、Strategy 和 Account Service 在本期理解多 Profile；
- 需要历史账户归属或多账户并发语义的合同升级，放入后续跨模块阶段。

这样可以保证本期多账户能力只改变 Broker Runner 的配置、连接和切换实现，不把未经计划的 schema 变化扩散到整个系统。

## 5. 目标架构与权限边界

```mermaid
flowchart LR
    INSTALL[One-click Installer / Update] --> ARTIFACT[Adapter Plugins & Images]
    INSTALL --> CATALOG[(Installed Adapter Catalog)]
    UI[Adapter Dropdown<br/>Broker Accounts Modal] --> API[Main API]
    API --> BR[Broker Runner Admin API]
    BR --> CATALOG
    BR --> DB[(Profiles / Accounts / Fund State / Equity)]
    BR --> REMOTE[Alpaca / CCXT / ProjectX Broker APIs]
    BR --> IB[Single IB Gateway]
    IBSCRIPT[IB Reconfiguration Script] --> IBENV[Deployment Env]
    IBENV --> IB
    BR --> ACTIVE[Single Active Trading Runtime]
    DB -. future .-> PNL[PnL Calendar Equity Curve]
    DB -. future .-> RISK[Multi-account Global Risk]
```

- Installer/update：安装 Adapter artifact、拉取镜像、写部署配置、管理固定 Compose 服务；
- Broker Runner：管理数据库 Profile、API credential、Broker client 和账户资金采集；
- Main API/UI：只做已安装类型的账户 CRUD 和安全切换；
- IB reconfiguration script：修改 IB 部署凭据并重建固定 Gateway；
- 网页与 Broker Runner 均不获得 Docker socket，也不写 Compose/env。

## 6. Adapter 安装与更新设计

### 6.1 新安装

一键安装脚本中的顺序必须是：

1. 用户选择需要安装的 Adapter Type；
2. 脚本解析所选类型需要的 plugin、image 和固定依赖服务；
3. 下载并校验签名、版本、SDK protocol 和 image allowlist；
4. 将 plugin 安装到持久化插件目录；
5. seed/update Installed Adapter Catalog；
6. 对需要部署配置的单例类型收集配置，例如 IB Gateway credential；
7. 启动基础设施和应用服务；
8. bootstrap 初始 Profile；
9. 验证 Catalog、Profile、Broker 账户和资金快照。

用户没有选择的 Adapter 不安装。其类型可以出现在“可通过 update 安装”的静态发行清单中，但不能出现在网页可创建账户的列表中。

### 6.2 后续 update 安装

用户需要新增 Adapter Type 时运行 Public update 操作：

```text
installer --update
  -> 显示当前已安装类型
  -> 允许勾选新增类型
  -> 备份数据库与现有配置
  -> 安装缺失 plugin/image
  -> 更新 Catalog
  -> 重建需要加载新 plugin 的 Broker Runner
  -> 健康检查与失败回滚
```

update 默认保留已安装 Adapter。取消勾选不能静默卸载，因为数据库中可能仍有 Profile、credential 和历史数据；卸载必须作为未来独立、带引用检查的维护操作设计。

### 6.3 ProjectX/Topstep 安装等级

`projectx_topstep` 当前虽然内置在 Broker Runner 镜像中，但 Public 安装器有意不提供选择入口。目标设计按以下规则处理：

- built-in 只表示 artifact 随镜像存在，不自动产生 `installed=true` Catalog row；
- 在完成发行审核前，Catalog manifest 标为 `release_tier=controlled`，普通安装菜单和网页都不可见；
- 获得人工发行批准后，只能通过一键安装或 `--update` 菜单选择“TopstepX / ProjectX (controlled)”来启用并 seed Catalog；
- `dry_run` 可以不配置 Provider credential；`read_only` 通过权限受控的 secret file/bootstrap 输入配置 ProjectX username、API key 和账户；
- `provider_api` 不能因安装成功而自动 armed。初始必须保持 kill switch，继续要求本地设备 attestation、当前模板 hash、equity floor、精确账户/合约、read-only soak 和 provider canary；
- 如果决定继续维持“不进入 Public 安装器”的发行政策，它仍必须出现在本设计的 Adapter 能力矩阵中，但只能由受控本地部署流程启用，网页不能绕过该政策。

### 6.4 网页行为

网页只能查询：

```text
GET /runtime/broker-adapter-types?installed=true&available=true
```

页面不提供 Install 按钮。若深链接或过期前端提交未安装类型，服务端返回：

```json
{
  "code": "ADAPTER_NOT_INSTALLED",
  "message": "Run the one-click installer in update mode to install this adapter."
}
```

不得把该错误转换成后台安装 operation。

## 7. 多账户支持矩阵

| Adapter | 连接方式 | 同类型多账户 | 页面创建/切换 | 备注 |
| --- | --- | --- | --- | --- |
| Sim | 进程内 | 可按测试需要 | 是 | 无外部 credential |
| Alpaca | 远程 API | 支持 | 是 | 每个 Profile 独立 key/secret/client |
| CCXT | 远程 API | 支持 | 是 | 每个 Profile 独立 exchange credential 与 target |
| ProjectX/Topstep | 远程 API + 本地 dry-run | 支持（目标设计） | 安装/受控启用后支持 | 每个 Profile 独立 execution mode、credential、账户和状态文件；provider API 默认 disarmed |
| IBKR | 本地 IB Gateway | 不支持 | 否 | 单例 Gateway；换号必须运行维护脚本 |

API 型 Adapter 创建和切换多个账户时：

1. 创建数据库 draft；
2. 解密该 Profile credential 并创建短生命周期只读 client；
3. 调 Broker account API 验证身份和账户能力；
4. 绑定唯一 Broker Account；
5. 取得首个有效资金快照后进入 ready；
6. 用户显式 activate 后，现有 switch orchestrator 重启/重载活动 Adapter runtime；
7. credential 和 client pool 必须按 Profile 隔离，禁止复用另一个账户的 session、stream handler 或缓存。

ProjectX Profile 还必须把 `dry_run_state_path`、`provider_risk_state_path` 和 `provider_pending_state_path` 解析为 Profile 专属持久化路径，并在恢复时验证 profile/account/mode/template identity。任何路径复用或 identity mismatch 都必须 fail closed。

## 8. IBKR 单例方案评估与结论

### 8.1 为什么不采用每账户一个 Gateway

“每个 IB Profile 一个 IB Gateway 容器”的方案不采用，原因包括：

- 每个 Gateway 都是高资源、长生命周期的 GUI/Java 进程，多实例会明显增加内存和 CPU 压力；
- host port、VNC port、container name、network alias、client ID 和持久化 settings 都需要动态分配，容易冲突；
- 登录会话、双重验证、自动重启和 IB 并发登录限制会产生额外不确定性；
- Public 当前 Compose、Watchdog、market-data 和 Broker Runner 都围绕单一 `ib-gateway` 构建；
- 为网页动态创建 Gateway 必须授予 Docker 和宿主机 secret 管理能力，扩大攻击面；
- 账户切换会中断 Broker 和行情连接，不能被包装成普通的无感 CRUD。

### 8.2 为什么不适合在网页中更换 IB 登录

网页操作若要真正生效，必须修改 `middle/.env` 或等价 secret source，并 recreate `ib-gateway`、Broker Runner 及相关长连接消费者。该操作还需要终端级确认、交易安全 preflight、配置备份和失败回滚。把它放在网页会使主 API 间接拥有部署写权限，与现有本地安全边界不符。

结论：

- 本期每个安装实例最多配置一个 IB Profile 和一个 IB Broker Account；
- Broker Accounts 页面把 IB 显示为“由部署管理”，隐藏新增、credential 编辑和账户切换；
- 页面可以查看 masked account、资金状态、最近同步时间和健康状态；
- 用户更换 IB 账户时必须运行维护脚本；
- 更换完成后旧账户历史仍保留，但旧账户绑定 disabled，当前唯一 IB Profile 绑定新账户；
- 不宣称支持 IB 多账户。

### 8.3 IB 账户重配脚本要求

在现有维护脚本基础上新增或扩展专用命令，例如：

```text
./scripts/maintenance/reconfigure_ib_account.sh [--paper|--live] [--dry-run]
```

脚本必须：

1. 检查无运行中/启动中/停止中的策略；
2. 检查无活动订单、partial fill、未知待对账订单和非零持仓；
3. 备份 root/middle env 和当前 Profile 绑定；
4. 交互读取 IB credential，不把 secret 放入 argv 或日志；
5. 原子更新 Gateway env/secret source；
6. recreate 单一 `ib-gateway` 并等待健康；
7. 依赖顺序 recreate Broker Runner、Account、Market Data 等长连接消费者；
8. 只读验证实际 IB account 与预期一致；
9. 更新唯一 IB Profile 与 Broker Account 绑定，同时保留旧账户历史；
10. 获取首个有效资金快照后再解除 gate；
11. 任一步失败时恢复旧配置并重建旧连接；回滚也失败则保持 gate 并要求人工介入。

网页只链接到运维文档，不远程触发该脚本。

## 9. 数据库设计

开发时应使用项目统一 MariaDB migration owner、`ati_shared_sdk.database` 和 repository 模式，不在服务启动路径散落临时 DDL。

### 9.1 `broker_adapter_types`

```text
adapter_type                varchar(64) PK
display_name                varchar(191)
installed_version           varchar(64)
protocol_version            varchar(64)
management_mode             api_multi_account|deployment_singleton
release_tier                public|controlled
config_schema_version       varchar(64)
config_schema_json          json
ui_schema_json              json
capabilities_json           json
available                   boolean
installed_at                datetime(6)
updated_at                  datetime(6)
```

Catalog 是已安装状态快照；entrypoint 和 package/image allowlist 仍由发行代码与安装 manifest 决定。

### 9.2 `broker_adapter_profiles`

```text
id                          char(36) PK
profile_id                  varchar(64) UNIQUE
adapter_type                varchar(64) FK
display_name                varchar(191)
environment                 varchar(32)
management_mode             varchar(32)
enabled                     boolean
lifecycle_status            varchar(32)
configuration_status        valid|invalid|unavailable|unverified
diagnostic_codes_json       json
config_schema_version       varchar(64)
config_json                 json
config_fingerprint          char(64)
current_broker_account_id   char(36) nullable FK
revision                    bigint
created_by / updated_by     varchar(191)
created_at / updated_at     datetime(6)
deleted_at                  datetime(6) nullable
```

普通 CRUD 只能引用 `available=true` 的 Catalog row；`deployment_singleton` 使用数据库约束或事务锁保证同类型最多一条未删除记录；`current_broker_account_id` 明确指向当前绑定，不允许根据最近更新时间猜测；`config_json` 只保存 schema 声明的非 secret 字段。

### 9.3 `broker_adapter_profile_secrets`

```text
profile_id                  char(36) PK/FK
ciphertext                  longblob
nonce                       varbinary
wrapped_data_key            blob
kek_version                 varchar(64)
secret_fields_json          json
updated_by                  varchar(191)
updated_at                  datetime(6)
```

要求：每个 Profile 独立 data key，使用 AEAD envelope encryption；API 只返回 `configured`，更新使用 `keep/replace/clear`。IB Gateway 的部署 credential 不迁入这张表，仍由受控部署 secret source 管理。

### 9.4 `broker_accounts`

```text
id                          char(36) PK
profile_id                  char(36) FK
broker_account_ref_enc      blob nullable
broker_account_ref_hash     char(64) nullable
broker_account_masked       varchar(64) nullable
display_name                varchar(191) nullable
base_currency               varchar(16) nullable
status                      unverified|verified|mismatch|disabled
first_verified_at           datetime(6) nullable
last_verified_at            datetime(6) nullable
last_snapshot_at            datetime(6) nullable
created_at / updated_at     datetime(6)
deleted_at                  datetime(6) nullable
UNIQUE (profile_id, broker_account_ref_hash)
```

API Profile 通常只有一个 active binding；IB 换号时同一 Profile 可以保留多条历史账户记录，但只允许一条 `status=verified`。账户号按敏感信息处理：保存加密值、HMAC 和掩码；业务比较用 HMAC，前端只显示掩码。

### 9.5 `broker_account_fund_state`

保存每个账户的最新资金状态，供列表、健康检查和后续风控快速读取：

```text
broker_account_id           char(36) PK/FK
equity                      decimal(28,8)
cash_balance                decimal(28,8) nullable
buying_power                decimal(28,8) nullable
available_funds             decimal(28,8) nullable
maintenance_margin          decimal(28,8) nullable
initial_margin              decimal(28,8) nullable
unrealized_pnl              decimal(28,8) nullable
broker_daily_pnl            decimal(28,8) nullable
currency                    varchar(16)
equity_source               broker|simulated
broker_observed_at          datetime(6)
received_at                 datetime(6)
source_revision             bigint
quality                     good|degraded|stale|invalid
raw_schema_version          varchar(64)
updated_at                  datetime(6)
```

### 9.6 `broker_account_equity_snapshots`

权益曲线的权威时序数据：

```text
id                          bigint PK
broker_account_id           char(36) FK
equity                      decimal(28,8)
cash_balance                decimal(28,8) nullable
buying_power                decimal(28,8) nullable
unrealized_pnl              decimal(28,8) nullable
broker_daily_pnl            decimal(28,8) nullable
currency                    varchar(16)
equity_source               broker|simulated
broker_observed_at          datetime(6)
received_at                 datetime(6)
source_revision             bigint
quality                     good|degraded
created_at                  datetime(6)
UNIQUE (broker_account_id, source_revision)
```

如果 Broker 没有稳定 revision，使用 `(broker_account_id, broker_observed_at, payload_fingerprint)` 幂等去重。按保留策略对旧高频样本降采样，但不得用订单 PnL 生成缺失样本。

### 9.7 `broker_account_equity_daily`

```text
id                          bigint PK
broker_account_id           char(36) FK
trading_date_ny             date
timezone                    varchar(64)  # 固定 America/New_York
opening_equity              decimal(28,8)
peak_equity                 decimal(28,8)
low_equity                  decimal(28,8)
latest_equity               decimal(28,8)
closing_equity              decimal(28,8) nullable
net_cash_flow               decimal(28,8) nullable
adjusted_equity_change      decimal(28,8) nullable
actual_daily_loss           decimal(28,8) nullable
broker_daily_pnl            decimal(28,8) nullable
currency                    varchar(16)
equity_source               broker|simulated
metric_quality              good|degraded|stale|unknown
first_observed_at           datetime(6)
last_observed_at            datetime(6)
sample_count                int
source_revision             bigint
created_at / updated_at     datetime(6)
UNIQUE (broker_account_id, trading_date_ny)
```

### 9.8 `broker_profile_operations`

保存 create/update/delete/activate 的可恢复状态。validate 是只读探测，不创建 operation、
不修改 Profile revision，也不写账户绑定或资金快照：

```text
operation_id, operation_type, profile_id, status,
step, idempotency_key, actor, correlation_id,
previous_revision, target_revision, error_code,
secret_free_error_message, recovery_json,
created_at, updated_at, completed_at
```

本表不用于从页面安装插件或动态管理 IB Gateway。

## 10. 资金状态与权益算法

### 10.1 数据源合同

每个 Adapter 必须提供规范化的只读 account snapshot 能力，至少包含 `broker_account_ref`、`equity/net_liquidation`、`currency`、`broker_observed_at` 和 `equity_source`。可选包含 cash、buying power、margin、unrealized PnL、Broker Daily PnL 和 cash-flow events。

强制规则：

- `equity` 只能来自 Broker/Adapter account 数据；
- Orders realized PnL 只能用于交易分析、连续亏损交易等订单语义；
- 禁止用 `previous_equity + order_pnl`、累计成交 PnL 或策略 PnL 伪造权益；
- Broker 暂时不可用时保留最后有效值并标记 stale，曲线显示缺口，不做插值回填；
- Broker 修正历史值时保留审计和 source revision，不能静默覆盖更晚样本。
- ProjectX `read_only/provider_api` 的实际账户权益使用 `equity_source=broker`；`dry_run` 账户只能标为 `simulated`，可绘制模拟 Equity Curve，但不得计入真实账户全局亏损。

### 10.2 采集策略

- active Profile 随现有账户事件持续写入；
- inactive `api_multi_account` Profile 由 Broker Runner 使用隔离的只读 client 定期轮询；
- 轮询并发、速率和退避按 Adapter 的 rate limit 配置；
- inactive Profile 的轮询不得注册下单 handler，也不得发布会被下游误认为 active account 的现有实时频道；
- IB 只有一个 deployment-managed Profile，资金采集随单一 Gateway 连接进行；
- 每次有效快照先原子更新 `fund_state`，再追加 `equity_snapshots` 并 upsert 日聚合；
- 数据新鲜度阈值由 Adapter 定义，超时后 `quality=stale`。

### 10.3 纽约日边界

全局风控所需的“每日实际亏损”统一按 IANA 时区 `America/New_York` 的自然日 `[00:00, 24:00)` 计算：

- 所有原始时间戳以 UTC 保存；
- `trading_date_ny = broker_observed_at.astimezone(America/New_York).date()`；
- 必须使用 timezone database 处理夏令时，禁止固定写成 UTC-5；
- 日切基线优先采用纽约午夜前最后一个有效权益；若没有，则使用当日第一条有效快照并把质量标记为 degraded；
- 日切任务和快照写入必须幂等，服务重启不能重置 opening equity；
- 乱序样本不能把 latest/closing 回退到更早 revision。

### 10.4 每日实际亏损

若 Broker 能提供已确认的净入出金：

```text
adjusted_equity_change = latest_equity - opening_equity - net_cash_flow
actual_daily_loss = max(0, -adjusted_equity_change)
```

`net_cash_flow` 中入金为正、出金为负。这样入金不会伪装成盈利，出金不会伪装成交易亏损。

若无法可靠取得 cash flow：

- 仍记录 raw equity change；
- `metric_quality=degraded`；
- 后续全局风控按已审核策略决定使用保守 raw loss 还是 fail closed；
- 不能退回使用订单累计 PnL 作为“实际亏损”。

Broker Daily PnL 单独保存用于诊断和对账，不作为权益曲线的纵轴，也不能在日切时覆盖 opening/closing equity。

### 10.5 Equity Curve

Equity Curve 直接读取 `broker_account_equity_snapshots.equity`，按 `broker_observed_at` 排序：

```text
x = broker_observed_at
y = broker reported account equity / net liquidation
```

长时间范围可以按时间桶选择最后值、最高值和最低值降采样，但不能把订单 PnL 累加后称为 equity。跨币种账户默认分别展示；没有可靠 FX snapshot 时禁止汇总成一条总权益曲线。

## 11. Broker Runner 后端与 API

### 11.1 Database Registry

Broker Runner 启动流程：

1. 从 Installed Catalog 读取本机可用类型；
2. 从数据库读取未删除、enabled Profile；
3. 验证 Profile 指向已安装且协议兼容的 Adapter；
4. 对 API Profile 解密 credential 并生成 typed settings；
5. 对 IB Profile 读取部署提供的固定 Gateway endpoint，不从网页配置容器；
6. 读取 active Profile ID；
7. 只让 active Profile 进入交易 runtime；
8. 为 inactive API Profile 启动受限只读资金采集任务。

数据库不可用时不能使用旧 env 静默开始交易。兼容期只能通过显式 feature flag 进入 legacy 模式。

### 11.2 内部 API

```text
GET    /broker/admin/adapter-types?installed=true
GET    /broker/admin/profiles
POST   /broker/admin/profiles
GET    /broker/admin/profiles/{profile_id}
PATCH  /broker/admin/profiles/{profile_id}
DELETE /broker/admin/profiles/{profile_id}
POST   /broker/admin/profiles/{profile_id}/validate
POST   /broker/admin/profiles/{profile_id}/activate
GET    /broker/admin/profiles/{profile_id}/fund-state
GET    /broker/admin/profiles/{profile_id}/equity
POST   /broker/admin/bootstrap/import
```

要求：仅内部网络和 service authentication；mutation 支持 `Idempotency-Key`；update/delete 要求 `If-Match`；response 永不包含 secret；validation 是严格只读操作，不产生订单、Profile、账户绑定、资金快照或 operation 写入；IB Profile create/credential update 返回 `DEPLOYMENT_MANAGED_ADAPTER`；危险 activate 复用现有 gate、preflight、验证和回滚。

### 11.3 主 API

```text
GET    /runtime/broker-adapter-types?installed=true
GET    /runtime/broker-accounts
POST   /runtime/broker-accounts
GET    /runtime/broker-accounts/{profile_id}
PATCH  /runtime/broker-accounts/{profile_id}
DELETE /runtime/broker-accounts/{profile_id}
POST   /runtime/broker-accounts/{profile_id}/validate
POST   /runtime/broker-accounts/{profile_id}/activate
GET    /runtime/broker-accounts/{profile_id}/fund-state
GET    /runtime/broker-accounts/{profile_id}/equity
GET    /runtime/broker-profile-operations/{operation_id}
```

Profile create 只接受 `management_mode=api_multi_account` 的已安装类型。ProjectX 还必须通过 release-tier/feature gate；IB 详情为只读。

## 12. Profile 生命周期

### 12.1 Create

```mermaid
stateDiagram-v2
    [*] --> validating_input
    validating_input --> persisting_draft
    persisting_draft --> probing_account
    probing_account --> recording_first_fund_state
    recording_first_fund_state --> ready
    probing_account --> error
    recording_first_fund_state --> degraded: snapshot unavailable
```

顺序：校验已安装状态、management mode、ID、schema 和 credential；事务写 Profile/secret/account/operation/outbox；只读验证并绑定账户；取得第一条 Broker fund state；进入 ready；由用户之后显式 activate。

### 12.2 Update、Activate 与 Delete

- metadata 可同步更新；inactive API Profile credential 更新后重新验证；
- active API Profile 的连接更新必须先取得 gate 并完成 preflight；
- 发现账户 HMAC 变化时不得静默改绑，用户应新建 Profile 或走明确的 replace-account 维护流程；
- activate 要求 ready、installed、account verified、资金快照新鲜、revision 未变化，并验证切换后的账户 HMAC；
- active、存在进行中 operation、活动订单、非零持仓或运行中策略时拒绝删除；
- 删除采用 disable + soft delete，历史资金、权益和审计保留，Profile ID 默认不复用。

## 13. 前端设计

多账户管理采用独立弹窗，不新增 `Settings / Broker Accounts` 页面或 `/settings/broker-accounts` route。

### 13.1 Adapter 下拉框入口

顶部 `BrokerAdapterSelector` 下拉框结构调整为：

```text
Adapter Dropdown
  ├── 当前已安装/已配置的 Profile（点击执行现有安全切换）
  ├── divider
  └── Manage broker accounts…（管理账户）
```

行为合同：

- “管理账户”固定放在 Profile 列表之后，不伪装成可切换的 Adapter 项；
- 点击后只关闭下拉框并打开 Broker Accounts 弹窗，不改变 active Profile，不触发 switch/preflight；
- 支持键盘导航、Enter/Space 打开及清晰的 `aria-label`；
- 没有管理权限时隐藏或 disabled，并给出权限说明；读取权限仍可允许打开只读模式；
- Profile 列表为空、加载失败或只有 Sim 时，管理入口仍可独立使用；
- 弹窗不能渲染在下拉框 DOM 内，避免 dropdown clipping、焦点丢失和点击外部事件误关闭。

### 13.2 独立 Broker Accounts 配置弹窗

新增独立组件和状态边界，例如：

```text
frontend/src/components/brokerAccounts/BrokerAccountsModal.tsx
frontend/src/components/brokerAccounts/BrokerAccountList.tsx
frontend/src/components/brokerAccounts/BrokerAccountForm.tsx
frontend/src/components/brokerAccounts/BrokerAccountDetails.tsx
frontend/src/services/brokerProfilesApi.ts
frontend/src/store/slices/brokerProfilesSlice.ts
```

弹窗由 `AppShell` 或等价顶层容器挂载，与 `ConfigurationModal` 是并列 sibling，分别维护 `brokerAccountsOpen` 和 `configurationOpen`。两者不得：

- 互相嵌套；
- 共用 open/close state；
- 把 Broker Accounts 做成 `ConfigurationModal` 的 tab、section 或条件分支；
- 复用系统配置表单的 draft、validation、save action 或 error state；
- 因关闭其中一个弹窗而清空、提交或回滚另一个弹窗的数据。

必须复用无业务状态的基础 UI primitive（Modal shell、Button、Input、Card、Badge、FocusTrap）和全局设计 token，但不能复用 `ConfigurationModal` 业务组件或 reducer。两个弹窗必须有独立的 lazy chunk、错误边界、loading/dirty/confirm-close 逻辑和 API service。

系统 Configuration 弹窗不再展示 Broker Profile、账户 credential、多账户 CRUD 或“管理账户”的第二入口，保证唯一入口位于 Adapter 下拉框。

### 13.3 弹窗信息架构与新建向导

桌面端使用大尺寸 modal，内容区包含账户列表和选中账户详情；窄屏可切换为列表/详情两级视图，但仍属于同一独立弹窗。

列表显示 display name、Adapter Type、masked account、management mode、active/enabled/health、equity、currency、buying power、最近 Broker observed time 和 freshness。同类型 API Profile 分行显示。

新建向导只列出 installed、available、`api_multi_account` 类型；按 Catalog schema 录入连接配置和 credential；动作名称为“验证 Broker 账户”，不能显示“安装 Adapter”；首次资金快照完成后才进入 ready；用户另行决定是否 activate。

在弹窗中点击“设为活动账户”仍调用现有 activate API 和安全切换状态机。成功后同时刷新弹窗列表及顶部 Adapter 下拉框；失败只在弹窗显示 operation 错误，不应关闭弹窗或改变当前选择。

### 13.4 IB 展示

IB 卡片显示：

```text
Management: Deployment-managed
Multiple accounts: Not supported
To replace the IB account, run the documented maintenance script on the host.
```

IB 卡片没有 Add another account、Edit credential 或 Rebuild Gateway 按钮。

### 13.5 安全与 UX

- secret 只显示已配置/未配置，keep/replace/clear 明确区分；
- 弹窗不可接受 image、entrypoint、package URL、Docker 参数或 host path；
- operation 通过 WebSocket 更新；revision conflict 要求刷新；
- fund state stale 必须明显展示，不能继续显示成实时值；
- `ADAPTER_NOT_INSTALLED` 只展示 update 命令说明，不自动安装。
- 打开系统 Configuration 弹窗时若 Broker Accounts 弹窗已打开，UI 应阻止第二个业务弹窗叠加，或先经过 dirty-state 检查关闭当前弹窗；不得静默丢弃编辑内容。

### 13.6 与现有页面一致的视觉规范

附图只作为信息结构参考，不是最终视觉规范。图中“大面积空白 + 超大信息卡片 + 蓝色选中边框 + 所有操作均为灰色描边按钮”的表现不得直接实现。Broker Accounts 弹窗必须以当前主程序设计体系为权威：

- 使用现有 `components/modals/Modal.tsx` 的 header、close、backdrop、content、footer、尺寸和阴影行为，不自建全屏白色容器；
- 使用 `styles/global.css` 已定义的主题 token，包括 `--color-primary`、`--color-primary-soft`、surface、border、text、spacing 和 radius；业务 CSS 禁止复制一套硬编码蓝色/灰色 palette；
- 字体继承全局 font stack，标题、正文、辅助文字和字段 label 沿用其他弹窗的层级与行高，不放大成独立营销页面风格；
- 卡片使用现有 surface、subtle border、radius 和紧凑 padding；账户详情优先使用两至三列 description grid 或紧凑 row，不为单个 `Adapter`、`Management`、`Buying power` 分别创建占满整行的超大卡片；
- 账户列表选中态使用 `--color-primary-soft`、primary border/indicator 和系统 focus ring；active、selected、ready 是三个不同语义，不得只靠同一种蓝色背景表达；
- 状态 Badge 复用统一 semantic variant，并同时显示文字或图标：`ready/healthy` 为 success，`degraded/stale` 为 warning，`error/mismatch` 为 danger，`disabled` 为 neutral；不能只靠颜色传达状态；
- 表单输入、select、secret 状态、validation error、empty/loading/skeleton/toast 均复用现有组件或样式约定；
- Recent Broker Equity 使用现有图表、表格或 description-list 视觉规范，至少展示时间和值/币种/质量；不得像附图一样只罗列时间戳而没有 equity value。

按钮必须有明确层级，不能全部使用相同的粗灰色描边：

| 操作 | 视觉层级 | 要求 |
| --- | --- | --- |
| Add account | Primary | 使用系统绿色 primary；可带现有加号图标；每个视图最多一个主要 CTA |
| Set active | Primary | 仅在选中非 active 且满足切换条件时为 primary；执行中显示 loading 并禁用重复提交 |
| Edit | Secondary | 白色/透明 surface + subtle border，使用标准 secondary button |
| Validate | Secondary | 与 Edit 同级，不抢占主要 CTA；执行中显示进度 |
| Delete | Danger | 使用系统 danger 文字、边框或 soft background，与普通操作留出间距，并二次确认 |
| Close/Cancel | Secondary/Ghost | 放在标准 footer 位置，行为与其他弹窗一致 |

实现约束：

- 视觉 primitive 可以且应该共享；“独立于 Configuration 弹窗”只指业务组件、状态和 API 独立，不代表重新设计 Modal/Button/Card/Badge；
- 如果当前项目缺少统一 `Button`/`Badge` primitive，应先提取最小共享组件或统一 variant class，再用于 Broker Accounts，禁止在 `BrokerAccountsModal.module.css` 内复制五套临时按钮；
- hover、active、focus-visible、disabled、loading 和 destructive confirmation 状态都必须覆盖；
- 操作栏在桌面端按 primary/secondary/danger 分组，在窄屏按系统响应式规则换行或堆叠，不能溢出弹窗；
- 支持中英文长度变化，按钮不得依赖固定文本宽度；
- light/dark 或未来主题只能通过 token 切换，不能依赖截图中的纯白背景和固定颜色；
- 实现前选取现有 Modal、Orders、Strategy/Spec 等稳定页面作为视觉基线，设计评审时并排比较，而不是只审查当前弹窗自身。

## 14. Phase A–F 跨模块透明边界

Phase A–F 只改变 Broker Runner 的 Profile 存储、API client 构造、账户切换与资金采集：

- Orders 仍只向 active Adapter 下单；
- Account Service 仍消费 active account 频道；
- Risk Service 仍只对 active scope 执行现有规则；
- Strategy 不感知 Profile 集合；
- PnL Calendar 仍保留现有订单统计，直到后续阶段显式迁移；
- 顶部 selector 可以显示 Broker Runner 提供的 Profile display data，并承载唯一的“管理账户”弹窗入口，但不能暗示并行交易。

透明不等于忽略未来需求。Broker Runner 本期必须先保存稳定的 `profile_id`、`broker_account_id`、资金快照和时间戳，为后续合同升级提供权威来源。

## 15. Phase H/I 实施状态与后续计划

### 15.1 Phase H：PnL Calendar 多账户分享与 Equity Curve

目标：PnL Calendar 可选择并分享指定 Broker Account，原“累计 PnL 变化图”改为真实 Equity Curve。

状态：已本地实施并使用 Sim Adapter 验证。Calendar 与分享显式绑定 `broker_account_id`，曲线读取 `broker_account_equity_daily`，分享修订固化 masked account、币种、时间范围、data cutoff、quality 和 equity source；发布时若 cutoff 已变化则拒绝旧快照。Orders 指标仅保留为 trade analytics，不再作为 Equity Curve fallback。

后端计划：

- calendar/share query 显式接收 `broker_account_id`，禁止依赖当前 active account；
- 权益 series API 读取 `broker_account_equity_snapshots`，日/周/月按纽约时区处理；
- share snapshot 固化账户掩码、币种、时间范围、数据截止时间、质量和 equity source；
- Orders 增加稳定的 account attribution 后才允许按账户过滤；
- 历史订单缺少归属时标为 legacy/unattributed，不能猜测归入当前账户；
- 不同币种账户没有可靠 FX 数据时不合并曲线。

前端计划：

- 增加 Broker Account selector；
- cumulative PnL chart 替换为 equity value chart，drawdown 从 equity series 计算；
- 日交易 PnL、胜率、品种和时段等订单分析可保留，但标为 trade analytics；
- share 页面显示账户范围、币种、纽约时区和 stale/degraded 提示；
- 空档期显示缺口，不用订单 PnL 补线。

验收：两个账户得到两条独立、由 Broker 快照产生的曲线；分享链接重放同一账户和数据截止版本，不受后来 active account 切换影响。

### 15.2 Phase I：Risk Service 多账户全局风控

目标：Risk Service 从单一 `_scope` 升级为同时维护每账户状态，并提供跨账户全局 gate。

状态：账户隔离子集已本地实施并使用两个同为 Sim Adapter 的账户验证。全局风控设置、runtime state、halt/status 和 Redis key 均以 `broker_account_id` 隔离；主系统设置入口只允许读写当前 active Broker Account，避免同一 Adapter 下的账户共享阈值。下列 portfolio/global 汇总、FX snapshot、跨账户 gate 和 enforcement owner 切换仍是后续工作，不能把当前账户级实现表述为完整 Phase I。

- Redis/SQL runtime key 以 `broker_account_id` 为主键，不再由单个进程级 active scope 覆盖；
- 每账户维护 opening/peak/latest equity、actual daily loss、freshness、halt 和阈值；
- Broker Runner 为所有可监控账户提供资金快照流或数据库 outbox；
- 同时计算 `portfolio_adjusted_equity_change = Σ FX(adjusted_equity_change)`、净组合亏损 `max(0, -portfolio_adjusted_equity_change)` 和保守毛亏损 `Σ FX(actual_daily_loss)`；具体 gate 使用哪一个必须成为显式、可审计的 risk policy，不能含糊地称为“总 PnL”；
- 多币种先按带时间戳的可靠 FX snapshot 转为配置的 risk base currency；FX 缺失或 stale 时 fail closed，不直接相加；
- 区分 account halt 与 portfolio/global halt；全局 halt 阻止所有账户开仓，但允许 reduce-only/close；
- 资金 stale、身份 mismatch、日切未完成或 currency 未知时明确 fail closed；
- API、状态页、通知和审计展示账户级贡献与全局合计；
- 并发切换、延迟快照和乱序事件按 account/revision 幂等处理。

迁移期间不能让旧 active-scope 风控和新全局风控重复触发强平。需要 shadow calculation、差异指标和单一 enforcement owner 切换门禁。

### 15.3 其他提前规划的影响

| 模块 | 影响 | 计划 |
| --- | --- | --- |
| Orders/Trade Ledger | 订单未必有稳定 `broker_account_id` | 后续 additive schema；提交时固化 Profile/Account，历史未知值不猜测回填 |
| Account 页面 | 当前主要展示 active account | 后续增加只读多账户总览；交易动作仍只针对 active account |
| Strategy lifecycle | 切换账户会改变资金、持仓和执行目标 | activate/IB 重配继续阻断运行中策略；未来可显式绑定策略到账户 |
| Position/Order reconcile | 不同账户的 broker order ID 可能重复 | 后续幂等键加入 broker account scope |
| Notifications/Audit | 只写 Adapter 名称会混淆 | 增加 masked account/profile display name，永不记录账户全号 |
| Reporting/Export | CSV/API 可能混合账户 | 增加 account filter、currency、timezone、source quality |
| Backup/Retention | 高频 equity snapshots 增长较快 | 定义热数据保留、降采样、归档和恢复一致性检查 |
| Monitoring | 只监控 active Adapter 不够 | 增加每账户 snapshot age、poll errors、rate-limit、identity mismatch |
| FX/Portfolio aggregation | 跨币种权益不能直接求和 | 引入版本化 FX snapshot 和 risk base currency；无可靠 FX 时禁止聚合 |
| Entitlement/Sharing | 分享链接可能泄露账户信息 | 只显示 masked ID，share token 固化权限、账户和数据截止版本 |

## 16. 安装、迁移与回滚

### 16.1 新安装 bootstrap

- 安装脚本先完成 Adapter 选择和 artifact 安装；
- Catalog seed 成功后才能创建 Profile；
- API Adapter 初始账户可以由安装脚本通过 stdin 调 bootstrap CLI 创建；
- IB credential 仍进入权限受控的 deployment env/secret source；
- bootstrap 输入不得出现在 argv、日志或 Docker labels；
- 安装失败回滚 Catalog revision、插件目录和新建 Profile，不影响原有安装。

### 16.2 旧配置迁移

1. 读取旧 `BROKER_RUNNER_ENABLED_ADAPTERS`，映射为 Installed Catalog；
2. 校验插件实际存在，不能仅因 env 有名称就标 installed；
3. Sim/Alpaca/CCXT/ProjectX 旧单套配置迁为同名 legacy Profile；ProjectX 同时迁移 execution mode 和状态文件 identity，但不因迁移自动 arm provider API；
4. API credential 加密写入 Profile secret 表；
5. IB 创建唯一 deployment-managed Profile，Gateway credential 保留在部署 secret source；
6. 只读验证 Broker account 并写入首个资金快照；
7. 映射原 active selection；
8. 所有验证成功后才写 migration marker；
9. 迁移幂等，fingerprint 不同不得静默覆盖页面更新过的配置。

### 16.3 回滚

- migration 采用 additive change；
- API Profile 更新保留 previous revision/credential version；
- active switch 失败恢复原 Profile；
- IB 重配脚本恢复备份 env 并 recreate 原单例 Gateway；
- 不删除历史 fund state/equity/audit；
- DB 故障不能自动 fallback 到过期 env 账户开始交易；
- 无法验证真实 Broker account 时保持交易 gate。

## 17. 实施阶段与门禁

### Phase A：Catalog、身份和数据库基础

增加 Catalog、Profile/Account/Fund State/Equity schema、credential encryption、API multi-account 与 deployment singleton 约束。

门禁：未安装类型无法创建；同一 deployment singleton 无法创建第二条记录。

### Phase B：Broker Runner API 多账户

实现 Database Registry、Alpaca/CCXT/ProjectX CRUD、credential/client/cache 隔离、ProjectX 持久化状态路径隔离、只读验证和 safe activate，下游合同保持兼容。

门禁：两个同类型 fake/API 账户可创建和切换，任何时刻只有一个 active trading runtime。

### Phase C：账户资金与 Equity Ledger

实现 Adapter snapshot contract、active stream + inactive API polling、fund state、raw snapshots、纽约日聚合、freshness、quality 和乱序处理。

门禁：权益全部可追溯到 Adapter snapshot；禁用 Orders PnL fallback；DST 日切测试通过。

### Phase D：IB 单例与运维脚本

实现 deployment-managed UI、singleton guard、reconfigure 脚本和回滚，移除动态多 Gateway 设计。

门禁：网页无法创建第二个 IB；脚本失败时恢复旧连接或保持 gate。

### Phase E：Public Installer/Update 与迁移

新安装先选 Adapter 再安装；update 可追加 Adapter；完成 Catalog seed、legacy import、离线和回滚验收。

门禁：网页永远不能使未安装 Adapter 变为 installed；update 成功后页面才出现该类型。

### Phase F：Adapter 下拉入口、Broker Accounts 弹窗与本期验收

完成 Adapter 下拉框管理入口、独立 Broker Accounts 弹窗、API Profile CRUD、fund state/equity preview、IB 只读提示、WebSocket operation 和审计。移除系统 Configuration 弹窗中的任何 Broker Account 管理入口或状态耦合。视觉实现必须通过与现有 Modal/Orders/Strategy 页面并排评审及响应式 visual regression，附图中的临时蓝色选中态和统一灰色描边按钮不能作为验收结果。

### Phase H（本地已验证）：PnL Calendar/Share Equity Curve

已按 15.1 实施并通过 Sim Adapter 本地验证；发布仍需独立审核。

### Phase I（部分本地已验证）：Multi-account Global Risk

当前账户设置/状态隔离已完成；完整 portfolio/global gate 继续按 15.2 做 shadow 验证并切换 enforcement owner。

## 18. 测试与验收矩阵

### 18.1 单元与集成测试

- installed/available Catalog 校验；
- API multi-account 和 IB singleton 约束；
- Profile revision 和 secret keep/replace/clear；
- envelope encryption、account HMAC、client/cache 隔离；
- fund state 原子更新和 snapshot 幂等/乱序/Broker correction；
- New York 日切、夏令时开始/结束的 23/25 小时日；
- actual daily loss 与 cash-flow adjustment；
- 严禁 Orders PnL fallback；
- inactive polling 不发布 active-account 业务事件；
- ProjectX 三种 execution mode 正确 dispatch，多个 Profile 的 dry-run/provider risk/pending state 不交叉；
- ProjectX controlled release gate 不可被网页绕过，provider API 安装后仍保持 disarmed；
- safe activate、stale snapshot、account mismatch 和 rollback；
- API mutation 不能触发 Docker/plugin install；
- 高频 snapshot 降采样不改变日 opening/closing。

### 18.2 前端交互测试

- Adapter 下拉框在 Profile 列表末尾、divider 之后显示“管理账户”；
- 点击管理入口不触发 Adapter activate/switch 请求；
- 弹窗打开后 focus trap、Escape、返回焦点和键盘导航正确；
- Broker Accounts 弹窗与系统 `ConfigurationModal` 是两个独立组件、独立 lazy chunk 和独立 open state；
- 系统 Configuration 弹窗没有 Broker Accounts tab、表单或第二入口；
- 两个业务弹窗不会叠加，dirty 表单关闭前需要确认；
- 账户 create/edit/validate/activate 的 loading、error 和 revision conflict 不污染系统配置状态；
- activate 成功后弹窗与 Adapter 下拉框同步刷新，失败时 active Profile 不变且弹窗保持打开；
- viewer 进入只读弹窗，admin 才能看到 mutation 操作；
- IB 在弹窗中保持 deployment-managed 只读状态；
- 弹窗复用现有 `Modal` shell 和全局 theme token，不出现独立硬编码 palette、radius、shadow 或 font stack；
- Add account/Set active 使用 primary variant，Edit/Validate 使用 secondary，Delete 使用 danger，Close/Cancel 使用 secondary/ghost；
- active、selected、ready、stale、error 等状态具有不同且可访问的语义表达，不仅依赖颜色；
- Recent Broker Equity 同时显示 equity value、currency、observed time 和 quality，不只显示时间戳；
- 对 default/hover/focus/disabled/loading/error/confirm-delete 状态做组件或 visual regression 覆盖；
- 至少在桌面、窄屏、中英文和长账户名称场景保存截图，并与现有系统弹窗/页面并排评审；
- 静态检查或 code review 拒绝在 Broker Accounts 样式中复制临时按钮 palette；如无共享 Button/Badge，应先提取 variant primitive。

### 18.3 Public 安装与 update

| 场景 | 预期 |
| --- | --- |
| 新装仅 Sim | 只安装/seed Sim |
| 新装 Alpaca + CCXT | 对应 plugin 安装后才允许页面建账户 |
| 未安装 Alpaca 后从页面提交 | `ADAPTER_NOT_INSTALLED`，无下载或容器操作 |
| update 新增 Alpaca | 保留原类型，安装成功后 Catalog 可见 |
| 未批准的 ProjectX controlled release | 普通安装菜单和网页不可见，即使代码已 built-in |
| 受控安装/update 启用 ProjectX | Catalog 可见；dry-run/read-only 可配置；provider API 仍 disarmed |
| update 失败 | 恢复 plugin/Catalog/配置，不影响原 active Adapter |
| 新装单 IB | 一个 Gateway、一个 deployment-managed Profile |
| 尝试第二个 IB | UI 无入口，API 返回 `DEPLOYMENT_MANAGED_ADAPTER` |
| IB 脚本换号成功 | 单例 Gateway 重建，账户验证和首个资金快照成功 |
| IB 脚本换号失败 | 恢复旧配置或保持 gate |

### 18.4 安全测试

- 任意 package/image/entrypoint/command/volume/path 注入被拒绝；
- 网页服务没有 Docker socket 和 env 写权限；
- credential 不出现在 response、log、trace、audit、argv、labels；
- 非管理员 CRUD、path traversal 和 ID 注入被拒绝；
- ciphertext 跨 Profile 复制无法解密；
- soft-deleted Profile ID 不复用；
- share/列表永远只显示 masked account。

## 19. 本期完成标准

1. Adapter 只能经一键安装选择或后续 update 安装；
2. 页面只列出已安装且 available 的 Adapter，不能触发安装；
3. Adapter 下拉框提供唯一的“管理账户”入口，点击不触发 Adapter switch；
4. Broker Accounts 使用独立弹窗，未并入、嵌套或复用系统 Configuration 弹窗的业务状态，同时严格复用系统 Modal、设计 token 和语义化按钮/状态样式；
5. Alpaca/CCXT/ProjectX 等 API-managed Adapter 可以创建至少两个隔离 Profile 并安全切换；
6. ProjectX 的 `dry_run`、`read_only`、`provider_api` 能力保留；controlled release gate、Profile 专属状态和 provider 默认 disarmed 均有验收；
7. 任一时刻只有一个 active trading Profile；
8. IB 只允许一个 deployment-managed Profile，不支持网页创建第二账户；
9. IB 换号通过有 preflight、备份、重建、验证和回滚的宿主机脚本完成；
10. 不存在“每个 IB 账户一个 Gateway 容器”的实现或验收要求；
11. 每个账户有独立最新资金状态、原始权益快照和纽约日 ledger；
12. 真实 Equity 和每日实际亏损的原始数据来自 Adapter/Broker account API；ProjectX dry-run 明确标为 simulated；
13. 代码中不存在以 Orders 累计 PnL 回填 equity 的 fallback；
14. Broker 数据缺失时标记 stale/degraded 并保留曲线缺口；
15. Phase A–F 对 Orders、Risk、Strategy、Account 和 PnL Calendar 的原有合同保持兼容，Phase H/I 通过 additive account identity 合同升级；
16. PnL Calendar equity curve/share 已完成本地验证；multi-account global risk 的账户隔离子集已验证，portfolio/global gate 仍有明确后续门禁；
17. Profile CRUD、切换、资金采集、迁移、审计、安全、交互和视觉回归测试通过；
18. 部署、IB 重配、备份恢复和故障处置文档完成；
19. 人工审核批准后才可开始生产实现或真实账户验证。

## 20. 需要人工确认的设计决策

1. 本期只支持单 active Profile，不支持多账户并发交易；
2. Adapter 安装只归安装器和 update，网页永远不安装 Adapter；
3. 多账户管理的唯一入口位于顶部 Adapter 下拉框；
4. Broker Accounts 弹窗独立于系统 Configuration 弹窗，不作为其 tab/section，也不共用业务 state；视觉层必须复用系统 Modal、theme token、Button/Card/Badge variant；
5. API 型 Adapter（包括 ProjectX/Topstep）支持同类型多账户；
6. ProjectX 当前 `release_tier=controlled`；是否将其加入普通 Public 安装菜单需要单独发行批准；
7. ProjectX provider API 即使安装也默认 disarmed，继续执行既有 attestation/soak/canary 门禁；
8. IBKR 是 deployment-managed singleton，不支持多账户；
9. 更换 IB 账户必须运行脚本并重建单一 Gateway；
10. 不采用每个 IB 账户一个 Gateway 容器；
11. 本期不改变跨服务 `adapter_id` 语义；
12. 每个账户独立保存 Broker fund state 和 equity snapshots；
13. 每日实际亏损固定按 `America/New_York` 自然日计算；
14. Equity Curve 只允许使用 Broker account equity，不允许累计订单 PnL；模拟账户曲线必须显式标为 simulated；
15. cash flow 不可靠时标记 degraded，不能以订单 PnL 替代；
16. PnL Calendar/share 已按 Phase H 迁移为账户 Equity Curve，发布前仍需审核；
17. Risk Service 已完成 Phase I 的当前账户设置/状态隔离，完整 portfolio/global gate 仍在后续 Phase I；
18. 跨币种全局汇总必须有可靠 FX snapshot，否则 fail closed/禁止聚合；
19. 历史订单缺少账户归属时保持 unattributed，不做猜测式回填。
