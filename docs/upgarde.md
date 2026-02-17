# winglight/algo-trader 交易系统评估与代码审计报告

## 执行摘要

本次研究基于已启用连接器：**github（api_tool）**，对指定仓库的关键文件与文档进行检索与分析，并在必要处补充权威外部资料用于阈值与方法论校准（如交易时段、API 限速/错误码、回测过拟合统计检验）。仓库定位为围绕 **entity["company","盈透证券（Interactive Brokers）","broker-dealer api"]** 网关/接口构建的量化交易后端雏形，核心能力覆盖：服务网关、订单服务、市场数据落盘（Parquet）、风险服务（规则与事件）、脚本化回测/策略回放、Docker/脚本化部署与 watch-dog 健康自愈。fileciteturn86file0L1-L1

关键结论如下：

- **总体成熟度**：更像“可运行的交易平台后端骨架 + 可用的回测回放脚本”，距离“面向美股与指数期货的可审计、可长期稳定实盘系统”仍有明显差距，主要缺口集中在：**回测真实性（成交/滑点/费用/撮合与约束）、风控闭环与对账恢复的持久化、统一监控指标体系、以及交易时段/假日/合约换月与公司行动的工程化处理**。fileciteturn51file0L1-L1 fileciteturn80file0L1-L1 fileciteturn83file0L1-L1
- **亮点**：
  - 回测脚本 `scripts/run/simulate_strategies.py` 具备“**数据可用性检查→缺口回补→多周期K线聚合→策略回放→生成报告（含 trade list、equity curve、benchmark curve、MAE/MFE）**”的端到端流程，并对 CME 指数期货的非交易时段与节假日做了显式处理（含强制平仓窗口）。fileciteturn51file0L1-L1
  - 订单服务实现了较完整的“**下单持久化→IB 回执与成交回调处理→重复成交幂等→手动与后台对账同步→异常订单（zombie/无外部ID）清理→全局风控闸门**”的工程化细节，这是仓库最接近实盘级能力的部分。fileciteturn83file0L1-L1
  - `tools/service_watchdog.py` 提供多服务健康检查与自动重启，并具备“首次健康后才启用重启阈值/指数退避/冷却时间/重启后验证”等相对严谨的自愈机制。fileciteturn84file1L1-L1
- **高优先级风险（建议先修）**：
  1) 回测指标与成交模型不一致：Sharpe 直接对“单笔 trade pnl 序列”计算，且缺少滑点/手续费/买卖价差/撮合约束建模；这会显著低估风险并高估收益（对美股与指数期货都成立）。fileciteturn51file0L1-L1  
  2) 风控闭环未完全贯通：风险服务以文档描述为“规则+评估+事件发布”，但订单服务目前的在线风控主要是 Redis 全局闸门键值；缺少“下单前调用 Risk evaluate + 下单后风控事件反推”的一致性验收口径。fileciteturn69file0L1-L1 fileciteturn83file0L1-L1  
  3) 状态恢复的持久化边界：订单服务存在内存级缓存（未匹配成交/事件、exec 匹配、fill marker 等），服务重启会丢失；虽提供 broker 轮询对账，但缺少“可审计的事件溯源与重放”作为兜底。fileciteturn83file0L1-L1  

## 研究范围与仓库概览

本报告优先基于 github 连接器检索并分析以下关键产物（按用户要求）：根目录 README、`scripts/run/simulate_strategies.py`、`src/market_data/storage.py`、`src/orders/service.py`、风险服务 API/对接文档、`tools/service_watchdog.py`、`docker/README.md` 等。fileciteturn86file0L1-L1 fileciteturn51file0L1-L1 fileciteturn80file0L1-L1 fileciteturn83file0L1-L1 fileciteturn69file0L1-L1 fileciteturn84file1L1-L1 fileciteturn85file0L1-L1

此外，仓库自带的 IB 封装设计文档（说明其基于 ib_async 的异步封装与服务侧注入方式）被用于补齐对 `src/ib/client.py`（受安全检查限制无法直接拉取源文件）的理解。fileciteturn73file1L1-L1 fileciteturn73file4L1-L1 fileciteturn73file0L1-L1

外部权威资料方面，用于阈值与机制校准的主要包括：

- entity["company","盈透证券（Interactive Brokers）","broker-dealer api"] Client Portal API 的 pacing 限制（全局 10 req/s，超限返回 429，并有惩罚机制）。citeturn2search1  
- IB TWS API 错误码 300 “Can’t find EId with ticker Id” 的含义（取消不存在的行情订阅导致的噪声错误），与仓库 README 提到的日志过滤点相呼应。citeturn4search2  
- entity["organization","CME Group","derivatives exchange operator"] 官方说明：交易时段/假日时段会调整、以 CT 为主且通常在假日前约两周最终确定；这直接影响指数期货的“交易时段与强平窗口”建模验收标准。citeturn5view0  
- 回测过拟合与多重检验的代表性工作：PBO（Probability of Backtest Overfitting）与 DSR（Deflated Sharpe Ratio）的论文/工作论文信息，用于建议在参数寻优与 walk-forward 中引入“统计显著性校正”。citeturn4search1turn4search6  

## 交易系统评估方法

本节给出一套可操作的评估方法，作为“图片流程（策略→执行→部署监控→优化→报告）”的工程化扩展，覆盖美股与指数期货两类场景的共同与差异性风险面。

下表给出**评估维度→可量化指标→检测方法→阈值/验收标准→优先级**。阈值的选择遵循：先保证“不会把明显坏系统带入实盘”，再逐步提高“收益-风险效率”；对交易时段与 API 限速等“外生约束”，严格以权威规则为上限并留安全裕度（例如 IB 的 10 req/s 全局限制需要在系统中落地节流）。citeturn2search1turn5view0

| 评估维度 | 指标（量化） | 检测方法（可复现） | 阈值/验收标准（建议） | 优先级 |
|---|---|---|---|---|
| 数据完整性 | K线缺失率、重复率、时间戳单调性 | 对每个 symbol×timeframe 做全量时间栅格；统计缺口、重复、乱序 | 缺失率 ≤0.1%；重复率 ≤0.01%；乱序=0（否则需重排并记录） | 高 |
| 数据正确性 | OHLC 合法性、异常跳点 | 规则：High≥max(Open,Close)、Low≤min(Open,Close)；Z-score/百分位跳点 | 规则违规=0；异常跳点需进入隔离/修正流程（可接受被剔除≤0.05%） | 高 |
| 企业行动/合约连续 | 美股复权一致性；期货换月连续 | 美股：对比复权/不复权收益差；期货：连续合约拼接验证（roll date、价差） | 仓库未提供则判“不合格”；需补齐复权或明确不支持并限制使用范围 | 高 |
| 时段与交易日历 | 交易窗口、假日、提前收市 | 引入权威日历；回测与实盘共用同一 Session 判定 | 交易时段规则必须可配置且可热更新；假日以官方为准且允许临近假日更新 citeturn5view0 | 高 |
| 回测成交模型 | 滑点、手续费、买卖价差、撮合规则 | 建立统一 FillModel；与真实成交统计对齐 | 允许偏差：回测 vs 实盘平均滑点误差 ≤20%；手续费模型误差≤5%（以账单为准） | 高 |
| 回测无未来函数 | look-ahead / data snooping | 事件驱动回放；禁止使用未来 bar；对指标计算设“只读历史窗口” | 发现未来引用=0；否则阻断发布 | 高 |
| 回测稳健性 | OOS 表现、参数稳定性、PBO/DSR | Walk-forward；CSCV/PBO；DSR | PBO 明显偏高则禁止上线；DSR 显著性不过则降级为“研究态” citeturn4search1turn4search6 | 高 |
| 风控闭环 | 下单前风控通过率、拒单原因分布 | 风控服务评估日志 + 订单服务拒单记录对齐 | 关键规则（最大仓位/最大日亏/单笔止损）必须 100% 命中；拒单原因可追溯 | 高 |
| 执行可靠性 | 下单成功率、撤单成功率、超时率 | 订单全链路 trace；按交易时段分桶统计 | 下单/撤单超时率 ≤0.1%；失败必须可重试或进入人工队列 | 高 |
| API 限速与退避 | 请求速率、429/惩罚触发 | 在客户端注入 rate limiter；压测 | 永不超过全局限制；429=0（或极低且具自动退避） citeturn2search1 | 高 |
| 对账与恢复 | 订单/成交一致性、重启恢复时长 | broker 拉取 open orders + executions；本地 DB 对账 | 重启后 5 分钟内恢复关键状态；不一致率≤0.05% 且必须有补偿任务 | 高 |
| 幂等性 | 重放事件是否重复入账 | 对每个 fill/order 引入唯一键（execId/source_hash） | 幂等冲突=0；重复事件不改变资金曲线 | 高 |
| 可观测性 | 关键指标覆盖率、告警延迟 | metrics + logs + traces；告警演练 | SLO：关键告警 1 分钟内触达；指标覆盖≥90%（下单、行情、风控、队列） | 中 |
| 安全与密钥 | 密钥泄漏扫描、权限最小化 | secret scanning；运行时只读挂载 | 明文密钥=0；密钥轮换可操作；生产环境禁用调试端点 | 高 |
| 部署可重复性 | 一键部署成功率、回滚时间 | CI/CD/compose 演练 | 30 分钟内可回滚；配置差异可审计 | 中 |

## 对仓库的逐模块评估

### SWOT 分析

- **Strengths（优势）**：后端基础设施较完整（网关/日志/Redis/DB/队列），订单服务实现细节丰富，提供服务自愈 watchdog；回测脚本具备数据缺口检测与报告生成链路。fileciteturn86file0L1-L1 fileciteturn83file0L1-L1 fileciteturn84file1L1-L1 fileciteturn51file0L1-L1  
- **Weaknesses（劣势）**：回测成交与风险指标计算偏“研究脚本级”；风险服务与订单服务的在线调用链尚不闭环；部分关键模块（如 `src/ib/client.py`、`src/risk_service/service.py`）在连接器侧受安全检查限制，无法直接审计源码，需依赖文档与测试描述推断；这对“严格代码审计”本身是风险信号（建议在本地/CI 环境补齐审计）。fileciteturn73file0L1-L1 fileciteturn69file0L1-L1  
- **Opportunities（机会）**：将现有订单服务的幂等/对账能力沉淀为统一事件模型；把 `simulate_strategies.py` 进化为统一 backtest engine，并接入实盘回放（paper trading）做 drift 监控；风险服务可成为统一风控中心（规则治理+指标+告警）。fileciteturn83file0L1-L1 fileciteturn51file0L1-L1 fileciteturn69file0L1-L1  
- **Threats（威胁）**：外部 API 限速/惩罚箱与交易所临时停市/时段调整会直接导致策略与执行失败；若系统缺少统一节流与恢复演练，实盘风险高。citeturn2search1turn5view0  

### 数据层评估

**覆盖模块**：`src/market_data/storage.py` 提供 `HistoricalDataProvider`（Parquet 落盘/读取/聚合）、`LocalDataIndexer`（目录扫描与可用性索引）、`BackfillScheduler`（缺口检测与入队）。fileciteturn80file0L1-L1

**正面证据与评价**（面向美股/期货共通）：

- 写入侧使用 `asyncio.Lock`（`HistoricalDataProvider._write_lock`）串行化写盘，降低并发写同一 symbol/timeframe 的竞态概率；同时对“多批次写入导致 symbol 列被字典编码”的 PyArrow 兼容问题做了显式 schema cast，体现了工程经验。证据：`HistoricalDataProvider.cache_bars()` 中的 lock 与 table.cast 逻辑（文件：`src/market_data/storage.py`，函数：`cache_bars`）。fileciteturn80file0L1-L1  
- 读取侧提供“索引优先、无索引则扫描”的路径，并在找不到数据时抛出带 reason/hint 的 `DataUnavailableError`，便于上层服务/脚本给出可操作提示（例如期望目录结构、建议刷新索引）。证据：`HistoricalDataProvider.fetch_bars()`、`DataUnavailableError`。fileciteturn80file0L1-L1  

**主要风险与建议（量化等级）**：

- **高风险：企业行动/复权与期货连续合约缺失**。数据结构只存储 OHLCV（`symbol,timestamp,open,high,low,close,volume`），仓库未看到对美股拆股/分红复权与指数期货换月连续（roll、价差调整、主力合约切换）的内建支持；这会导致策略回测与实盘标的定义不一致。证据：`_default_schema()` 字段集合与目录结构设计（文件：`src/market_data/storage.py`，函数：`_default_schema`、`_resolve_dataset_dir`）。fileciteturn80file0L1-L1  
  - **优先修复**：新增“adjustment layer”（美股复权因子表、期货 roll schedule/continuous mapping），并在 `MarketDataService` 侧输出明确的“原始/复权/连续”数据类型。
- **中风险：索引一致性与全量扫描的性能边界**。当 `LocalDataIndexer` 不可用或缓存失效时会全目录 rglob 扫描；在多标的×多周期下可能成为尾延迟瓶颈。证据：`HistoricalDataProvider.fetch_bars()` 在无 indexer 时走 `_scan_symbol_directory()`（文件：`src/market_data/storage.py`，函数：`fetch_bars`、`_scan_symbol_directory`）。fileciteturn80file0L1-L1  
  - **优先修复**：将索引持久化（SQLite/MariaDB 表）并做增量更新，避免请求路径全扫。
- **低风险：时间范围推断的可靠性**。`_infer_parquet_time_range` 依赖 Parquet metadata statistics；不同写入方式或压缩/版本可能导致统计缺失。当前已做 fallback（失败返回 None），但会影响可用性展示。证据：`_infer_parquet_time_range()`（文件：`src/market_data/storage.py`）。fileciteturn80file0L1-L1  

### 回测层评估（重点审查 simulate_strategies.py）

**覆盖模块**：`scripts/run/simulate_strategies.py`，核心为 `CandleReplayEngine` 与 `_ensure_market_data`。fileciteturn51file0L1-L1  

**能力结论**：该脚本提供了“数据准备→策略回放→生成 JSON/JS 报告”的可用工作流，适合研究与回归；但若作为上线前验收的唯一 backtest engine，风险偏高。

**关键证据与风险**：

- **高风险：成交与成本模型简化**。入场价格默认用 candle close/open，并允许 `entry_price_hint`；止损/止盈触发仅基于 OHLC 的区间判断并用 open+clamp 模拟跳空；缺少 bid/ask、盘口深度、滑点分布与手续费/交易所费用模型。证据：`CandleReplayEngine._resolve_execution_price()`、`_check_exit()` 及其填价格逻辑（文件：`scripts/run/simulate_strategies.py`，类/方法：`CandleReplayEngine`）。fileciteturn51file0L1-L1  
  - **优先修复建议**：抽象 `FillModel`（输入：signal、bar/quote、订单类型、交易时段；输出：fill price、partial fill、latency、slippage），并在回测报告中输出“预期滑点 vs 实测滑点”的误差。
- **高风险：Sharpe/风险指标口径不严谨**。脚本的 `_calculate_sharpe_ratio` 对 `pnls: Sequence[float]` 直接计算均值/标准差比值，实际输入是“每笔交易的 pnl”；这与常见的“等频收益序列（分钟/日）”Sharpe 口径不同，会造成在交易频率变化时不可比，也难以与实盘收益序列对齐。证据：`_calculate_sharpe_ratio()` 与 `_compute_trade_metrics()`（文件：`scripts/run/simulate_strategies.py`）。fileciteturn51file0L1-L1  
  - **优先修复建议**：改为基于固定频率（如 1m/1d）的收益序列计算 Sharpe，并输出 DSR/PBO 等稳健性指标用于参数筛选。citeturn4search6turn4search1  
- **中风险：交易日历实现为“美股常见假日集合 + CME session open/close”**。脚本实现 `_us_market_holidays()` 与 CME session 时段（`CME_SESSION_OPEN_TIME=18:00`、`CME_SESSION_CLOSE_TIME=17:00`，时区为 America/New_York），并在节假日前 30 分钟阻断交易与强平；该逻辑对“典型 CME 指数期货周度节奏”是合理近似，但与交易所官方“假日前时段可能临近两周才最终确定”的事实存在差距，需可配置且可更新。证据：`_us_market_holidays`、`_is_exchange_session_open`、`PRECLOSE_WINDOW`（文件：`scripts/run/simulate_strategies.py`）。fileciteturn51file0L1-L1 citeturn5view0  
  - **优先修复建议**：引入权威日历源（可离线缓存），并把“强平窗口/非交易窗口”从脚本常量迁移到配置与版本化日历。
- **中风险：回测-实盘对齐缺口**。脚本可以输出 benchmark curve、trade list、MAE/MFE 以及报告清单，但仓库未提供“将实盘成交/委托同口径落盘并与回测报告自动对比”的闭环组件（可视为“仓库未提供”项）。证据：报告生成仅写入 `reports/*.json` 与 `data_manifest.js`（文件：`scripts/run/simulate_strategies.py`）。fileciteturn51file0L1-L1  

### 执行与订单模块评估（美股与指数期货）

**覆盖模块**：`src/orders/service.py`（`OrderExecutionService`）。fileciteturn83file0L1-L1

**正面证据与评价**：

- 订单服务显式区分 STK 与 FUT，并对指数期货根符号集合（ES/MES/NQ/MNQ/YM/MYM/RTY/M2K 等）做规范化与交易所选择（当 sec_type=FUT 且 exchange 为空/SMART/GLOBEX 且匹配指数期货根符号时返回 CME）。这对“同一系统同时支持美股与指数期货”很关键。证据：`_INDEX_FUTURE_SYMBOLS`、`_normalise_exchange()`、`_matches_index_future()`（文件：`src/orders/service.py`，类/函数：`OrderExecutionService` 相关）。fileciteturn83file0L1-L1  
- 对成交事件做了较强的**幂等与去重设计**：使用 execId/permId/orderId+cumQty 等构造 fill marker，配合 `OrderFillRecord` 的 insert/unique 与 `source_hash`，避免重复成交回调导致重复计入 PnL。证据：`_extract_fill_marker()`、`_record_order_fill()`、`source_hash` 计算（文件：`src/orders/service.py`）。fileciteturn83file0L1-L1  
- 提供“实时事件缺失时的 broker 轮询对账”：`sync_with_broker()` 会请求 open orders 与 executions，并将更新回灌本地订单记录；对“服务重启/回调丢失”场景有一定兜底。证据：`sync_with_broker()`、`start_manual_sync_with_broker()`（文件：`src/orders/service.py`）。fileciteturn83file0L1-L1  

**主要风险与建议（量化等级）**：

- **高风险：在线风控并未以 Risk 服务为主干闭环**。订单服务的 `_enforce_global_risk_gate()` 仅检查 Redis 键（如 `risk:global:halt:daily_active`、`risk:global:halt:until`）决定是否拒单；而 Risk 服务文档描述其具备规则 CRUD、订单/仓位评估、事件与指标发布。两者之间缺少强一致的接口调用与验收用例（例如“下单前必须调用 /risk/evaluate/order 并持久化评估快照”）。证据：风险服务文档的 API/发布描述与订单服务仅全局闸门的实现（文件：`docs/risk_service/risk_service_api.md`；`src/orders/service.py`）。fileciteturn69file0L1-L1 fileciteturn83file0L1-L1  
  - **优先修复建议**：在订单提交流程中强制调用 Risk evaluate，并将评估结果（规则版本、触发事件、拒单原因）写入订单记录/事件表；没有评估快照的订单禁止进入实盘。
- **中风险：内存级缓存导致的重启不确定性**。未匹配的 trade update、exec match cache、fill marker cache 等均在内存中维护；重启后只能依赖 broker 轮询恢复，但轮询存在时延与覆盖盲区（尤其当 API 限速严格时）。证据：`_pending_updates`、`_exec_match_cache`、`_fill_marker_cache`、`_schedule_unmatched_retry()`（文件：`src/orders/service.py`）。fileciteturn83file0L1-L1 citeturn2search1  
  - **优先修复建议**：将关键“未匹配事件缓存”持久化到 Redis Stream/DB，并提供“事件重放→幂等入库”任务。
- **中风险：异常吞噬与告警缺口**。多处 `except Exception: pass` 或仅 debug 记录，可能在实盘发生 silent failure（例如未匹配重试失败、指标刷新失败）。证据：`_retry_unmatched_update()` 与多处 try/except 片段（文件：`src/orders/service.py`）。fileciteturn83file0L1-L1  

### 风控模块评估（基于仓库文档与测试说明）

由于连接器安全检查限制，`src/risk_service/service.py` 源码未能直接拉取；以下评估以仓库提供的风险服务 API/架构说明文档为准，并建议在本地环境补齐源码级审计（见“改进清单”）。fileciteturn69file0L1-L1  

文档描述 Risk 服务具备：规则治理（CRUD）、订单/仓位评估、事件发布到 `risk.alert` 与 `risk.metric`、以及订阅行情与仓位流进行状态缓存（`RiskStateStore`）。整体方向正确，且强调测试覆盖（risk monitor、state store、service api/integration 测试）。证据：`docs/risk_service/risk_service_api.md`。fileciteturn69file0L1-L1  

**高风险点**不在 Risk 服务本身，而在“系统集成”：若订单服务不强制调用 risk evaluate，Risk 的规则与事件将难以形成实盘准入门槛；这会导致“有风控服务但实盘绕过”的治理失效。fileciteturn69file0L1-L1 fileciteturn83file0L1-L1  

### 对账、状态恢复、部署与监控

- **服务自愈**：`tools/service_watchdog.py` 以 `/healthz` 为探针，支持 command 或 docker restart，首次健康前不计失败（避免冷启动抖动导致误重启），失败阈值、冷却、重启后验证均可配置；对多服务（api/account/orders/market_data/risk/strategy）编排较友好。证据：`DEFAULT_SERVICES`、`_await_startup_readiness()`、`_run_once()`（文件：`tools/service_watchdog.py`）。fileciteturn84file1L1-L1  
  - **中风险**：watchdog 以脚本重启为主，缺少与指标系统/告警系统集成（例如重启次数异常、健康检查延迟飙升）。建议接入 metrics（Prometheus/OpenTelemetry）并为重启事件告警。
- **Docker 与部署脚本**：`docker/README.md` 给出本地 compose、推送 GHCR 镜像、以及 public 目录一键运行流程，说明能够在“研发→部署”层面跑通。证据：`docker/README.md`。fileciteturn85file0L1-L1  
  - **仓库未提供/或未见明确说明**：生产级的 secret 管理（KMS/Vault）、CI/CD 流水线（安全扫描/依赖锁定）、以及灾备演练脚本。建议在“验收标准”中补齐。

## 技术层面代码审计

### 模块接口与依赖结构

基于关键文件的 import/调用关系，可归纳为如下依赖图（示意，偏“服务/领域模块”层面；其中 `src/ib/*` 以文档描述补齐）：fileciteturn86file0L1-L1 fileciteturn83file0L1-L1 fileciteturn80file0L1-L1 fileciteturn69file0L1-L1 fileciteturn84file1L1-L1 fileciteturn73file1L1-L1

```mermaid
flowchart LR
  subgraph Backtest["回测/回放脚本"]
    SIM["scripts/run/simulate_strategies.py\n(CandleReplayEngine)"]
  end

  subgraph Data["市场数据与存储"]
    MDAPI["src.common.market_data.api\n(MarketDataServiceClient)"]
    STORE["src/market_data/storage.py\n(HistoricalDataProvider/Indexer)"]
  end

  subgraph Exec["执行与订单"]
    ORD["src/orders/service.py\n(OrderExecutionService)"]
    IB["src/ib/*\n(IBAsyncClient + Supervisor)\n(文档推断)"]
    DB["src/database/*\n(session/repo)"]
    REDIS["src/redis_client/*\n(pubsub/manager)"]
  end

  subgraph Risk["风控"]
    RISKDOC["docs/risk_service/*\n(service/routes/state/subscribers)\n(部分源码受限)"]
  end

  subgraph Ops["运维与自愈"]
    WD["tools/service_watchdog.py"]
    DOCKER["docker/README.md + compose/scripts"]
  end

  SIM --> MDAPI
  SIM --> STORE
  ORD --> IB
  ORD --> DB
  ORD --> REDIS
  RISKDOC --> REDIS
  WD --> DOCKER
  WD --> Exec
```

**接口完整性与独立性判断**：

- `HistoricalDataProvider/LocalDataIndexer` 的接口相对独立（对外以“按 symbol/timeframe 的读写与可用性”为主），适合作为独立数据层库；但目前“复权/连续合约”缺失会导致上层策略/风控不得不自行处理，从而破坏分层。fileciteturn80file0L1-L1  
- `OrderExecutionService` 同时承担了“下单、对账、成交解析、指标聚合、发布事件”等多职责，功能强但耦合偏大；建议抽出“TradeUpdate 解析/匹配器”“Metrics 聚合器”“BrokerSync 对账器”三块，形成可独立单测与更清晰的失败域。fileciteturn83file0L1-L1  
- `simulate_strategies.py` 是脚本但几乎承担了回测引擎角色；建议将核心引擎下沉到 `src/backtest/*`，脚本仅做 CLI 与报告落盘。fileciteturn51file0L1-L1  

### 循环依赖、阻塞点、并发与幂等性

- **可能阻塞的同步接口**：Risk 的源文件未完全可见；但 IB 文档指出其通过 `asyncio.to_thread` 封装同步 IB API；若行情订阅或历史数据拉取并发较大，线程池饱和会放大延迟，需要统一的 rate limiter 与 backpressure 机制（尤其受 IB 10 req/s pacing 约束时）。fileciteturn73file1L1-L1 citeturn2search1  
- **幂等性**：订单服务在 fill 侧的幂等做得较好（execId/source_hash/duplicate insert 处理），但“提交订单”层面的幂等键（例如 client_order_id 与 command_id 的一致性约束）是否能覆盖所有重复提交场景，需要结合 routes 与 repository 约束进一步验收（仓库当前未在本报告范围内展开 routes/repo 细查）。fileciteturn83file0L1-L1  
- **并发一致性**：订单服务使用多个 asyncio lock 管理 `_pending_updates/_pending_order_updates/_ib_client`，总体可控，但异常吞噬会使并发 bug 难以定位；建议把关键异常转为结构化日志+指标并触发告警。fileciteturn83file0L1-L1  
- **循环依赖风险**：当前已见的关键文件中未出现明显“模块 A import B 且 B import A”的硬循环；但由于 `src/server`、`src/orders/routes`、`src/risk_service/*` 源码未全面展开，建议在 CI 中加入静态依赖扫描（如 `import-linter`）作为门禁。fileciteturn86file0L1-L1  

### 安全漏洞与配置风险点

- **API 限速与惩罚箱**：若未来接入 IB Client Portal API 或频繁调用成交/订单查询接口，必须在客户端层落地节流，避免 429 与 15 分钟惩罚箱风险。citeturn2search1  
- **错误码噪声过滤的合理性与风险**：IB 文档指出错误码 300 多出现在取消不存在订阅时；仓库 README 提到默认过滤该噪声错误有合理性，但仍建议把“被过滤的错误码计数”作为指标上报，以免误屏蔽真实问题。citeturn4search2 fileciteturn86file0L1-L1  
- **密钥管理**：Docker 文档提到会交互采集并写入 TWS 账号密码、Redis/MariaDB 密码等；仓库未提供“生产级 secret 管理与轮换”方案，属于上线阻断项。fileciteturn85file0L1-L1  

### 回测 vs 实盘漂移监控示意

下面给出一个可落地的“漂移监控”流程图：核心思想是把回测引擎输出的**期望成交/期望滑点/期望成本**与实盘真实成交做同口径聚合，并按 symbol×策略×时段持续监控偏差。

```mermaid
flowchart TD
  SIG["策略信号\n(signal_id, ts, side, qty)"] --> SIM["回测/影子撮合\n(FillModel)"]
  SIG --> LIVE["实盘下单\n(OrderExecutionService)"]

  SIM --> SIMF["期望成交\n(expected_fill_price, expected_slippage, expected_fee)"]
  LIVE --> REALF["真实成交\n(execId, fill_price, fee, latency)"]

  SIMF --> JOIN["按 signal_id / client_order_id / execId 对齐"]
  REALF --> JOIN

  JOIN --> DRIFT["漂移指标\nΔslippage, Δfee, fill_ratio, latency_p95"]
  DRIFT --> RULE["阈值规则\n(报警/降杠杆/熔断)"]
  RULE --> ACTION["动作\nrisk:global:halt 或策略降频/停机"]
```

## 改进清单与验收标准

下表给出可执行改进清单（按优先级），每项包含目标、实施步骤、验收标准与工时估算（粗略）。其中“工时”按单人投入估计，小=1–2天，中=3–7天，大=2周以上。

| 优先级 | 改进项 | 目标 | 实施步骤（概要） | 验收标准（可量化） | 工时 |
|---|---|---|---|---|---|
| P0 | 回测成交/成本模型统一 | 让回测指标能与实盘同口径对齐 | 抽象 `FillModel`；加入点差/滑点/手续费；订单类型差异；输出期望成交字段 | 回测 vs 实盘平均滑点误差≤20%；成本误差≤5%；同策略不同频率 Sharpe 口径一致 | 大 |
| P0 | 风控闭环打通（Orders→Risk） | 下单前强制风控评估与审计 | Orders submit 前调用 `/risk/evaluate/order`；持久化评估快照；拒单原因标准化 | 100% 订单具备 risk_eval_snapshot；关键规则命中率 100%；绕过风控=0 | 中 |
| P0 | 未匹配事件持久化与重放 | 重启后状态可恢复且可审计 | 将 `_pending_updates` 等迁移到 Redis Stream/DB；实现重放任务；复用 fill 幂等 | 重启后 5 分钟内恢复一致；重复重放不改变 PnL；不一致率≤0.05% | 大 |
| P1 | 日历/时段服务化 | 保证期货/美股时段与假日可更新 | 引入权威日历（可缓存）；统一 `SessionCalendar`；回测/实盘共用 | 任意日期的“是否可交易”可解释；假日前 2 周更新不需改代码；回测/实盘一致 | 中 |
| P1 | 指标与告警体系 | 让关键失败可被发现与定位 | 增加 metrics（下单成功率、429、对账差异、watchdog 重启数）；告警路由 | 关键告警 1 分钟触达；指标覆盖≥90%；演练通过 | 中 |
| P1 | 美股复权与期货连续合约 | 消除数据定义漂移 | 增加 adjustment/roll 数据集；MarketData 输出 raw/adj/cont；策略声明依赖 | 策略配置强制声明数据类型；cont 合约回测与实盘标的映射一致 | 大 |
| P2 | 代码结构重构（订单服务解耦） | 降低耦合、提高可测性 | 拆分 matcher/metrics/sync 子组件；依赖注入；补齐单测 | 单测覆盖关键分支；模块依赖下降；故障定位时间下降 | 中 |
| P2 | Secret 管理与安全门禁 | 防止泄漏与提升合规 | 接入 Vault/KMS；CI secret scan；最小权限与轮换流程 | 明文密钥=0；可一键轮换；安全扫描门禁通过 | 中 |

**标注为“仓库未提供”的信息与补充建议**：

- 实盘成交/委托的样例日志与可复现回放数据：建议增加“脱敏的实盘样例数据集（orders/fills/quotes）”用于漂移监控与回测对齐验收。
- 统一的 metrics/tracing（Prometheus/OpenTelemetry）落地方案：建议补充 `docker-compose` 中的监控栈与服务指标导出。
- 美股复权、期货连续合约与 roll 规则的实现：建议以独立模块落地，并写入设计文档与验收用例（否则系统应明确“不支持复权/连续合约”并限制策略使用范围）。