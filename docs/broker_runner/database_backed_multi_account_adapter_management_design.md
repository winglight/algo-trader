# Broker Runner 数据库化多账户 Adapter 管理完整设计方案

> 状态：`AWAITING_HUMAN_APPROVAL`
>
> 方案日期：2026-08-25
>
> 适用仓库：`algo-trader`、`algo-trader/frontend`、`algo-trader-ib`（主项目中的 `public/` 软链接）
>
> 开发门禁：本文件仅为设计与实施计划。未经人工审核并明确批准，不得开始生产代码、数据库迁移、安装脚本、容器或发布流程的修改。

## 1. 目标与结论摘要

本方案把当前“由环境变量定义 Adapter Profile”的模式升级为“数据库持久化的 Broker Account Profile”，并保留现有受控切换、交易门禁和失败回滚机制。

目标模型如下：

```text
Adapter Type（受审核的软件能力）
  └── Broker Profile（用户创建的 Adapter/账户实例）
        ├── Connection Configuration
        ├── Exactly One Selected Broker Account
        ├── Optional Dependency Container(s)
        ├── Account Risk Settings
        └── Daily Account Equity Ledger
```

例如，同一个 `ibkr_paper` Adapter Type 可以创建：

```text
ibkr_paper_main       -> IB 账户 U****001 -> IB Gateway 容器 A
ibkr_paper_secondary  -> IB 账户 U****002 -> IB Gateway 容器 B
```

顶部切换器看到的是两个独立 Profile，而不是一个 `ibkr_paper` 类型。订单、账户快照、持仓、风控状态和审计事件中的 `adapter_id` 从此表示 Profile 实例 ID；Adapter 软件类型使用新的 `adapter_type` 字段表达。

本方案的核心决定：

1. Adapter Type 与 Profile 实例分离，同一种 Adapter 可以创建多个账户实例；
2. Profile、账户绑定、非敏感配置、加密凭据元数据、容器状态、账户风控和每日权益记录均持久化到 MariaDB；
3. Redis 只保存活动选择、切换门禁、短期缓存和实时状态，不再作为 Adapter 配置的唯一来源；
4. Public 安装脚本仍可交互录入 Adapter，但通过一次性 bootstrap 命令写入数据库，不再把 Adapter 配置写入 `.env`；
5. 浏览器只调用主 API，Broker Runner 提供内部 CRUD 和验证能力，Service Watchdog 是唯一允许操作 Docker 的组件；
6. UI 只能创建“已安装、已审核、在 Catalog 白名单内”的 Adapter Type 实例，不能输入任意镜像、Python entrypoint 或容器命令；
7. Account Risk 从通用 Configuration 弹窗迁出，与 Profile/账户维护合并到同一个 Broker Accounts 页面；
8. 删除采用停用加软删除，历史订单、账户、权益和审计数据不得级联删除；
9. 所有会影响活动账户连接的更新必须复用现有 switch gate、preflight、重启、验证和回滚状态机；
10. 第一阶段继续保持任一时刻仅一个活动交易 Profile，不在本方案中引入多账户同时交易。

## 2. 范围、非目标与安全边界

### 2.1 本期范围

- Broker Runner 增加数据库化 Profile 的增删改查、配置校验和只读探测；
- 主 API 增加浏览器使用的 Profile 管理聚合接口；
- 主程序前端增加 Broker Accounts 管理页面；
- 同一种 Adapter Type 支持多个 Profile/账户；
- Profile 创建和更新可触发对应依赖容器的创建、更新、启动、停止或删除；
- Public 交互安装和非交互安装将 Adapter 配置写入数据库；
- 账户记录、账户风控和每日权益台账绑定到 Profile 下的账户记录；
- 对现有环境变量 Profile、Redis 风控设置和活动选择提供一次性迁移；
- 保留现有 Adapter 安全切换状态机和 Orders 执行门禁。

### 2.2 明确不做

- 不允许用户通过 UI 安装任意 Adapter wheel、镜像或执行命令；
- 不支持多个 Profile 同时接受新订单；
- 不在浏览器返回已保存的明文 credential；
- 不通过编辑 Docker Compose 文件来动态增加账户实例；
- 不删除或重写历史订单中的 Adapter 身份；
- 不因删除 Profile 而删除历史账户权益、成交或审计记录；
- 不在本阶段改变 Broker SDK 的下单、行情或持仓业务语义；
- 不自动平仓、撤单或强制停止策略来完成编辑/删除/切换；
- 不在未审核前修改任何代码或执行真实容器变更。

### 2.3 “新 Adapter”的两种含义

必须在产品和 API 中区分：

1. 新 Profile 实例：例如为第二个 IB 账户创建 `ibkr_paper_secondary`。用户可以在 UI 中完成；
2. 新 Adapter Type：例如增加一个当前软件从未支持的券商插件。这需要代码审查、镜像构建、协议测试和发布，不能由 UI 动态安装。

这是必要的安全边界。允许页面接受任意 entrypoint、image、command 或 volume，实质上等于向本地系统开放远程代码执行与宿主机 Docker 控制权。

## 3. 当前实现基线与缺口

### 3.1 当前 Profile Registry

当前实现位于：

- `src/broker_runner/profile_models.py`
- `src/broker_runner/profile_registry.py`
- `src/broker_runner/profile_settings.py`
- `src/broker_runner/settings.py`
- `src/broker_runner/active_selection.py`
- `src/broker_runner/application.py`

现状：

- `profile_id` 同时承担“Adapter 类型”和“Adapter 实例”两种身份；
- Registry 由 `BROKER_RUNNER_ENABLED_ADAPTERS` 构造；
- 每种类型只有一套固定 settings namespace，例如 `BROKER_RUNNER_IB_*`；
- `profile_settings(profile_id, env)` 从环境变量加载配置；
- Adapter manifest 被要求 `manifest.adapter_id == profile_id`；
- Broker Runner 只运行当前活动 Profile；
- 活动 Profile 保存在 Redis `broker_runner:active_adapter_id`；
- 主 API 已有安全切换 orchestrator、全局 gate、preflight、Watchdog restart 和 rollback。

因此，当前模型无法表达两个 `ibkr_paper` 实例，也无法为每个实例保存不同账户、凭据、Gateway 地址和风险配置。

### 3.2 当前容器模型

- Broker Runner 是一个固定 Compose service；
- Public 的 IB Gateway 是一个固定 `ib-gateway` service；
- Alpaca、CCXT 等远程 API Adapter 没有本地依赖容器；
- Service Watchdog 已是容器 restart 的授权边界；
- 浏览器和 Broker Runner 不应直接获得 Docker socket。

单个固定 `ib-gateway` 无法服务两个独立 IB 登录实例。动态 Profile 也不应通过不断改写 Compose 文件实现。

### 3.3 当前 Public 安装配置

`public/setup_and_run.sh` 当前把下列配置写入 `.env`：

- enabled/default Adapter；
- IB Gateway 与 IB client 配置；
- Alpaca key/secret；
- CCXT credential 与目标配置；
- Adapter provider 和 plugin path。

这与“Adapter 配置保存到数据库”的目标冲突，也无法自然表达重复类型实例。

### 3.4 当前账户风控

账户风控正在向 Adapter 维度隔离，但当前 Adapter ID 仍是静态类型 ID。目标模型必须进一步升级为：

```text
Profile instance -> selected broker account -> account risk settings/runtime
```

风险设置和每日权益数据最终以内部 `broker_account_id` 为主键，而不是以 Adapter Type 或可修改的显示名称为主键。

## 4. 领域模型与身份合同

### 4.1 Adapter Type

Adapter Type 表示随软件发布的受审核能力，例如：

```text
sim
ibkr_paper
alpaca_paper
ccxt_crypto
projectx_topstep
```

Adapter Type 定义：

- plugin entrypoint；
- SDK protocol compatibility；
- 配置 JSON Schema 和 UI hints；
- secret 字段；
- 是否需要依赖容器；
- 容器模板与允许的镜像；
- 配置字段变更影响范围；
- capabilities 与 paper/live 限制。

这些可由数据库保存展示快照，但 executable entrypoint、镜像和容器模板必须以代码白名单为最终权威，不能由普通 CRUD 修改。

### 4.2 Broker Profile

Broker Profile 是用户可管理的 Adapter/账户实例。

建议身份字段：

| 字段 | 用途 |
| --- | --- |
| `id` | 数据库内部 UUID，不对用户展示 |
| `profile_id` | 不可变、全局唯一、可读的实例 ID，例如 `ibkr_paper_main` |
| `adapter_type` | Adapter 软件类型，例如 `ibkr_paper` |
| `display_name` | 用户可修改名称，例如“IB 主账户” |
| `environment` | `SIMULATED/PAPER/LIVE/PROP_FIRM` |
| `enabled` | 是否可被验证和选择 |
| `lifecycle_status` | draft/provisioning/ready/degraded/disabled/error/deleted |
| `revision` | 乐观锁版本 |

约束：

- `profile_id` 创建后不可修改；
- ID 格式继续使用当前小写字母、数字和下划线规则；
- 一个 `adapter_type` 可以对应任意多个 Profile；
- 每个 Profile 必须且只能绑定一个“被选中的交易账户”；
- 如果 Broker 返回多个账户，Profile 必须进入 `account_selection_required`，用户选择后才能 ready；
- 若用户需要使用同一登录下的另一个账户，应创建另一个 Profile；
- display name、账户掩码和 Adapter Type 共同显示，避免两个 IB 实例无法区分。

### 4.3 下游 `adapter_id` 语义

为了最小化 Orders、Account、Risk、Strategy 和 Audit 的 schema 变化：

- 对外和事件中的 `adapter_id` 改为 Profile 实例的 `profile_id`；
- 新增 `adapter_type` 表示插件类型；
- 新增 `broker_account_id` 表示数据库账户 UUID；
- 历史 `adapter_id=ibkr_paper` 被视为迁移后 legacy Profile `ibkr_paper`，不重写历史记录；
- Broker SDK Adapter 返回的静态类型身份由 Runner identity wrapper 转换为 Profile 身份；
- SDK manifest 增加 `adapter_type` 与 `profile_id`，并在兼容期保留 `adapter_id=profile_id`。

示例：

```json
{
  "adapter_id": "ibkr_paper_secondary",
  "profile_id": "ibkr_paper_secondary",
  "adapter_type": "ibkr_paper",
  "broker_account_id": "4bd6...",
  "broker_account_masked": "U****002"
}
```

禁止继续使用 `adapter_id == adapter_type` 的隐含判断。所有 `if adapter_id == "ccxt_crypto"` 一类分支需要迁移为读取 `adapter_type` 或 capability。

## 5. 目标架构

```mermaid
flowchart LR
    UI[Main Frontend<br/>Broker Accounts Page] --> API[Main API<br/>Profile Management Orchestrator]
    API --> BR[Broker Runner Internal Admin API]
    BR --> DB[(MariaDB<br/>Profiles / Accounts / Config)]
    API --> RISK[Risk Service]
    RISK --> DB
    RISK --> REDIS[(Redis runtime cache)]
    API --> SWITCH[Existing Switch Orchestrator]
    API --> WD[Service Watchdog<br/>Container Reconciler]
    WD --> DOCKER[Docker Engine]
    BR --> ACTIVE[Active Adapter Runtime]
    ACTIVE --> SIDECAR[Profile Dependency Container<br/>e.g. IB Gateway]
    ACTIVE --> ACCOUNT[Account snapshots]
    ACCOUNT --> DB
    ACCOUNT --> RISK
```

### 5.1 组件职责

#### Broker Runner

- Adapter Type Catalog 查询；
- Profile CRUD 的领域校验和数据库持久化；
- 配置 schema 校验；
- credential 加解密；
- Profile 只读连接探测；
- 账户发现、选择和绑定；
- 从数据库加载活动 Profile；
- 输出 secret-free desired container spec；
- 发布带 Profile 和 Account 身份的事件。

#### Main API

- 浏览器认证、授权和审计；
- 对 Broker Runner、Risk Service 和 Watchdog 做聚合；
- 管理 create/update/delete/reconcile 的长事务状态；
- 活动 Profile 变更继续使用现有安全切换 orchestrator；
- 通过 WebSocket 推送 Profile operation 和 container status。

#### Service Watchdog

- 唯一持有 Docker socket 的组件；
- 按受审核 container template reconcile 依赖容器；
- 创建、更新、启动、停止和删除 Profile 容器；
- 校验 image digest、network、mount、healthcheck 和 labels；
- 不接收任意 image、command、volume 或 privileged 参数；
- 不持久化或回传明文 credential。

#### Risk Service

- 持久化账户风控设置；
- 维护 Redis 中的实时执行状态；
- 按账户记录每日权益聚合；
- 向 Orders 提供活动账户风控 gate；
- 账户数据过期、绑定缺失或风险状态不可用时 fail closed，reduce-only/close 仍允许。

#### Account Service

- 消费活动 Profile 的账户、持仓和 PnL；
- 使用 `profile_id + broker_account_ref` 解析数据库 `broker_account_id`；
- 发布含 `profile_id`、`adapter_type`、`broker_account_id` 的账户和持仓事件；
- 不根据最后收到的任意事件猜测活动账户。

## 6. 数据库设计

本节为逻辑 schema，开发时应使用项目现有 `ati_shared_sdk.database`、MariaDB migration lock 和 repository 模式实现，不在服务启动代码中散落临时 DDL。

### 6.1 `broker_adapter_types`

记录受审核 Catalog 的可展示快照。

```text
adapter_type                varchar(64) PK
display_name                varchar(191)
plugin_name                 varchar(191)
source_kind                 builtin|package
environment_options_json    json
config_schema_version       varchar(64)
config_schema_json          json
ui_schema_json              json
container_template_version  varchar(64) nullable
installed_version           varchar(64) nullable
protocol_version            varchar(64) nullable
available                   boolean
created_at / updated_at     datetime(6)
```

说明：Catalog 表只用于查询、版本对比和 UI schema。实际 entrypoint、image allowlist 和 container command 仍由代码定义。

### 6.2 `broker_adapter_profiles`

```text
id                          char(36) PK
profile_id                  varchar(64) UNIQUE
adapter_type                varchar(64) FK
display_name                varchar(191)
environment                 varchar(32)
enabled                     boolean
lifecycle_status            varchar(32)
desired_runtime_state       running|stopped
configuration_status        valid|invalid|unavailable|unverified
diagnostic_codes_json       json
config_schema_version       varchar(64)
config_json                 json
config_fingerprint          char(64)
revision                    bigint
created_by / updated_by     varchar(191)
created_at / updated_at     datetime(6)
deleted_at                  datetime(6) nullable
```

`config_json` 只保存非 secret 配置。服务器必须丢弃 schema 未声明的字段。

### 6.3 `broker_adapter_profile_secrets`

```text
profile_id                  char(36) PK/FK
ciphertext                  longblob
nonce                       varbinary
wrapped_data_key            blob
kek_version                 varchar(64)
secret_fields_json          json
secret_fingerprint          char(64)
updated_by                  varchar(191)
updated_at                  datetime(6)
```

要求：

- envelope encryption；
- 每个 Profile 独立 data key；
- AES-256-GCM 或等价 AEAD；
- associated data 至少包含 profile UUID、adapter type 和 schema version；
- API 只返回 `configured: true/false`，永不返回 ciphertext、长度、前后缀或 hash；
- 更新语义为 `keep/replace/clear`，不能用空字符串意外覆盖；
- 日志、错误、审计、OpenAPI 示例、Docker labels 中不能包含 secret。

### 6.4 `broker_accounts`

每个 Profile 在创建时同时创建一条账户记录；连接验证前可以是 unverified。

```text
id                          char(36) PK
profile_id                  char(36) UNIQUE FK
broker_account_ref_enc      blob nullable
broker_account_ref_hash     char(64) nullable
broker_account_masked       varchar(64) nullable
display_name                varchar(191) nullable
base_currency               varchar(16) nullable
status                      unverified|selection_required|verified|mismatch|disabled
first_verified_at           datetime(6) nullable
last_verified_at            datetime(6) nullable
last_snapshot_at            datetime(6) nullable
created_at / updated_at     datetime(6)
deleted_at                  datetime(6) nullable
```

账户号按敏感信息处理：保存加密值、不可逆 HMAC 和掩码。业务比较使用 HMAC，前端仅显示掩码。

### 6.5 `broker_account_risk_settings`

```text
broker_account_id                    char(36) PK/FK
max_intraday_drawdown_ratio          decimal(12,8)
max_loss_streak_trades               int
consecutive_loss_days_threshold      int
halt_duration_days                   int
single_trade_max_loss                decimal(28,8) nullable
daily_max_loss                       decimal(28,8) nullable
weekend_force_close                  boolean
timezone                             varchar(64)
trading_day_boundary                 time
revision                             bigint
updated_by                           varchar(191)
created_at / updated_at              datetime(6)
```

所有值必须有服务端范围校验。货币金额的币种来自账户 base currency；若币种未知，金额型 gate 不得静默执行。

### 6.6 `broker_account_equity_daily`

```text
id                          bigint PK
broker_account_id           char(36) FK
trading_date                date
timezone                    varchar(64)
opening_equity              decimal(28,8)
peak_equity                 decimal(28,8)
low_equity                  decimal(28,8)
latest_equity               decimal(28,8)
closing_equity              decimal(28,8) nullable
net_equity_change           decimal(28,8)
broker_daily_pnl            decimal(28,8) nullable
external_cash_flow          decimal(28,8) nullable
risk_adjusted_daily_pnl     decimal(28,8) nullable
currency                    varchar(16)
first_observed_at           datetime(6)
last_observed_at            datetime(6)
sample_count                int
source_revision             bigint
created_at / updated_at     datetime(6)
UNIQUE (broker_account_id, trading_date)
```

每日只持久化聚合，不把每次心跳都作为一行写入。更新使用原子 upsert，并拒绝覆盖较新的 `source_revision/observed_at`。

### 6.7 `broker_profile_containers`

```text
id                          char(36) PK
profile_id                  char(36) FK
role                        varchar(64)   # ib_gateway 等
container_name              varchar(191) UNIQUE
image_reference             varchar(512)
image_digest                varchar(191)
template_version            varchar(64)
desired_spec_hash           char(64)
observed_spec_hash          char(64) nullable
desired_state               running|stopped|absent
observed_state              pending|creating|running|unhealthy|stopped|error|absent
container_id                varchar(191) nullable
health_message              varchar(512) nullable
last_reconciled_at          datetime(6) nullable
created_at / updated_at     datetime(6)
UNIQUE (profile_id, role)
```

### 6.8 `broker_profile_operations`

保存 create/update/delete/reconcile/validate 的可恢复状态：

```text
operation_id, operation_type, profile_id, status,
step, idempotency_key, actor, correlation_id,
previous_revision, target_revision, error_code,
secret_free_error_message, recovery_json,
created_at, updated_at, completed_at
```

操作事件同时写 outbox，再由 WebSocket/Audit publisher 发送，避免数据库已提交但 UI 永远收不到状态。

## 7. 配置 Schema 与 Adapter Catalog

每个 Adapter Type 提供版本化 schema，例如：

```json
{
  "field": "gateway_host",
  "type": "string",
  "secret": false,
  "required": true,
  "impact": "sidecar_recreate",
  "ui": { "group": "connection", "order": 20 }
}
```

`impact` 只能取：

- `metadata_only`：显示名称等，不重启；
- `risk_reload`：只刷新风险缓存；
- `adapter_restart`：重启 Broker Runner active runtime；
- `sidecar_recreate`：重建依赖容器；
- `immutable`：不允许更新，必须新建 Profile。

服务端使用 Catalog schema 进行：

- 必填、类型、范围、枚举和互斥校验；
- paper/live 安全限制；
- secret 分离；
- 影响分析；
- UI form schema 输出；
- desired container spec 计算。

前端 schema-driven form 只负责展示，服务端仍是最终验证者。

## 8. Broker Runner 后端修改

### 8.1 Registry Repository 化

将当前：

```python
AdapterProfileRegistry(enabled_profile_ids, env)
profile_settings(profile_id, env)
```

替换为概念上的：

```python
DatabaseAdapterProfileRegistry(repository, catalog, credential_store)
registry.load_profile(profile_id)
```

加载步骤：

1. 从数据库读取未删除、enabled 的 Profile；
2. 根据 `adapter_type` 查代码 Catalog；
3. 验证 schema version 和插件安装状态；
4. 解密该 Profile 的 credential；
5. 生成插件 typed settings；
6. 加载插件；
7. 用 identity wrapper 把插件类型身份映射成 Profile 实例身份；
8. 校验 capabilities、environment 和选定账户。

Broker Runner 启动不再依赖 `BROKER_RUNNER_ENABLED_ADAPTERS` 或各 Adapter credential env。MariaDB 不可用时不能使用旧 env 静默启动交易；迁移兼容必须由显式 feature flag 控制。

### 8.2 内部管理 API

Broker Runner 暴露仅供主 API/本地 bootstrap 使用的内部接口：

```text
GET    /broker/admin/adapter-types
GET    /broker/admin/profiles
POST   /broker/admin/profiles
GET    /broker/admin/profiles/{profile_id}
PATCH  /broker/admin/profiles/{profile_id}
DELETE /broker/admin/profiles/{profile_id}
POST   /broker/admin/profiles/{profile_id}/validate
POST   /broker/admin/profiles/{profile_id}/select-account
GET    /broker/admin/profiles/{profile_id}/desired-containers
POST   /broker/admin/bootstrap/import
```

要求：

- 仅内部网络；
- 使用 service-to-service token 或 mTLS；
- mutation 支持 `Idempotency-Key`；
- update/delete 要求 `If-Match` revision；
- API response 永不包含 secret；
- validation 默认只读，不注册长期 stream handler，不允许 order side effect；
- create 默认进入 `draft/provisioning`，不能立即成为 active；
- delete 是 soft delete，且必须通过安全 blocker 检查。

### 8.3 现有 `/broker/profiles` 兼容

保留现有只读接口，但返回数据库实例：

```json
{
  "profile_id": "ibkr_paper_secondary",
  "adapter_type": "ibkr_paper",
  "display_name": "IB 次账户",
  "account_id": "...",
  "account_masked": "U****002",
  "container_status": "running",
  "active": false
}
```

现有顶部栏和切换 orchestrator 继续消费该接口，只需去除静态 ID 假设。

## 9. 主 API 设计

浏览器使用的 API 保持在现有 `/runtime` 控制面：

```text
GET    /runtime/broker-adapter-types
GET    /runtime/broker-adapters
POST   /runtime/broker-adapters
GET    /runtime/broker-adapters/{profile_id}
PATCH  /runtime/broker-adapters/{profile_id}
DELETE /runtime/broker-adapters/{profile_id}

POST   /runtime/broker-adapters/{profile_id}/validate
POST   /runtime/broker-adapters/{profile_id}/reconcile
POST   /runtime/broker-adapters/{profile_id}/activate
POST   /runtime/broker-adapters/{profile_id}/select-account

GET    /runtime/broker-adapters/{profile_id}/account-risk
PUT    /runtime/broker-adapters/{profile_id}/account-risk
GET    /runtime/broker-adapters/{profile_id}/equity-daily
GET    /runtime/broker-profile-operations/{operation_id}
```

### 9.1 Create 请求

```json
{
  "profile_id": "ibkr_paper_secondary",
  "adapter_type": "ibkr_paper",
  "display_name": "IB 次账户",
  "environment": "PAPER",
  "config": {
    "client_id": 41,
    "read_only": false
  },
  "secrets": {
    "username": { "action": "replace", "value": "..." },
    "password": { "action": "replace", "value": "..." }
  },
  "account_risk": {
    "max_intraday_drawdown_ratio": 0.05,
    "daily_max_loss": 1000
  }
}
```

返回 `202 Accepted` 和 operation，不把长时间容器创建/连接验证放在 HTTP 请求生命周期中。

### 9.2 Update 请求

- 必须携带 `If-Match: <revision>`；
- secret 使用 `keep/replace/clear`；
- 服务端返回 impact plan；
- metadata/risk-only 更新可同步完成；
- active Profile 的连接或容器更新转异步 maintenance operation；
- revision 冲突返回 409；
- 同一 Profile 同时只允许一个 mutation operation。

### 9.3 Delete 规则

以下情况拒绝删除：

- Profile 当前 active；
- 有未完成 switch/profile operation；
- Broker 或 Orders DB 有挂单、partial fill、未知待对账状态；
- 有非零持仓；
- 有 running/starting/stopping 的策略或 Strategy Spec deployment；
- 依赖服务不可达；
- 账户身份未能可靠确定。

允许删除时：

1. `enabled=false`；
2. desired container state 设为 absent；
3. Watchdog 停止并删除运行容器；
4. Profile 和账户软删除；
5. 历史 Orders、Risk Equity、Audit 保留；
6. credential ciphertext 可按 retention policy 做 cryptographic erase；
7. profile ID 默认永久保留，避免历史身份被新账户复用。

## 10. Profile 生命周期和事务

### 10.1 Create Saga

```mermaid
stateDiagram-v2
    [*] --> validating_input
    validating_input --> persisting_draft
    persisting_draft --> provisioning_containers
    provisioning_containers --> probing_connection
    probing_connection --> selecting_account
    selecting_account --> installing_risk_defaults
    installing_risk_defaults --> ready
    provisioning_containers --> rollback: failed
    probing_connection --> rollback: failed
    selecting_account --> awaiting_account_selection: multiple accounts
    rollback --> error
```

顺序：

1. schema、Catalog、profile ID 和 credential 校验；
2. 事务写 profile、secret envelope、unverified account、operation 和 outbox；
3. 生成 desired container rows；
4. Watchdog reconcile；
5. Broker Runner 只读连接探测；
6. 验证/选择实际账户；
7. Risk Service 写入该 account ID 的默认或用户提交设置；
8. Profile 进入 ready；
9. 用户之后显式 activate，创建本身不切换账户。

失败时停止新容器并恢复到 draft/error；不自动把失败 Profile 设为 active。

### 10.2 Update Saga

先计算 impact：

- metadata/risk-only：数据库事务 + cache reload；
- inactive Profile connection：reconcile + validate，失败恢复旧 revision/container spec；
- active Profile connection：先获取全局 gate，再做 Orders/positions/strategies preflight，reconcile、restart Broker Runner、verify；
- 任何活动 Profile 更新失败，回滚旧 config、secret version 和 container spec；
- 回滚也失败时保持 gate，进入 `failed_manual_intervention`。

### 10.3 Activate

复用现有 Phase 5 状态机，但 target 从静态 Registry ID 改为数据库 Profile ID。新增检查：

- Profile revision 在操作期间未变化；
- Profile ready 且账户 verified；
- dependency containers healthy 且 observed spec hash 等于 desired；
- risk settings 存在且已加载；
-账户权益快照新鲜；
- target 与 current 都通过挂单、持仓和策略检查。

## 11. 容器生命周期设计

### 11.1 总原则

- 固定的 Broker Runner service 继续由 Compose 管理；
- Profile 所需的依赖容器由 Watchdog 动态管理；
- 并非每个 Profile 都必须有 sidecar；
- IBKR Profile 需要独立 IB Gateway；
- Alpaca/CCXT 等纯远程 API Profile 通常不需要额外容器；
- “创建新 Profile”不等于允许用户提供任意容器配置。

### 11.2 IB 多账户容器

每个 IB Profile：

- 独立容器名：`ati-broker-<profile-short-id>-ib-gateway`；
- 独立 settings volume；
- 独立 credential secret mount；
- 独立 Docker network alias；
- 容器内部均可使用 4004，不发布到宿主机；
- Broker Runner 使用该 Profile 的 network alias 连接；
- client ID 由配置明确指定并校验冲突；
- labels 至少包含 profile UUID、profile ID、adapter type、template version 和 managed-by；
- 两个 IB Gateway 可以同时运行，但只有活动 Profile 的 Runner 允许下单；目标验证连接必须是只读探测。

### 11.3 Secret 注入

Adapter 配置不再写入 `.env`。容器 secret 推荐流程：

1. Broker Runner/credential service 解密短期 credential；
2. Watchdog 在受控 tmpfs 或 Docker secret mount 中生成一次性 secret file；
3. 容器 wrapper 通过 `*_FILE` 读取；
4. Docker container spec 只包含 secret path，不包含明文；
5. reconcile 完成后清理宿主临时材料；
6. 禁止把 secret 写入 labels、health message、command line 或 operation payload。

如果上游 IB Gateway image 不支持 file secret，开发前必须先验证并提供审核后的 wrapper image。不得退回把 credential 写回 Public `.env`。

### 11.4 Reconcile API

Main API 只把 `profile_id + desired_revision` 交给 Watchdog。Watchdog从 Broker Runner 的内部、签名接口获取已渲染且 secret-free 的模板，并通过单独 secret channel 取得短期 secret material。

Watchdog只接受 Catalog 已知的 template ID，不接受任意 Docker 参数。

Reconcile 保证幂等：

- desired hash 等于 observed hash且 healthy：no-op；
- image/template/config 改变：创建 replacement，健康后切换，再删除旧容器；
- credential 改变：强制重建，即使非 secret spec hash 未改变；
- desired stopped：停止但保留可恢复资源；
- desired absent：删除容器和 Profile 专属 runtime volume，长期账户/权益数据不删除。

## 12. 账户绑定与每日资金记录

### 12.1 账户绑定

Profile 创建时生成一条 unverified `broker_accounts` 记录。首次成功 probe：

- Broker 返回单一账户：验证可选账户条件后自动绑定；
- 返回多个账户：进入 selection_required，前端要求选择；
- 配置指定账户但实际不匹配：进入 mismatch，禁止 ready；
- 以后每次连接验证账户 HMAC，出现变化立即 degraded 并阻断开仓。

所有账户、持仓和成交事件携带：

```text
profile_id
adapter_type
broker_account_id
broker_account_masked
observed_at
source_revision
```

### 12.2 每日权益算法

以账户配置 timezone 和 trading day boundary 确定交易日，而不是假定 UTC 自然日。

每日聚合：

- 第一条有效快照建立 opening equity；
- peak/low 只做单向 max/min 更新；
- latest equity 接受比当前更新的 source revision；
- net equity change = latest - opening；
- 若 Broker 可提供 Daily PnL，单独保存；
- 若可识别入金、出金和费用，保存 external cash flow；
- risk-adjusted PnL = net equity change - external cash flow；
- 服务重启后从数据库恢复，不因 Broker Daily PnL 为正而移动 opening baseline；
- 跨日时先封存旧日、计算连续亏损日，再创建新日；
- 重复和乱序快照必须幂等。

Daily Max Loss 的指标来源要写入 runtime diagnostics：

1. 优先使用可靠的 Broker session PnL；
2. 若不可用，使用 risk-adjusted equity change；
3. 若 cash flow 不可识别，使用 raw equity change并标记 `metric_quality=degraded`；
4. 账户快照超时或金额币种未知时，禁止开仓并允许 reduce-only。

### 12.3 风控执行键

SQL 是设置和每日历史的权威源，Redis 是执行缓存：

```text
risk:account:{broker_account_uuid}:settings:{revision}
risk:account:{broker_account_uuid}:runtime
risk:account:{broker_account_uuid}:halt
risk:profile:{profile_id}:account_id
```

Orders gate 的解析顺序：

```text
active profile_id
  -> verified broker_account_id
  -> risk settings revision + runtime halt
  -> allow/block
```

映射缺失、账户不一致、缓存 revision 落后或数据过期时 fail closed。close/reduce-only 请求继续允许。

## 13. 前端页面设计

### 13.1 页面位置

新增主程序页面：

```text
Settings / Broker Accounts
route: /settings/broker-accounts
```

账户风控从当前 Configuration modal 和独立 Global Risk modal 中移除，统一进入此页面。顶部 Broker selector 保留用于快速切换，不承担 CRUD。

### 13.2 列表页

列表字段：

- Display name；
- Adapter Type；
- Profile ID；
- Environment；
- Account masked ID；
- Active/Enabled；
- Configuration status；
- Container/runtime health；
- Risk status；
- Latest equity timestamp；
- 操作：查看、编辑、验证、切换、停用、删除。

同类型实例必须显示为两行，不能按 Adapter Type 合并。

### 13.3 创建向导

步骤：

1. 选择已安装 Adapter Type；
2. 设置不可变 Profile ID、显示名称和环境；
3. 按 Catalog schema 填连接配置与 credential；
4. 配置账户风控；
5. 显示影响摘要：将创建哪些容器、网络和 volume；
6. 提交后显示 provisioning operation；
7. 若发现多个账户，进入账户选择步骤；
8. ready 后提示用户可单独执行“切换为活动账户”。

### 13.4 详情/编辑页

建议四个 Tab：

1. Overview：身份、账户、活动状态、健康、最近验证；
2. Connection：非 secret 配置、secret configured 状态和替换操作；
3. Account Risk：全部账户级规则、当前 halt、每日权益历史；
4. Runtime & Audit：容器、spec revision、operation、diagnostics、审计。

风险区展示：

- 日内权益最大回撤；
- 单笔最大亏损；
- 当日最大亏损；
- 连续亏损交易；
- 连续亏损日；
- halt 时长；
- 周末强制平仓；
- 最近 30/90 天 opening/closing/net change/PnL；
- 当前指标来源与数据新鲜度。

### 13.5 UX 与安全要求

- secret 字段只显示“已配置/未配置”；
- 保存时明确区分 keep、replace、clear；
- active Profile 的连接更新必须显示会进入交易 gate；
- 删除按钮必须展示 blocker，不提供 force delete；
- operation 通过 WebSocket 更新，不依赖快速轮询；
- revision conflict 提示用户刷新，不自动覆盖；
- Profile error 必须显示 secret-free diagnostic code；
- 页面不可接受 image、entrypoint、Docker command、volume 或 host path。

## 14. Public 安装脚本修改

### 14.1 新安装顺序

当前“一次写完 `.env` 后启动全部服务”的流程改为：

1. 收集基础设施配置：Redis、MariaDB、管理员、镜像版本和网络；
2. 交互收集一个或多个 Broker Profile 候选；
3. 只把基础设施配置写入候选 `.env`；
4. 启动 Redis、MariaDB 和必要 bootstrap service；
5. 执行数据库 migrations 与 Catalog seed；
6. 通过 stdin 调用一次性 `broker-profile-bootstrap` CLI；
7. CLI 在数据库事务中加密并写入 Profile、账户和风险设置；
8. 启动 Watchdog，reconcile Profile 依赖容器；
9. 启动完整应用；
10. 验证 Profile list、容器健康、默认/活动选择和前端页面；
11. 失败则停止本次新建容器并回滚数据库 bootstrap transaction/operation。

### 14.2 交互示例

```text
Configure broker accounts:

  1) Add IBKR Paper account
  2) Add Alpaca Paper account
  3) Add OKX Demo account
  4) Continue

Adapter type: IBKR Paper
Profile ID [ibkr_paper_1]: ibkr_paper_main
Display name [IBKR Paper 1]: IB 主账户
IBKR username: ********
IBKR password: ********
Create another IBKR Paper account? [y/N]: y

Profile ID [ibkr_paper_2]: ibkr_paper_secondary
Display name [IBKR Paper 2]: IB 次账户
IBKR username: ********
IBKR password: ********

Choose initial profile:
  1) Sim
  2) IB 主账户 (ibkr_paper_main)
  3) IB 次账户 (ibkr_paper_secondary)
```

### 14.3 非交互输入

替换 `--enabled-adapters` 和单套 credential 参数，新增：

```text
--broker-profiles-file PATH
--initial-profile PROFILE_ID
```

Profile 文件权限必须是 0400/0600、普通文件、非 symlink。格式使用版本化 JSON：

```json
{
  "schemaVersion": "broker-profile-bootstrap.v1",
  "profiles": [
    {
      "profileId": "ibkr_paper_main",
      "adapterType": "ibkr_paper",
      "displayName": "IB 主账户",
      "environment": "PAPER",
      "config": { "clientId": 40 },
      "secrets": { "username": "...", "password": "..." },
      "risk": { "maxIntradayDrawdownRatio": 0.05 }
    },
    {
      "profileId": "ibkr_paper_secondary",
      "adapterType": "ibkr_paper",
      "displayName": "IB 次账户",
      "environment": "PAPER",
      "config": { "clientId": 41 },
      "secrets": { "username": "...", "password": "..." },
      "risk": { "maxIntradayDrawdownRatio": 0.04 }
    }
  ]
}
```

文件内容通过 stdin 传入 bootstrap 容器，不能作为命令行参数或写入日志。安装成功后脚本不复制该文件，用户自行保管或删除源文件。

### 14.4 `.env` 保留与移除

允许保留的只是基础设施/服务启动配置：

- `MARIADB_URL`；
- `REDIS_URL`；
- image tag、network、ports；
- feature gates；
- Broker config KEK 的 secret file path；
- service-to-service endpoint/token；
- plugin artifact path（如果仍是部署层能力）。

迁移后从 `.env` 和 `middle/.env` 移除：

- `BROKER_RUNNER_ENABLED_ADAPTERS`；
- `BROKER_RUNNER_DEFAULT_ADAPTER_ID`；
- `BROKER_RUNNER_IB_*` 账户连接配置；
- `BROKER_RUNNER_ALPACA_*` 账户配置与 credential；
- `BROKER_RUNNER_CCXT_CRYPTO_*` 账户配置与 credential；
- `TWS_USERID/TWS_PASSWORD/VNC_SERVER_PASSWORD` 等 Profile credential；
- 其他属于具体 Adapter Profile 的值。

`BROKER_RUNNER_PROFILE_REGISTRY_ENABLED` 最终可以删除或固定为数据库模式。兼容期用显式 `BROKER_PROFILE_SOURCE=database|legacy_env`，不能在数据库异常时自动 fallback。

### 14.5 加密根密钥

Adapter credential 不在 `.env`，但数据库 ciphertext 需要本机 KEK。建议：

- 安装生成 `data/secrets/broker-config-kek-v1`；
- 权限 0400，属主为运行服务用户；
- 通过 Docker secret/read-only mount 暴露；
- `.env` 最多保存不敏感的 secret path 或 Docker secret name；
- 支持 key version 和在线轮换；
- 丢失 KEK 时 credential 不可恢复，只能用户重新录入；
- KEK 不进入镜像、数据库、日志、备份示例或 Git。

## 15. 旧安装迁移

### 15.1 一次性 Legacy Import

升级安装时：

1. 检测 migration marker；
2. 读取旧 `.env` 和 `middle/.env`；
3. 将每个旧类型映射为同名 legacy Profile：`sim`、`ibkr_paper`、`alpaca_paper`、`ccxt_crypto`；
4. 写入加密数据库配置；
5. 为每个 Profile 创建 unverified account；
6. 将 Redis active selection 映射到同名 Profile；
7. reconcile 必要容器并验证；
8. 只有数据库读取、容器和 Profile 验证全部成功后才删除旧 Adapter env keys；
9. 写入不可重复的 migration marker 和 secret-free audit；
10. 导入失败保持 legacy 模式，不产生半迁移运行状态。

Migration 必须幂等。同一 Profile 已存在时比较 fingerprint；相同则 no-op，不同则停止并要求人工选择，不能静默覆盖页面中更新过的配置。

### 15.2 风控迁移

现有 Adapter 维度设置：

```text
risk:account:settings:{legacy_adapter_id}
```

在该 Profile 首次绑定账户后迁移到 `broker_account_risk_settings`：

- Profile 只有一个 verified account 才能自动迁移；
- 已有 SQL 设置时不覆盖；
- 记录 source、timestamp 和旧 key；
- 成功后旧 Redis key保留只读一个版本窗口，再删除；
- 当前交易日的 Redis equity ledger 可导入当天聚合；
- 无历史数据时不伪造历史日记录。

### 15.3 历史订单兼容

- legacy Profile 继续使用原 ID，因此历史 `adapter_id` 无需更新；
- 新建第二个同类型账户必须使用新的 Profile ID；
- Orders 查询和连续亏损统计按 Profile ID 或 broker_account_id 过滤；
- 禁止按 Adapter Type 合并两个账户的 PnL 或 loss streak。

## 16. 并发、幂等、权限与审计

### 16.1 并发控制

- Profile row revision 做 optimistic locking；
- 每个 Profile 一个 mutation lock；
- active Profile connection mutation 与 adapter switch 共用全局交易 gate；
- create 使用 Idempotency-Key；
- container reconcile 用 desired revision/spec hash 幂等；
- account equity upsert 使用 source revision/observed time 防乱序；
- migration 使用数据库 advisory/migration lock。

### 16.2 权限

建议权限：

- viewer：查看 masked Profile、风险和权益；
- trader：执行安全切换；
- admin：创建、更新、停用和删除 Profile；
- secret_manager：替换/清除 credential，可由 admin 兼任但需再次确认。

本地单管理员安装也应保留后端授权检查，不能只靠前端隐藏按钮。

### 16.3 审计事件

至少包括：

```text
broker.profile.created
broker.profile.updated
broker.profile.disabled
broker.profile.deleted
broker.profile.validation.started/completed/failed
broker.profile.container.reconciled/failed
broker.profile.account.selected/mismatch
broker.profile.secret.replaced/cleared
broker.account.risk.updated
broker.adapter.switch.*
```

审计包含 actor、profile ID、adapter type、revision、字段名、operation/correlation ID；不包含 secret value、账户全号或 secret fingerprint。

## 17. 预计代码修改范围

### 17.1 `algo-trader`

新增建议：

```text
src/broker_runner/catalog.py
src/broker_runner/profile_repository.py
src/broker_runner/profile_service.py
src/broker_runner/credential_store.py
src/broker_runner/container_specs.py
src/broker_runner/migrations/*.sql
src/server/broker_profile_management.py
src/server/routes/broker_profiles.py
src/risk_service/account_risk_repository.py
src/risk_service/account_equity_repository.py
tools/bootstrap_broker_profiles.py
```

重点修改：

```text
src/broker_runner/profile_models.py
src/broker_runner/profile_registry.py
src/broker_runner/profile_settings.py
src/broker_runner/settings.py
src/broker_runner/application.py
src/server/routes/broker_runtime.py
src/server/broker_switch.py
src/account/service.py
src/orders/service.py
src/risk_service/global_state.py
src/risk_service/routes/global_settings.py
tools/service_watchdog.py
docker/docker-compose*.yml
config/broker_runner_service.env.example
```

Migration 文件最终位置应服从项目统一数据库 migration owner。不能由 Broker Runner、Risk 和 Main API 各自竞争创建同一组表。

### 17.2 `algo-trader/frontend`

新增建议：

```text
src/pages/BrokerAccountsPage.tsx
src/components/brokerAccounts/*
src/services/brokerProfilesApi.ts
src/store/slices/brokerProfilesSlice.ts
src/store/thunks/brokerProfiles.ts
```

重点修改：

```text
src/router/*
src/components/layout/BrokerAdapterSelector.tsx
src/components/modals/ConfigurationModal.tsx
src/components/modals/GlobalRiskSettingsModal.tsx
src/services/brokerRuntimeApi.ts
src/services/riskApi.ts
```

### 17.3 `algo-trader-ib` / `public`

```text
setup_and_run.sh
scripts/installer_lib.sh
docker-compose.yml
middle/docker-compose.yml
.env.example
config/*
installer tests and deployment runbook
```

静态 `middle/docker-compose.yml` 中的单一 `ib-gateway` service 最终由动态 Catalog template 取代。

## 18. 实施阶段与门禁

### Phase A：身份合同与数据库基础

- 确认 Profile ID/Adapter Type/Account ID 合同；
- 增加表、repository、credential encryption；
- Catalog schema；
- 只读迁移检测和 shadow import 测试；
- 不开启 UI 写入，不创建真实容器。

门禁：schema、加密、备份恢复和 legacy identity 测试通过。

### Phase B：Broker Runner 数据库 Registry

- 数据库读取 Profile；
- identity wrapper；
- 内部 CRUD/validate；
- shadow mode 比较 env Registry 和 DB Registry；
- feature flag 默认 legacy。

门禁：同类型两个 fake/Sim Profile 可以独立加载和验证，所有下游身份正确。

### Phase C：动态容器 Reconciler

- Watchdog allowlisted template API；
- IB 多 Gateway 容器；
- secret file injection；
- create/update/delete rollback；
- inactive Profile 验证。

门禁：两个 fake IB Gateway 容器可独立创建、更新和清理，不能越权创建任意容器。

### Phase D：账户与风控绑定

- broker_accounts；
- account discovery/selection；
- SQL risk settings；
- daily equity ledger；
- Orders fail-closed gate；
- Redis cache revision。

门禁：两个同类型账户的风险、权益、loss streak 和 halt 完全隔离。

### Phase E：主 API 与前端页面

- 聚合 API；
- Broker Accounts 页面和创建向导；
- 风控合并；
- WebSocket operation；
- Configuration modal 清理。

门禁：浏览器 E2E 覆盖 CRUD、credential keep/replace、多个账户、blocked delete 和 safe switch。

### Phase F：Public Installer 与迁移

- 多 Profile prompt；
- bootstrap CLI；
- env key 移除；
- legacy import；
- Public compose 动态 sidecar 适配；
- 离线/失败回滚演练。

门禁：全新安装、旧 Sim、旧 IB、旧 Alpaca、双 IB、非交互安装全部验收。

### Phase G：切换默认源并清理 Legacy

- 默认 `BROKER_PROFILE_SOURCE=database`；
- 观察一个版本窗口；
- 删除 env runtime fallback；
- 更新部署和灾难恢复文档。

任何阶段都需要单独审核后才能进入下一阶段。方案批准不等同于真实 credential、真实账户、远程 push、镜像发布或生产部署授权。

## 19. 测试与验收矩阵

### 19.1 单元测试

- Profile ID、重复类型和 schema 校验；
- secret keep/replace/clear；
- envelope encryption、AAD mismatch、key rotation；
- Catalog impact calculation；
- repository revision conflict；
- account HMAC match/mismatch；
- daily equity first/peak/low/latest/cross-day/out-of-order；
- risk cache revision 与 fail closed；
- desired container spec deterministic hash；
- legacy env import idempotency。

### 19.2 集成测试

- MariaDB migration、rollback 和并发 migrator；
- 同一 Adapter Type 创建两个 Profile；
- 两套配置不会交叉加载；
- create/update/delete saga failure injection；
- Watchdog 只接受 allowlisted template；
- IB sidecar credential 不出现在 API、log、labels、audit；
- inactive Profile update 不影响 active Profile；
- active update正确 gate/rollback；
- target account mismatch 阻断 ready；
- Risk/Orders 使用 broker_account_id；
- Redis 不可达、MariaDB 不可达和 stale account snapshot fail closed。

### 19.3 前端 E2E

- 列表显示两个 IB Profile；
- 创建向导 schema 和 validation；
- secret 已配置但不可读取；
- replace/keep/clear 请求准确；
- 多账户选择；
- 风控与权益历史位于同一详情页；
- active Profile 编辑风险不触发容器重建；
- active Profile 编辑连接显示 gate；
- active/有持仓/有订单时删除 blocked；
- revision conflict；
- operation WebSocket 恢复；
- 顶部 selector 显示 Profile display name 和账户掩码。

### 19.4 Public 安装验收

至少覆盖：

| 场景 | 预期 |
| --- | --- |
| 全新 Sim | DB 自动 seed Sim，不写 Adapter env |
| 全新单 IB | 一条 Profile、一个账户、一个 Gateway |
| 全新双 IB | 两条同类型 Profile、两个独立 Gateway，可安全切换 |
| IB + Alpaca | IB 有 sidecar，Alpaca 无 sidecar，配置均在 DB |
| 非交互 JSON | 权限校验、stdin bootstrap、日志无 secret |
| 旧 Sim 升级 | 导入同名 legacy Profile，历史 identity 不变 |
| 旧 IB 升级 | credential 加密导入，Gateway 重建成功后移除 env key |
| 导入失败 | 保持 legacy 模式，不出现半配置数据库模式 |
| 容器创建失败 | Profile error，活动 Profile 不变，新增容器回滚 |
| 重跑安装器 | fingerprint 相同 no-op，不重复 Profile/账户 |

### 19.5 安全测试

- 任意 image/command/volume/path 注入被拒绝；
- path traversal 和 profile ID 注入；
- credential 不出现在 Docker inspect 的 labels/command、HTTP response、trace、audit 和 exception；
- service token scope；
- 非管理员 CRUD 拒绝；
- CSRF/认证和 rate limit；
- ciphertext 被复制到另一 Profile 后无法解密；
- KEK 缺失时拒绝加载，不降级明文；
- soft-deleted Profile ID 不可复用。

## 20. 发布、观察与回滚

### 20.1 Feature Flags

建议：

```text
BROKER_PROFILE_SOURCE=legacy_env|database|shadow
BROKER_PROFILE_CRUD_ENABLED=false
BROKER_PROFILE_CONTAINER_RECONCILE_ENABLED=false
BROKER_ACCOUNT_RISK_SQL_ENABLED=false
VITE_BROKER_ACCOUNT_MANAGEMENT_ENABLED=false
```

Public 最终只需要 database 模式；普通开发环境可分阶段启用。

### 20.2 观察指标

- Profile CRUD/validate/reconcile 成功率和延迟；
- profile revision conflict；
- desired/observed container hash drift；
- account identity mismatch；
- account snapshot age；
- risk settings/cache revision lag；
- daily equity upsert failure/out-of-order count；
- switch rollback/manual intervention；
- secret decrypt failure和 KEK version；
- legacy fallback 使用次数，目标最终为零。

### 20.3 回滚

代码回滚不等于数据库删除：

- migration 只做向前兼容 additive change；
- 回滚版本可切回显式 legacy_env，但只在旧 env 尚未清理的迁移窗口使用；
- Public 清理旧 env 后，不允许因 DB 故障自动使用过期 env；
- Profile container reconcile 可以恢复 previous desired revision；
- active update失败沿用现有 switch rollback；
- SQL risk 设置保留，Redis cache 可重建；
- 不回滚/删除历史 account equity；
- credential schema 不兼容时停止加载并要求升级或重新录入，不导出明文。

## 21. 完成标准

只有同时满足以下条件，才算需求完成：

1. 页面可为同一种 Adapter Type 创建至少两个独立 Profile；
2. 两个 IB Profile 具有不同 Profile ID、账户绑定、配置、Gateway 容器和风险状态；
3. 顶部 selector 可以区分并安全切换这两个 Profile；
4. Profile CRUD、验证、容器 reconcile 和审计完整；
5. 活动 Profile 的危险更新复用 gate/preflight/rollback；
6. Public 安装不再把任何 Profile 配置或 broker credential 保存到 `.env`；
7. 新安装和旧安装迁移均可重复、失败可恢复；
8. 账户风险设置与 Profile 下的账户记录绑定并在同一页面维护；
9. 每个账户具有独立每日权益聚合和风险执行状态；
10. Orders 在账户绑定、风险状态或快照不可用时 fail closed；
11. 删除 Profile 不删除历史交易、账户权益和审计；
12. secret 不出现在 API、日志、审计、Docker labels/command 或 Git；
13. 所有单元、集成、E2E、安装和安全测试矩阵通过；
14. 部署、迁移、回滚和 KEK 恢复文档完成；
15. 人工完成双 IB 隔离环境验收后，才能考虑真实账户验证。

## 22. 需要人工审核确认的设计决策

以下结论需要在开发前逐条确认：

1. 第一阶段仍维持单活动交易 Profile，不做多账户并发交易；
2. `profile_id` 是下游 `adapter_id`，`adapter_type` 单独表达插件类型；
3. 每个 Profile 只绑定一个被选中的 Broker Account；
4. 同一登录下使用第二个账户时也创建第二个 Profile；
5. UI 只能实例化 Catalog 中已安装的类型，不能安装任意插件/镜像；
6. 固定 Broker Runner + 动态依赖 sidecar，而不是每个 Profile 一个完整 Runner；
7. 每个 IB Profile 对应独立 IB Gateway 容器与 volume；
8. Watchdog 继续作为唯一 Docker 权限边界；
9. Adapter credential 使用数据库 envelope encryption，本机 KEK 使用只读 secret file；
10. 浏览器永远不能读取已保存 credential；
11. active Profile 连接更新必须 gate、preflight 和 rollback；
12. 删除采用 soft delete且禁止 Profile ID 复用；
13. SQL 保存风险设置和每日历史，Redis 只做执行缓存；
14. risk 主键使用 `broker_account_id`，不再使用 Adapter Type；
15. 账户数据过期、绑定缺失或风险不可用时禁止开仓、允许 reduce-only；
16. Public installer 使用 stdin bootstrap 写 DB，不把 Profile 配置写 `.env`；
17. 旧 env 只做一次性显式迁移，数据库故障时不自动 fallback；
18. 非交互安装使用权限受控的版本化 Profile JSON 文件；
19. 旧订单 Adapter ID 不重写，legacy Profile 保留原 ID；
20. 按 Phase A-G 分阶段开发和审核，方案批准不自动授权发布或真实账户操作。

在以上 20 项得到明确审核结论前，状态保持 `AWAITING_HUMAN_APPROVAL`。
