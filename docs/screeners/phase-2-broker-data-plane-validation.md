# Phase 2 — Broker SDK、IB Adapter 与 Broker Runner 数据面验证

状态：**IMPLEMENTED / LIVE EXIT GATE BLOCKED**
更新时间：2026-08-11

Phase 2 尚未标记为完成，也尚未提交。代码实现和自动化验证已经完成；唯一未通过的是必须从 IB 获得有效数值实时价格的 Live Exit Gate。

## 1. 已实现范围

### Broker SDK

- Screener 能力统一由 `supports_screener` 声明，provider 原生 scanner 细节只放在 `native.scanner`；
- 新增 adapter-neutral discovery request、完整 replace snapshot、symbol identity DTO；
- 新增统一 Physical Task DTO，支持 `SUBSCRIPTION` 和 future REST `INTERVAL` 语义；
- 新增新闻 provider/metadata 与 fundamental report DTO；
- protocol minor 更新为 `1.1`，IB Adapter 更新为 `0.2.0`。

### IB Adapter

- `reqScannerSubscription` 转换为 latest-only async iterator；
- 每次 callback 输出完整 replace snapshot；
- iterator 关闭、取消、错误时解绑 listener 并 cancel native request exactly once；
- 一次性旧 scanner API 复用同一 streaming 生命周期；
- subscription key、类型、row limit 与 filter scalar 严格校验；
- 322、162、10360、10197、10358 等 IB 错误投影到稳定 Screener code；
- 2104/2106 等 farm connectivity notice 不再错误触发 scanner 重建；
- news 只返回 provider/headline/article identity，不返回 article body；
- fundamental report 类型和权限错误受控；
- core IB Adapter 与独立 `ibkr-paper` package 保持等价实现。

### Broker Runner 与共享 Client

- `POST /broker/streams/scanner` 与强类型 OpenAPI request schema；
- 完整 snapshot Redis envelope、单调 sequence、retry/error/cancel status；
- consumer 先订阅 channel、再 heartbeat 激活 native stream，避免首个 snapshot 丢失；
- owner heartbeat、孤儿 subscription 回收；
- permanent error 不重试，transient error 使用同一 channel 重建；
- `/broker/streams/status` 投影 active scanner blocker；
- Broker adapter switch preflight 在 Screener 运行时返回 `broker_switch_screener_running`；
- news provider、historical news 与 fundamental REST query；
- 非 Screener adapter 返回 `screener_not_supported`；
- 共享 `BrokerRunnerClient` 仅通过 Runner REST + Redis 消费，无 IB/vendor import。

## 2. 自动化验证结果

| 范围 | 结果 |
|---|---:|
| 主仓库 Phase 2 定向测试 | 91 passed |
| `ati-shared-sdk` 全量测试 | 340 passed |
| 独立 `ibkr-paper` Adapter 测试 | 17 passed |
| Ruff（全部 Phase 2 修改文件） | passed |
| Python compileall | passed |
| Git diff check | passed |

覆盖内容包括：full replace、latest-only 背压、sequence/retry、exactly-once cancel、无 pending queue task 泄漏、owner activation/expiry、稳定 native error、synthetic REST Physical Task、OpenAPI schema、unsupported adapter、Broker switch blocker 和无 vendor import consumer。

## 3. Live IB 验证

使用隔离的只读 Broker Runner：

- Adapter：`ibkr_paper`；
- IB Gateway：容器内部 paper port `4004`；
- 独立 client ID：`74`；
- 服务注册关闭；
- 独立 Redis channel prefix；
- 未修改当前系统 active broker；
- 验证后临时容器已删除。

连接验证通过：

```text
ready=true
adapter=ibkr_paper
connected=true
client_id=74
```

Scanner subscription 能返回数据，且修正后不会把 IB farm connectivity notice 当作订阅失败。由于当前时段 30 秒内没有第二次稳定 Scanner 更新，未把早期由重建产生的两个 snapshot 误计为 Exit Gate 通过。

严格实时价格验证失败：

```text
nativeCode=10197
No market data during competing live session
stableCode=screener_market_data_competing_session
```

Runner 已正确发布 permanent `ERROR`，不会返回全空价格，也不会无限重试。

## 4. 未完成的 Exit Gate

Phase 2 的退出条件仍是：

> 独立 consumer 仅通过 Runner REST + Redis，在同一次验证中收到两个正常 Scanner snapshots 和至少一个包含 bid/ask/last/close 数值的 realtime price；consumer 不导入 IB/vendor package。

当前需要外部处理：结束同一 IB 用户在另一 IP/TWS 会话上的实时行情占用，然后重新运行：

```text
tests/screeners/verify_phase2_runner_consumer.py
```

只有该命令严格通过后，才把 Phase 2 标记为 COMPLETED、更新本报告并提交 Phase 2 各仓库代码。

### 2026-08-11 再次复验

在 Phase 3 独立服务验证完成后，重新创建相同隔离边界的 read-only Runner：

- IB Gateway paper port `4004`；
- client ID `74`；
- 独立 active-adapter Redis key 与 event channel prefix；
- service registry disabled；
- 验证结束后容器删除并清理 stream。

Runner 再次正常连接 IB，但严格 consumer 在约 6 秒内收到 permanent error：

```text
realtime_price failed: screener_market_data_competing_session
nativeCode=10197
```

因此 Live Exit Gate 仍未通过，Phase 2 状态不变，未提交代码。

### 2026-08-11 05:43 UTC 用户确认恢复后的复验

再次使用隔离只读 Runner 验证，边界保持不变：IB Paper `4004`、client ID
`74`、独立 active-adapter key/event prefix、禁用注册、未切换当前运行中的 CCXT
broker。Runner readiness 明确返回：

```text
adapter=ibkr_paper
state=connected
host=ib-gateway
port=4004
client_id=74
```

严格 consumer 启动 Scanner 与 AAPL realtime-price stream 后，IB 仍立即返回：

```text
realtime_price failed: screener_market_data_competing_session
nativeCode=10197
```

本次临时 Runner 与临时环境文件均已删除。连接恢复不等于实时行情会话占用已释放，
所以 Exit Gate 仍未通过，Phase 2 仍不提交。

### 2026-08-11 06:29 UTC 重启 IB 容器后的复验

用户重启 `ib-gateway` 后，再次以全新 Redis active-adapter key、event channel
prefix 和只读 client ID `74` 启动隔离 Runner。Gateway 启动日志确认 Paper 登录完成，
Runner readiness 返回：

```text
adapter=ibkr_paper
state=connected
host=ib-gateway
port=4004
client_id=74
```

严格 consumer 成功通过 Runner REST 创建 Scanner 与 AAPL realtime-price stream，
并通过 Redis 等待数据；约 6 秒后 realtime-price stream 收到 Runner 映射后的永久错误：

```text
stableCode=screener_market_data_competing_session
nativeCode=10197
No market data during competing live session
contract=AAPL / SMART / NASDAQ / USD
```

Runner 日志同时确认该错误发生在 IB 原生实时行情请求，stream 随后按设计停止且没有
无限重试；Scanner 在 consumer 清理时由 IB 返回正常 cancellation。验证前遗留的
Phase 5 test-only 数据已由自清理数据库集成测试删除（`1 passed`），验证后临时
Runner、streams 与临时环境文件也已删除。

结论：容器重启恢复了 Gateway 和 API 连接，但没有释放 IB 账户在另一 live session
上的实时行情占用。严格 Exit Gate 仍未通过，Phase 2 继续保持未完成、未提交。

### 2026-08-11 06:49 UTC 更换 client ID 的对照复验

在用户确认没有其他 IB 客户端运行后，将隔离 Runner 的 API client ID 从 `74`
改为全新的 `75`，同时使用新的 active-adapter Redis key、event channel prefix 和
独立端口。为避免影响当前 Adapter，验证进程运行在现有 broker-runner 容器内的
第二个只读进程；主 Runner 始终保持运行。Readiness 明确证明新 client ID 已生效：

```text
adapter=ibkr_paper
state=connected
host=ib-gateway
port=4004
client_id=75
```

严格 consumer 成功创建 Scanner 与 AAPL realtime-price stream，但约 6 秒后仍收到：

```text
stableCode=screener_market_data_competing_session
nativeCode=10197
No market data during competing live session
```

因此 10197 与 API client ID 冲突无关；client ID `74` 和 `75` 均能连接同一个
Gateway session，但 IB 上游都拒绝该 session 的 live market data。验证后两个
stream 均已删除，精确终止端口 `18117` 的隔离进程，临时环境/启动文件已删除，
主 broker-runner `/healthz` 仍为 `ok`。

Phase 2 Exit Gate 继续保持未通过、未提交。后续应排查账户级 live session（包括
TWS/Gateway 之外的 Client Portal/Web/API session）或等待 IB 服务端释放旧 session；
继续更换 API client ID 不会解决该错误。

### 2026-08-11 06:57 UTC 用户创建可见容器后的复验

用户按验证命令创建并保留了独立容器 `phase2-screeners-runner`，映射端口
`127.0.0.1:18115 -> 8115`。本次不使用隐藏进程，也不在验证后停止或删除容器，
完整原生日志可由用户持续查看：

```text
docker logs -f phase2-screeners-runner
```

Readiness 再次证明 `ibkr_paper`、Paper `4004`、client ID `75` 已连接。严格
Runner REST + Redis consumer 创建两个 streams 后，容器在
`2026-08-11T06:57:52Z` 记录：

```text
Error 10197, reqId 4: No market data during competing live session
contract: AAPL / conId=265598 / SMART / NASDAQ / USD
stream_type: realtime_price
```

随后 Runner 按 permanent error 语义停止 realtime-price iterator；consumer 删除
Scanner 与 realtime-price streams，Scanner 的原生 `162 ... subscription cancelled`
是清理请求的预期结果，不是根因。容器继续运行并保留日志。

结论与 client ID `74`/`75` 对照一致：请求已到达 IB 且 contract 已成功解析，
失败点完全位于 IB 对 live market data session 的账户级仲裁，不是 Docker、Redis、
Runner REST、symbol qualification 或 API client ID 冲突。Phase 2 仍不提交。

### Scanner 主动取消日志等级修正

根据实盘日志复核，Runner 主动执行 `cancelScannerSubscription()` 后 IB 返回的
`162 / API scanner subscription cancelled` 属于预期 acknowledgement，不应记录为
ERROR。实现增加 reqId 关联的一次性、60 秒 TTL cancellation marker：

- 仅在本地即将主动 cancel 时登记 native reqId；
- 仅匹配同一 reqId 的 `162 / API scanner subscription cancelled`；
- 匹配后消费 marker 并把该条 `ib_async.wrapper` record 降为 DEBUG；
- 未登记、重复或其他 162 错误继续保持 ERROR。

定向测试：`14 passed`。重启可见容器并于 `2026-08-11T07:55:43Z` 重跑严格
consumer 后，日志仍保留真正的 10197 ERROR，但主动删除 Scanner 后不再出现 ERROR
级 cancellation 162；两个 stream DELETE 均为 200。

### 永久 Broker 拒绝不再伪装成 500/内部故障

复核同一时间段的 Uvicorn access log 后确认：Scanner、realtime-price、heartbeat 和
两个 DELETE 请求全部返回 HTTP 200；粘贴日志并不是实际 HTTP 500，而是已经通过
Redis status envelope 投影的永久 Broker 拒绝仍以 WARNING traceback 输出。

Runner 现将 allowlist 中的永久 `BrokerError` 记录为 INFO，不附 traceback，同时保留：

```text
status=ERROR
code=screener_market_data_competing_session
nativeCode=10197
retryInSeconds=null
```

未知 iterator 异常或不可分类错误仍保持 WARNING traceback。若 realtime stream 在
REST 建立阶段同步抛出同一错误，API 明确返回 HTTP 503 和稳定 code，而不是 500。
定向回归结果：`27 passed`。
