# Phase 5 — Realtime Runtime 验证

状态：**COMPLETED / AUTOMATED + DATABASE VERIFIED / EXTERNAL IB GATE WAIVED**
更新时间：2026-08-11

Phase 5 已实现完整的 V1 Realtime Runtime。账户级 IB 原生 `10197` 仍使真实行情
session 与 4 小时 soak 无法执行；该外部门槛不能由代码或 API client ID 修复。根据
用户 2026-08-11 的明确指示，此项不再阻塞 Phase 0–5 提交，但不会从报告中删除。

## 1. 已实现范围

- IANA timezone session window、跨午夜、DST、周末与 holiday 语义；
- `STOPPED/PREPARING/RUNNING/PAUSED/DEGRADED/RECOVERING/ERROR/ADAPTER_UNAVAILABLE`；
- 进程恢复、heartbeat、显式 Stop 与 service shutdown 区分；
- immutable Adapter binding 检查，active Adapter 改变时不转换 Definition；
- 多 Discovery Source 完整 snapshot 的 `ALL` 交集、conId identity、TTL 与 re-entry；
- snapshot/history/news enrichment、共享 Formula Feature Engine、四态 Filter；
- history single-flight、有界并发、按 contract 复用的 latest-only realtime stream；
- candidate exit delayed detach、资源池关闭与 orphan 防护；
- historical HOD seed、min break、cooldown、确定性 event ID 与数据库幂等；
- candidate、stage/symbol trace、event、session run 和 runtime state 持久化；
- per-definition event/trace Redis channel 与 coalesced summary channel；
- active Definition limit、payload byte limit 和 REST pagination；
- Start/Pause/Resume/Stop 202 contract；计划暂停与手动暂停语义分离；
- 非交易时段手动 Resume 已消费后返回真实计划状态，不依赖瞬时 `PREPARING`。

Runtime 只使用 Broker Runner REST + Redis。`src/screeners` 不导入 IB/vendor package。

## 2. 验证结果

| 范围 | 结果 |
|---|---:|
| Screeners unit/contract suite | 51 passed, 2 integration skipped by default |
| Phase 5 real MariaDB integration | 1 passed |
| Runtime coordinator + route focused tests | 7 passed |
| Broker Runner stream/error regression | 28 passed |
| CCXT client/adapter focused regression | 25 passed |
| IBKR + CCXT adapter suites | 58 passed |
| `ati-shared-sdk` full suite | 341 passed |
| Ruff（Screeners + 相关 Broker Runner 文件） | passed |

真实 MariaDB integration 验证：

- PREPARING -> RUNNING -> STOPPED CAS 状态转换；
- active Definition 上限拒绝；
- recoverable runtime projection；
- session run 创建/完成；
- candidate upsert、lifecycle filter 与分页；
- stage/symbol trace 持久化；
- HOD event 插入幂等与事件分页；
- test-only 数据在 `finally` 中按唯一前缀删除。

自动化 Runtime 使用两个完整 Discovery Source，交集得到一个 symbol，并完成：

```text
DISCOVERY -> FIELDS -> CUSTOM FIELDS -> FILTERS -> WATCH -> DETECT -> EVENT
```

测试同时覆盖 sequence gap 后 `DEGRADED -> RECOVERING -> RUNNING`、进程恢复、
Adapter mismatch、stream 关闭和计划/手动暂停竞态。

## 3. 外部 IB 门槛记录

可见容器 `phase2-screeners-runner` 使用独立 client ID `75`，Scanner 正常，但 AAPL
realtime-price 被 IB 返回：

```text
10197 No market data during competing live session
```

client ID `74` 与 `75` 均得到相同结果，已排除 API client ID 冲突。Runner REST
请求均为 200，错误通过 Redis status envelope 投影为
`screener_market_data_competing_session`；若同步建流失败则返回 HTTP 503，未知错误才
属于内部故障。

因此以下两项未取得外部实盘证据：

- 一个完整 IB Paper active session；
- 4 小时无 orphan/sequence regression/内存稳定 soak。

它们保留为后续环境复验项，但按用户明确授权不阻塞 Phase 5 完成和代码提交。

## 4. Broker Runner 50001 与 WebSocket 恢复验证

Phase 5 收尾期间，主 Runner 的 CCXT/OKX historical-bar streams 暴露出两个独立的
可恢复故障：WebSocket ping-pong keepalive timeout，以及 OKX Demo REST
`50001 / OnMaintenance`。修复没有隐藏异常：

- raw WebSocket timeout 被投影为带 operation/error type/generation 的稳定
  `broker_connection_error`；Runner 继续发布 `RETRYING` status；
- public ticker/trade、bar、private order/account 使用隔离的 WebSocket boundary；
  bar reset 不会连带关闭 private order stream；
- 同一 boundary、同一失效 generation 的并发 stream 只关闭 WebSocket 一次，后续
  retry 使用新 generation；
- `50001/OnMaintenance/Service temporarily unavailable` 被识别为 read transient；
- 三次请求窗口仍失败时，Runner adapter startup supervisor 按 1–30 秒指数退避继续
  启动，不会一次失败后永久停在 `installed`；
- 每次 retry/reset 仍保留 WARNING、稳定 event、operation、error type 和 attempt。

实机重启验证中，OKX 一度返回 50001/timeout；Runner 随后自动进入
`trading_ready`，`/readyz` 返回 200。新建 BTC/USDT 1-minute historical-bar stream
后，Redis 连续收到 sequence 41–84 的数据；验证 stream 最后通过 DELETE 主动关闭，
返回 `stopped=true`。
