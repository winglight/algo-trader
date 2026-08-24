# ProjectX / Topstep read-only 配置与连续运行验收手册

> 状态：可执行配置手册
> 最近核对：2026-07-22
> 适用模式：`projectx_topstep` + `read_only`
> 安全边界：本手册不启用 `provider_api`，不提交、修改、撤销或平仓任何真实 provider 订单
> 文档验证：配置/parser、registry、read-only adapter 与 soak 定向测试 `56 passed`；环境变量、endpoint、脚本权限与 gitignore 已静态核对

## 1. 最终目标

完成本手册后，系统应处于以下状态：

- Broker Runner 使用内建 profile `projectx_topstep`；
- execution mode 为 `read_only`；
- REST 只读取一个明确的 TopstepX / ProjectX 账户；
- SignalR user hub 只接收该账户的账户、订单、持仓和成交事件；
- SignalR market hub 只订阅严格解析出的 active MNQ；
- 所有本地 place/cancel/modify/close mutation 返回 `read_only_mode`；
- 连续多个真实交易日生成脱敏 soak evidence；
- 人工执行一次 Broker Runner 重启后，工具证明新进程重新完成 REST reconciliation；
- TopstepX UI / 导出记录与本地只读报告没有未解释差异。

read-only 不是本地模拟：它会登录 ProjectX 并读取真实 provider 状态，但不会产生本地模拟成交，也不会调用 provider mutation endpoint。

## 2. Topstep / ProjectX 侧准备

### 2.1 开通 API Access 并生成 API key

按 Topstep 当前官方流程操作：

1. 登录 TopstepX；
2. 打开 **Settings → API**；
3. 在 ProjectX Linking 下点击 **Link**；
4. 完成 ProjectX Dashboard 账户注册与邮箱验证；
5. 在 ProjectX Dashboard 的 **Subscriptions** 中开通 ProjectX API Access；
6. 回到 TopstepX 的 **Settings → API**，使用 **Add API Key** 生成 key；
7. 记录 TopstepX username 和新生成的 API key。

官方说明：[TopstepX API Access](https://help.topstep.com/en/articles/11187768-topstepx-api-access)。官方当前明确说明没有 API sandbox，并要求交易活动来自个人设备，禁止 VPS、VPN 和远程服务器。因此本验收必须在本地个人设备完成。

### 2.2 确认目标账户

在 TopstepX 左上角确认要读取的唯一账户。配置项 `BROKER_RUNNER_PROJECTX_ACCOUNT` 接受以下二选一：

- ProjectX Account API 返回的数值 `id`，转成字符串填写；或
- Account API 返回的精确 `name`。

系统使用“ID 完全相等或 name 完全相等”匹配，并要求恰好一条结果。模糊名称、昵称片段或匹配多条都会失败。ProjectX Account API 的官方响应字段见 [Search for Account](https://gateway.docs.projectx.com/docs/api-reference/account/search-accounts/)。

首次配置优先使用 TopstepX 中可明确辨认的精确账户名。若存在同名或无法确认，先通过 ProjectX 官方 Account API 确认数值 ID，再使用 ID。不要把账户 ID、API key 或完整账户响应粘贴到 issue、聊天或公开日志。

### 2.3 确认账户为空仓、无挂单

切换到 `projectx_topstep` 前，目标 ProjectX 账户必须：

- position 为 0；
- 无 open order；
- 无 partial fill 后仍 working 的订单。

read-only 模式不会替你撤单或平仓。若目标账户不为空，必须先在 TopstepX UI 人工处理并复核；控制面会阻止带持仓或挂单的目标 adapter 激活。

## 3. 官方连接地址与本系统字段

ProjectX 当前官方连接地址为：

- REST API：`https://api.topstepx.com`
- User Hub：`https://rtc.topstepx.com/hubs/user`
- Market Hub：`https://rtc.topstepx.com/hubs/market`

本系统的 `BROKER_RUNNER_PROJECTX_RTC_BASE_URL` 只填写 hub 根地址 `https://rtc.topstepx.com`，adapter 会自行追加 `/hubs/user` 与 `/hubs/market`。官方来源：[ProjectX Connection URLs](https://gateway.docs.projectx.com/docs/getting-started/connection-urls/)、[Real Time Data Overview](https://gateway.docs.projectx.com/docs/realtime/)。

认证使用 TopstepX username + TopstepX Settings/API 中生成的 API key；不是普通密码，也不是 authorized-application 的 `loginApp` 凭据。代码调用 `POST /api/Auth/loginKey` 并在内存中保存 JWT，JWT 不写入配置、manifest、report 或 evidence。官方认证说明：[Authenticate with API key](https://gateway.docs.projectx.com/docs/getting-started/authenticate/authenticate-api-key/)。

ProjectX API key/JWT 本身具有 provider API 权限，并不是 provider 签发的“只读 key”。`read_only` 是本地 adapter 强制的执行边界，因此 key 泄露仍应按可交易凭据泄露处理：立即在 TopstepX 撤销/轮换，并停止相关进程。

## 4. 安全保存本地配置

### 4.1 生成 service env

在仓库根目录执行：

```bash
conda run -n py311 python scripts/env/generate_broker_runner_env.py
chmod 600 config/broker_runner_service.env
```

生成器在文件已经存在时会拒绝覆盖。若文件已存在，直接编辑现有文件，不要使用 `--overwrite`，以免覆盖当前运行配置。`config/broker_runner_service.env` 已由 `*.env` gitignore 规则排除，但仍应保持权限 `0600`，不得提交到 Git、复制进文档或放入截图。

服务启动时先读取根目录 `.env`，再读取 `config/broker_runner_service.env`；同名 service 配置以后者为准。API key 只应写在这个本地 service env 中，不能写入：

- `.env.example` 或 `config/broker_runner_service.env.example`；
- shell 命令参数、shell history；
- frontend/Vite 环境变量；
- Cloud/VPS secret；
- strategy、Risk/EE 或 task template；
- 日志、issue、聊天或验收截图。

### 4.2 保留现有 adapter，再追加 ProjectX

不要为了启用 ProjectX 删除现有 adapter，也不要直接修改 Redis active-adapter key。先读取当前运行投影：

```bash
curl -fsS http://127.0.0.1:8115/broker/profiles | jq '{registry_mode, active_profile_id, profiles: [.profiles[] | {profile_id, active, configured, execution_mode, diagnostic_codes}]}'
```

如果 registry 尚未启用，设置：

```dotenv
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
```

`BROKER_RUNNER_ENABLED_ADAPTERS` 必须在现有 allowlist 基础上追加 `projectx_topstep`。例如当前只有 Sim：

```dotenv
BROKER_RUNNER_ENABLED_ADAPTERS="sim,projectx_topstep"
BROKER_RUNNER_DEFAULT_ADAPTER_ID="sim"
```

若当前使用 `ibkr_paper` 或 `alpaca_paper`，必须保留该 profile，并保留当前安全 default/Redis selection。不要机械照抄 Sim 示例覆盖现状。

### 4.3 read-only 完整配置

将以下配置写入 `config/broker_runner_service.env`。示例假设当前只有 Sim；前三个 registry 字段必须按第 4.2 节保留你的现有 adapter/default，ProjectX 字段再替换尖括号内容：

```dotenv
# Profile registry：保留当前 adapter，并追加 projectx_topstep
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
BROKER_RUNNER_ENABLED_ADAPTERS="sim,projectx_topstep"
BROKER_RUNNER_DEFAULT_ADAPTER_ID="sim"
BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY="broker_runner:active_adapter_id"

# ProjectX read-only
BROKER_RUNNER_PROJECTX_EXECUTION_MODE=read_only
BROKER_RUNNER_PROJECTX_MARKET_DATA_MODE=provider_read_only
BROKER_RUNNER_PROJECTX_ACCOUNT="<exact-account-id-or-name>"
BROKER_RUNNER_PROJECTX_ALLOWED_ROOTS="MNQ"
BROKER_RUNNER_PROJECTX_API_BASE_URL="https://api.topstepx.com"
BROKER_RUNNER_PROJECTX_RTC_BASE_URL="https://rtc.topstepx.com"
BROKER_RUNNER_PROJECTX_USERNAME="<topstepx-username>"
BROKER_RUNNER_PROJECTX_API_KEY="<topstepx-api-key>"
BROKER_RUNNER_PROJECTX_ACTIVE_CONTRACT_ID=""
BROKER_RUNNER_PROJECTX_LIVE=false
BROKER_RUNNER_PROJECTX_REQUEST_TIMEOUT_SECONDS=15.0
BROKER_RUNNER_PROJECTX_RECONCILE_INTERVAL_SECONDS=60
BROKER_RUNNER_PROJECTX_FULL_RECONCILE_INTERVAL_SECONDS=900

# read-only 下必须保持 provider mutation activation 关闭
BROKER_RUNNER_PROJECTX_PROVIDER_API_ACTIVATION_ENABLED=false
BROKER_RUNNER_PROJECTX_LOCAL_PERSONAL_DEVICE_ATTESTED=false
BROKER_RUNNER_PROJECTX_REMOTE_EXECUTION=false
BROKER_RUNNER_PROJECTX_LOCAL_DEVICE_ID=""
BROKER_RUNNER_PROJECTX_TEMPLATE_HASH=""
BROKER_RUNNER_PROJECTX_PROVIDER_EQUITY_FLOOR=0
BROKER_RUNNER_PROJECTX_PROVIDER_RISK_STATE_PATH="logs/projectx_topstep/provider_risk_state.json"
BROKER_RUNNER_PROJECTX_PROVIDER_PENDING_STATE_PATH="logs/projectx_topstep/provider_pending_intents.json"
```

字段说明：

| 字段 | read-only 要求 | 说明 |
|---|---:|---|
| `EXECUTION_MODE` | `read_only` | 不允许写成 `provider_api` |
| `MARKET_DATA_MODE` | `provider_read_only` | 使用 ProjectX market hub；read-only 下不能为 `local` |
| `ACCOUNT` | 必填 | 精确 Account ID 或精确 name；必须唯一匹配 |
| `API_BASE_URL` | 必填 | 当前 TopstepX REST 根地址，不带 `/api` 后缀 |
| `RTC_BASE_URL` | 必填 | hub 根地址，不带 `/hubs/user` 后缀 |
| `USERNAME` | 必填 | 与 API key 配套的 TopstepX username |
| `API_KEY` | 必填、敏感 | TopstepX Settings/API 生成的 key，不是密码 |
| `ACTIVE_CONTRACT_ID` | 可先留空 | 系统严格选择唯一 `symbolId=F.US.MNQ`、`activeContract=true`、name 以 MNQ 开头、tick `0.25/$0.50` 的合约 |
| `LIVE` | 明确布尔值 | Trading Combine/XFA 等模拟 provider 数据通常使用 `false`；只有 ProjectX 明确为该账户提供 live contract/data entitlement 时才使用 `true` |
| `ALLOWED_ROOTS` | 只能为 `MNQ` | 当前版本拒绝其他品种或多个 root |
| `REQUEST_TIMEOUT_SECONDS` | `1–60` | 建议从 `15.0` 开始 |
| `RECONCILE_INTERVAL_SECONDS` | `5–3600` | 增量 REST 对账周期，默认 60 秒；对账比较完整 account/position/order/trade 内容，而不只比较 ID |
| `FULL_RECONCILE_INTERVAL_SECONDS` | `60–86400` | 重新选择 account 与解析 active MNQ contract 的完整对账周期，默认 900 秒 |

`PROVIDER_RISK_STATE_PATH` 与 `PROVIDER_PENDING_STATE_PATH` 在 read-only 中不会产生 provider mutation；提前配置它们是为了将来受控进入 `provider_api` 时保持重启安全。两者必须位于本机持久卷，不得放在 `/tmp`、容器临时层或多人共享目录。risk state 保存单调不下降的 Topstep MLL/EOD floor；pending state 保存网络中断时结果未知的下单意图。任一文件损坏或 account/contract/template identity 不匹配时，provider 模式失败关闭。

### 4.3.1 使用真实 ProjectX 行情的本地 dry-run

若目标是测试策略真实行情效果、但绝不读取 provider account 或调用订单 API，使用以下组合：

```dotenv
BROKER_RUNNER_PROJECTX_EXECUTION_MODE=dry_run
BROKER_RUNNER_PROJECTX_MARKET_DATA_MODE=provider_read_only
BROKER_RUNNER_PROJECTX_ACCOUNT="TOPSTEP-DRYRUN-50K"
BROKER_RUNNER_PROJECTX_ALLOWED_ROOTS="MNQ"
BROKER_RUNNER_PROJECTX_API_BASE_URL="https://api.topstepx.com"
BROKER_RUNNER_PROJECTX_RTC_BASE_URL="https://rtc.topstepx.com"
BROKER_RUNNER_PROJECTX_USERNAME="<topstepx-username>"
BROKER_RUNNER_PROJECTX_API_KEY="<topstepx-api-key>"
BROKER_RUNNER_PROJECTX_ACTIVE_CONTRACT_ID=""
BROKER_RUNNER_PROJECTX_PROVIDER_API_ACTIVATION_ENABLED=false
```

这个组合只允许 Auth、Contract、History 与 market hub。订单、成交、持仓、账户余额、Topstep 手续费和 risk state 全部在本地模拟；不会调用 Account、Order、Position 或 Trade provider API。provider quote 缺失时下单失败关闭，买入按 ask、卖出按 bid，再叠加显式配置的 slippage。

`ACTIVE_CONTRACT_ID` 留空时，解析结果必须恰好一条。若换月期间返回 0 条或多条，系统会失败关闭，不会猜测主力合约。此时从 ProjectX `Contract/available` 响应中找到满足上述 MNQ 条件的精确 `id`，填入 `ACTIVE_CONTRACT_ID` 后重新验证。官方接口说明：[List Available Contracts](https://gateway.docs.projectx.com/docs/api-reference/market-data/available-contracts/)。

### 4.4 Redis 中已持久化 execution mode 的情况

`BROKER_RUNNER_PROJECTX_EXECUTION_MODE` 是没有持久化模式时的 bootstrap 默认值。Broker Runner 启动时会先读取 Redis：

```text
broker_runner:execution_mode:projectx_topstep
```

若该 key 已存在，Redis 值优先于 service env。常见场景是以前通过 UI 在 `dry_run/read_only` 之间切换过。此时：

- 不得直接删除或改写 Redis key；
- 不得因为 env 写了 `read_only` 就假定运行时已经是 read-only；
- `/broker/profiles` 对 inactive profile 的 `execution_mode=null` 是安全投影的正常结果，不能据此判断实际候选模式；
- 必须以 candidate manifest environment、激活后的 active manifest，以及控制面的 mode-change 结果为准。

若第 5.3 节 inactive validation 返回 `manifest.environment=SIMULATED`，说明候选仍是 persisted `dry_run`。正确迁移路径是：

1. 通过 Broker Adapter Selector 受控激活 `projectx_topstep` dry-run；
2. 确认 active manifest 为 `projectx_topstep/dry_run` 且本地状态为空仓无挂单；
3. 使用顶部栏 ProjectX **Dry-run** 开关，将其关闭并确认切换到 `read_only`；
4. 主 API 会执行目标 read-only probe、Redis CAS、watchdog restart、manifest verification 和失败回滚；
5. 从第 6 节切换后检查继续验收。

若 persisted mode 为 `provider_api`，普通 UI 不允许进入或退出。必须停止本手册，先按 provider 专用流程 disarm、engage kill switch 并受控退出；不得用删除 Redis key 的方式降级。

## 5. 加载配置但暂不切换交易 adapter

### 5.1 通过 watchdog 重启 Broker Runner

容器重启必须委托 service-watchdog，不能直接执行 `docker restart`：

```bash
curl -fsS -X POST \
  -H 'Content-Type: application/json' \
  -d '{"reason":"load ProjectX read-only configuration","source":"operator:projectx-read-only-runbook"}' \
  http://127.0.0.1:8110/watchdog/actions/services/broker-runner/restart | jq
```

如果本地 watchdog 使用了不同地址，以 `.env` 的 `SERVICE_WATCHDOG_URL` 为准。响应必须为 HTTP 200 且 `succeeded=true`。

此时 active adapter 应仍是原 adapter。若重启后 identity 意外变化，停止验收，不要启动策略；检查 Redis selection、default 和 enabled allowlist。

### 5.2 基础健康检查

```bash
curl -fsS http://127.0.0.1:8115/healthz | jq
curl -fsS http://127.0.0.1:8115/readyz | jq
curl -fsS http://127.0.0.1:8115/broker/manifest | jq '{adapter_id, environment, capabilities: .capabilities.native}'
curl -fsS http://127.0.0.1:8115/broker/profiles | jq '{registry_mode, active_profile_id, profiles: [.profiles[] | {profile_id, active, configured, configuration_status, execution_mode, diagnostic_codes}]}'
```

必须确认：

- `registry_mode=true`；
- 当前 active adapter 仍与切换前一致；
- `projectx_topstep` 存在、`installed=true`、`configured=true`；
- profile 投影没有 username、API key、JWT 或完整 settings。

### 5.3 对 inactive ProjectX 做只读探测

下面的调用会临时构造 `projectx_topstep`、登录、选择账户与 active MNQ、拉取 REST snapshot、连接 SignalR，然后关闭 candidate；不会改变 active adapter，也不会调用 mutation：

```bash
curl -fsS -X POST \
  http://127.0.0.1:8115/broker/profiles/projectx_topstep/validate \
  | jq '{profile_id, valid, manifest, connection, open_order_count: (.open_orders | length), position_count: (.positions | length)}'
```

通过条件：

- `profile_id=projectx_topstep`；
- `valid=true`；
- `manifest.adapter_id=projectx_topstep`；
- `manifest.environment=PAPER`（`LIVE=false`）或 `LIVE`（`LIVE=true`），不能是 `SIMULATED`；
- `connection.connected=true`；
- `open_order_count=0`；
- 所有 position quantity 为 0。

若 environment 为 `SIMULATED`，按第 4.4 节处理 persisted dry-run；这不是 read-only credential probe 通过。其他验证失败时不要改用 dry-run 兜底，按第 10 节的稳定错误定位配置。

## 6. 受控激活 ProjectX read-only

推荐通过主程序顶部栏 Broker Adapter Selector 选择 `TopstepX / ProjectX Adapter`。控制面会执行：

1. 全局 switch lock 与 side-effect gate；
2. 当前 adapter、Account 服务和目标 ProjectX 的空仓/挂单/partial-fill 检查；
3. 目标 read-only probe；
4. Redis selection CAS；
5. 通过 watchdog 重启 Broker Runner；
6. 校验 manifest identity 与 execution mode；
7. 刷新依赖服务；
8. 失败时回滚原 adapter。

切换前必须停止所有运行策略，并确保当前 adapter 与目标 ProjectX 账户都空仓无挂单。不要直接写 Redis key，也不要直接改容器中的环境变量。

如果顶部栏只显示 badge 而没有 selector，需要先按现有部署流程启用 `VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED` 并通过 service-watchdog 重启 frontend；不要绕过主 API 直接改 selection。

切换完成后检查：

```bash
curl -fsS http://127.0.0.1:8115/readyz | jq
curl -fsS http://127.0.0.1:8115/broker/manifest | jq '{adapter_id, environment, execution_mode: .capabilities.native.executionMode, symbols: .capabilities.native.symbols, provider_order_api: .capabilities.native.providerOrderApiEnabled}'
curl -fsS http://127.0.0.1:8115/broker/profiles | jq '{active_profile_id, profiles: [.profiles[] | select(.profile_id == "projectx_topstep") | {active, configured, execution_mode, dry_run, diagnostic_codes}]}'
```

必须满足：

- `/readyz.status=ready` 且 `connection.connected=true`；
- `manifest.adapter_id=projectx_topstep`；
- `capabilities.native.executionMode=read_only`；
- `capabilities.native.symbols=["MNQ"]`；
- `providerOrderApiEnabled=false`；
- profile `active=true`、`execution_mode=read_only`、`dry_run=false`。

## 7. read-only 功能核验

### 7.1 脱敏查看 reconciliation 状态

`/broker/read-only/report` 是本机诊断接口，原始响应包含账户和 provider snapshot，不得复制到公开位置。使用以下投影检查：

```bash
curl -fsS http://127.0.0.1:8115/broker/read-only/report | jq '{
  schemaVersion,
  adapterId,
  executionMode,
  account: {canTrade: .account.canTrade, isVisible: .account.isVisible, simulated: .account.simulated},
  activeContract: {id: .activeContract.id, name: .activeContract.name, symbolId: .activeContract.symbolId, activeContract: .activeContract.activeContract, tickSize: .activeContract.tickSize, tickValue: .activeContract.tickValue},
  openOrderCount: (.openOrders | length),
  positionCount: (.positions | length),
  recentTradeCount: (.recentTrades | length),
  reconciliationSequence,
  lastReconciledAt,
  reconciliationHistory,
  providerCallCounts,
  localSimulatedOrderCount
}'
```

必须满足：

- `executionMode=read_only`；
- active contract 为 `F.US.MNQ`，active=true，tick size/value 为 `0.25/0.5`；
- `localSimulatedOrderCount=0`；
- `providerCallCounts.order_mutation` 和 `position_mutation` 缺失或为 0；
- reconciliation sequence ≥ 1；
- history 中所有 `unexplainedDifferenceCount=0`。

### 7.2 核验 market SignalR

在 MNQ 正常交易时段请求一次 snapshot：

```bash
curl -fsS -X POST \
  -H 'Content-Type: application/json' \
  -d '{"contract":{"symbol":"MNQ"},"snapshot_timeout":5}' \
  http://127.0.0.1:8115/broker/market/snapshot \
  | jq '{symbol, bid, ask, last, timestamp, source, contract}'
```

通过条件：`source=projectx.market_hub`、symbol=MNQ、timestamp 为带时区的当前 UTC 时间，bid/ask 合理且 `ask>=bid`。休市期间没有新 quote 不能作为失败依据，应在真实交易时段复核。

### 7.3 核验 mutation 被拒绝

不要用真实订单 payload“试一下”。read-only 的 mutation-zero 已由自动测试和 adapter capability 保证；连续运行验收只检查报告中的 mutation counters 始终为 0。任何 `order_mutation>0` 或 `position_mutation>0` 都是立即失败条件。

## 8. 连续多交易日 soak

### 8.1 普通连续运行

在切换完成后 5 分钟内，从仓库根目录运行：

```bash
scripts/validation/projectx_read_only_soak.py \
  --run-id topstep-ro-YYYYMMDD \
  --duration-seconds 172800 \
  --poll-interval-seconds 30
```

`172800` 是 48 小时。应选择覆盖至少两个真实交易日且不跨完整周末的窗口；若交易日安排需要更长时间，应相应增加 duration。程序必须运行在本地个人设备，不得迁移到 VPS/VPN。保持终端会话和设备供电、网络稳定；脚本退出即表示该 run 结束，不能把多个 run 的时间简单拼接成一次连续验收。

脚本默认要求首次观察时 `lastReconciledAt` 不超过 300 秒。如果切换完成较久后才启动，可先通过 watchdog 安全重启 Broker Runner 并重新检查 ready；不建议通过放宽阈值掩盖陈旧 startup snapshot。

证据目录：

```text
logs/projectx-read-only/<run-id>/
├── evidence.jsonl
└── summary.json
```

账户和合约仅以 run-id 加盐指纹记录；API key、JWT 和原始账户对象不会写入 evidence。

### 8.2 重启恢复验收

先在终端 A 启动带重启要求的 soak：

```bash
scripts/validation/projectx_read_only_soak.py \
  --run-id topstep-ro-restart-YYYYMMDD \
  --duration-seconds 3600 \
  --poll-interval-seconds 5 \
  --restart-grace-seconds 120 \
  --require-restart
```

等待至少出现一条 `read_only_observation` 后，在终端 B 通过 watchdog 重启：

```bash
curl -fsS -X POST \
  -H 'Content-Type: application/json' \
  -d '{"reason":"ProjectX read-only restart acceptance","source":"operator:projectx-read-only-runbook"}' \
  http://127.0.0.1:8110/watchdog/actions/services/broker-runner/restart | jq
```

工具只在以下条件全部满足时计入一次成功 restart：

- 观察到新的 adapter `connected_since`，或 reconciliation sequence 出现代际重置；
- 新进程的 `lastReconciledAt` 晚于重启前；
- 120 秒内重新 ready；
- 重启后 account/contract 加盐指纹不变；
- mutation count 和 unexplained difference 仍为 0；
- 最终 `restartCount>=1`。

不要通过直接 `docker restart` 进行该测试。

### 8.3 summary 通过标准

普通与重启 run 的 `summary.json` 必须满足：

```text
status                         = passed
polls                          > 0
providerMutationCallCount      = 0
unexplainedDifferenceCount     = 0
failures                       = []
accountFingerprint             在整个 run 中不变
contractFingerprint            在整个 run 中不变
restartCount                   >= 1（仅 --require-restart run）
```

任何一次 profile/mode/connection/MNQ identity 错误、provider mutation、未解释 reconciliation 差异、账户/合约变化或超过重启宽限都使整个 run 失败，不能删除失败行后继续沿用同一 run ID。

## 9. TopstepX UI 独立对账

ProjectX REST 与 TopstepX UI 可能来自同一 provider 数据源，因此 REST 自己不能替代 UI 独立证据。至少在以下三个 checkpoint 保存带 UTC 时间的本地证据：

1. soak 开始；
2. Broker Runner 重启恢复后；
3. soak 结束。

每个 checkpoint 对照：

- 选中的 account；
- balance；
- position 数量与方向；
- open order 数量与状态；
- 最近 trades 的时间、方向、数量、价格和费用；
- active MNQ contract。

TopstepX 支持在 Orders 或 Trades 面板选择日期范围后 Export；官方步骤见 [TopstepX — Exporting Trades](https://help.topstep.com/en/articles/14434175-topstepx)。导出文件和截图是本地敏感验收材料，不应提交到 Git。

如果验收窗口内账户完全没有交易，订单/成交均为空可以是正确状态，但不能单独证明 market stream 正常；还必须保留第 7.2 节正常交易时段的 MNQ snapshot 证据。

只有 UI/导出与本地只读报告能够逐项解释，才可把“无未解释差异”记为通过。差异不能用“最终看起来一致”覆盖；必须记录发生时间、REST snapshot、UI 证据和解释。

## 10. 常见失败与处理

| 错误/症状 | 含义 | 处理 |
|---|---|---|
| `broker_profile_configuration_invalid` | read-only 必填字段缺失、mode/market data 不匹配或布尔值非法 | 按第 4.3 节逐项修正；不回退 dry-run |
| authentication rejected / HTTP 401/403 | username/API key 不匹配、key 失效或 API Access 未生效 | 在 TopstepX Settings/API 重新确认或轮换 key；不要打印 key |
| account selector matched 0 | ID/name 错误，或账户不可见 | 从 TopstepX/Account API 重新确认精确值 |
| account selector matched >1 | selector 不唯一 | 改用精确数值 Account ID |
| active MNQ resolution returned 0 | `LIVE` 选择错误、合约不可用或显式 ID 过期 | 核对 `LIVE` 与 `Contract/available`；更新 contract ID |
| active MNQ resolution returned >1 | 换月期存在多个 active match | 设置精确 `ACTIVE_CONTRACT_ID`，禁止猜测 |
| MNQ tick metadata is unexpected | provider 返回的合约不是预期 MNQ | 停止验收并核对 contract；不放宽校验 |
| `/readyz` 为 503 | REST/SignalR 尚未连接或某个 stream 断开 | 查看 `logs/broker_runner*` 中的稳定错误码；修复网络/凭据，不切换模式 |
| target has positions/open orders | 目标账户非空 | 在 TopstepX UI 人工处理并重新 probe |
| initial provider reconciliation is stale | soak 启动距最近 startup/reconnect 超过默认 300 秒 | 通过 watchdog 重启后立即开始新 run |
| account/contract fingerprint changed | 运行期间账户或合约发生变化 | 当前 run 失败；确认换月/selection 后以新 run ID 重验 |
| provider mutation count > 0 | read-only 安全边界被破坏 | 立即停止验收、保存证据、禁用 ProjectX profile并调查 |
| restart grace exceeded | Broker Runner 未在限制时间内恢复 | 当前 run 失败；检查 watchdog result、服务日志、REST/SignalR 网络 |

日志排查优先读取仓库 `logs/`，不要为了看日志直接操作容器。日志或报错中若意外出现 API key/JWT，应立即轮换 key，并把相关文件按敏感事件处理。

## 11. 停止与回滚

若 read-only 验收失败：

1. 停止所有策略启动动作；
2. 保留 soak evidence、watchdog response 和 UI checkpoint；
3. 通过主程序 Broker Adapter Selector 受控切回原 adapter；
4. 确认控制面完成 rollback、gate 已清除；
5. 检查原 adapter manifest、ready、positions 和 open orders；
6. 修复 ProjectX 配置后，使用新的 run ID 重新验证。

不要直接删除 Redis selection，不要把 `read_only` 改成 `dry_run` 伪装成功，也不要启用 `provider_api` 排查连接问题。

## 12. 验收清单

- [ ] TopstepX API Access 已开通，API key 来自 Settings/API
- [ ] 运行设备为本地个人设备，无 VPS/VPN/远程执行
- [ ] `config/broker_runner_service.env` 权限为 `0600` 且未被 Git 跟踪
- [ ] 保留现有 adapter，只追加 `projectx_topstep`
- [ ] execution=`read_only`，market data=`provider_read_only`
- [ ] account selector 唯一匹配
- [ ] active MNQ 严格解析，tick metadata 正确
- [ ] provider activation 相关字段全部保持关闭/空值
- [ ] inactive profile validate 通过且目标账户空仓无挂单
- [ ] 通过控制面激活，未直接写 Redis
- [ ] manifest/profile/report 均为 `projectx_topstep/read_only`
- [ ] 正常交易时段 MNQ market snapshot 通过
- [ ] 连续多个交易日 soak `status=passed`
- [ ] watchdog restart run `restartCount>=1`
- [ ] provider mutation count=0、unexplained difference=0
- [ ] TopstepX UI/Export 三个 checkpoint 无未解释差异
- [ ] 证据不含 API key、JWT 或公开账户数据
