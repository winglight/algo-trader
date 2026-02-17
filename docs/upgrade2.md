# winglight/algo-trader 交易系统审计报告

## 执行摘要

本报告基于 GitHub 仓库（仅限 winglight/algo-trader，审阅以仓库中多文件同一提交版本为准）对“可用于美股与指数期货（以 entity["company","Interactive Brokers","brokerage and api"] 为主要执行/行情依赖）”的交易系统进行方法论构建、逐模块评估与技术审计。仓库提供了较完整的“服务化交易栈”雏形：包含行情缓存与回补（Parquet 本地落盘）、订单服务（含对 IB 回调/轮询的对账与恢复逻辑）、风险服务（通过 Redis/REST 与订单与行情服务协作）、以及运维层 watchdog（健康检查+自动重启）。这使其在“工程骨架与可运营性”方面优于多数单脚本交易项目（例如提供 `tools/service_watchdog.py` 的跨服务健康检测与重启机制、以及 `scripts/run/simulate_strategies.py` 的回放模拟与报告输出）。  

但若以“可在美股+指数期货生产实盘长期运行”为验收目标，当前主要短板集中在三类：  
一是**回测—实盘一致性与成本建模不足**：回放引擎虽实现了止损/止盈触发与跳空处理，但仍缺少手续费/交易所费用、滑点/冲击成本、撮合/部分成交规则与订单类型差异的系统化建模，易导致回测收益显著高估（`scripts/run/simulate_strategies.py`）。  
二是**数据层针对美股公司行为与期货展期的体系缺口**：本地缓存与回补机制较完善，但对美股复权、成分股变更、幸存者偏差；对指数期货连续合约、换月规则/参考合约选择等关键问题，仓库尚未形成可验证的“数据—研究—实盘一致”流水线（`src/market_data/storage.py`、`scripts/data/run_backfill.py`、`scripts/run/simulate_strategies.py`）。  
三是**跨服务幂等性、状态恢复与“静默失败”风险**：多处“兜底返回空结果/吞异常”设计更偏向 UI 可用性而非交易安全，可能在数据缺失、IB 断线、缓存索引失效时形成“无告警的误交易/不交易”（例如行情路由 fallback 逻辑对上游异常的处理）。  

结论上：该仓库可视作一个“可运行的交易平台雏形”，适合继续工程化打磨；但若要支撑生产级美股/指数期货实盘，需要将“评估方法—门槛—监控—对账—幂等—成本模型—数据治理”前移为第一优先级，并以量化验收标准驱动补齐。

## 评估方法体系

图片中的流程（定义策略与回测→实现执行→部署监控→优化迭代→生成报告）更像“研发路线图”，但缺少**可量化的门槛、检测方法与验收标准**。以下给出一套可直接落地的评估方法，并针对美股与指数期货（CME 系）给出建议阈值。阈值并非“行业统一标准”，而是可作为 P0/P1 验收基线；更严格的阈值应随策略频率与资金规模调整。

| 评估维度 | 可量化指标 | 检测方法 | 阈值/验收标准（建议基线） | 优先级 |
|---|---|---|---|---|
| 数据完整性与一致性 | 缺失率、重复率、时间戳单调性、时区一致性 | 逐品种逐周期统计 bar 计数；抽样校验时区；断点扫描 | 缺失率 ≤0.1%；重复率=0；timestamp 单调递增；统一 UTC 存储与转换 | P0 |
| 行情回补与缓存 | 回补成功率、IB pacing 触发次数、回补延迟 | 回补任务日志+指标；按区间比对目标 bar 数 | 回补成功率 ≥99%；pacing 违规=0（用节流与批处理保证） | P0 |
| 回测撮合与成本模型 | 成交价偏差、滑点分布、手续费覆盖率 | 对比 L1/成交价统计；引入可配置 cost model | 必须支持：佣金/合约费、最小 tick、点值；滑点模型可配置且默认保守 | P0 |
| 策略稳健性 | 参数稳定区间、样本外表现、过拟合概率 | Walk-forward；CSCV/PBO；多市场 regime | 样本外 Sharpe 不低于样本内的 50%；PBO 低于预设上限（如 <0.2） | P1 |
| 回测—实盘漂移 | 订单填报差异、滑点漂移、信号延迟、PnL 偏差 | 实盘与仿真并行记录；按交易/日聚合 | 单笔成交价漂移：股 ≤0.5bp、期货 ≤1–2 ticks；日 PnL 漂移 ≤10%（按策略类型调） | P0 |
| 执行可靠性 | 订单拒单率、断线恢复时间、重复下单率 | 从 broker 回报与内部事件流统计 | 拒单率 <0.1%；断线恢复 ≤60s（含重订阅）；重复下单=0（幂等） | P0 |
| 风控覆盖 | 最大仓位、日内最大亏损、单笔最大亏损、交易冻结 | 风控规则单测+回放注入；生产演练 | 必须具备：全局 kill-switch、品种/账户限额、日亏损停机；触发后可审计 | P0 |
| 对账与状态恢复 | 订单/成交对账覆盖率、重启后状态一致性 | 与 broker open orders/executions 对齐；重启演练 | 对账覆盖率 ≥99.9%；重启恢复后仓位/挂单一致 | P0 |
| 可观测性 | 日志结构化、链路追踪、指标与告警完备 | 日志字段审计；仪表盘；告警演练 | P0 服务必须暴露核心指标：数据延迟、下单延迟、拒单、漂移；告警可操作 | P0 |
| 安全与密钥 | 密钥明文存储、权限隔离、审计 | 扫描 env/脚本；最小权限策略 | 禁止在仓库/镜像中存明文；运行期注入；分环境隔离 | P0 |
| 部署与变更管理 | 回滚能力、配置一致性、灰度 | Docker/Compose/脚本评估 | 必须支持：版本化镜像、回滚、配置校验、启动顺序与健康门控 | P1 |
| 测试与回归 | 单元/集成覆盖、回测回归、仿真回归 | CI 运行；固定数据集回归 | 关键路径（数据→信号→下单→对账）需集成测试；回归基准固定 | P1 |

关于“过拟合”度量：学术与业界常用 PBO/Deflated Sharpe 等方法来纠正选择偏差与过拟合风险，尤其适合多策略/多参数搜索场景。citeturn1search1turn1search3  

关于 IB 约束：历史数据与连接稳定性必须作为工程前提处理。例如 IB 官方明确了连接状态消息 1100/1101/1102 的含义与“数据订阅可能丢失需重订阅”的要求；并指出例行重置期间不建议操作。citeturn0search0turn0search1 历史数据还存在 pacing 规则（如 15 秒内相同请求、2 秒内同合约多次请求、10 分钟超过 60 次等）与并发上限。citeturn0search2turn0search48  

## 仓库逐模块评估

### SWOT 总览

优势：仓库采用服务化拆分，并在多个关键点体现了生产意识：  
其一，行情落盘与索引机制较完整，`src/market_data/storage.py` 提供 Parquet 写入、按月合并、索引扫描与可用性查询（`HistoricalDataProvider`、`LocalDataIndexer`）。  
其二，回测回放脚本 `scripts/run/simulate_strategies.py` 不仅回放，还包含：数据可用性检查、可选自动回补、策略参数从数据库加载、以及报告 JSON/JS 输出与 manifest 更新，具备“研究闭环”的雏形。  
其三，IB 连接层 `src/ib/client.py` 具备自动重连、心跳、错误码触发重连、重订阅任务注册等，较贴近 IB 运行现实。  
其四，运维层 `tools/service_watchdog.py`/`tools/strategy_watchdog.py` 提供健康检查、重启、冷却窗口、以及策略行情流停滞探测与 resync。  

劣势：  
回测撮合与成本模型仍偏简化；数据治理（美股复权、指数期货连续合约/换月）缺乏体系化实现；跨服务一致性与“静默失败”风险较高（多处返回空、吞异常逻辑会掩盖严重问题）；安全方面存在把 TWS/Redis/DB 密码写入 `.env`/脚本的操作路径，需系统化改造（`docker/README.md` 描述了在脚本中采集并写入凭据）。  

机会：  
将现有“服务骨架”升级为“事件驱动+可审计”的交易平台（订单事件溯源、对账、漂移监控、风险可验证）；把研究侧（simulate）与实盘侧（orders/risk/market_data）统一为同一套成本/撮合/风控参数体系。  

威胁：  
对 IB 依赖带来的连接/重置与 pacing 约束是结构性风险：断线期间订单/成交回报可能延迟、市场数据订阅丢失需要重订阅。citeturn0search0turn0search2 若缺乏集中式限流与对账补偿，容易出现“回测与实盘漂移扩大、对账不一致、策略误判”。  

### 数据层与行情回补风险

高风险：指数期货数据的“连续合约/换月一致性”未形成可验收实现。  
证据与分析：  
`script/data/run_backfill.py` 对指数期货根符号（ES/MES/NQ/MNQ 等）提供了特殊分片逻辑与合约选择辅助（`_INDEX_FUTURE_ROOTS`、`iter_future_chunk_ranges`、合约候选 `_build_contract_qualification_candidates` 的调用），并能通过 `--ib-*` 参数调整合约字段（exchange/localSymbol/tradingClass/expiry）来提升成功率（`run_backfill` 中对 contract qualify 与 retry 的实现）。但这更像“回补工具”，而非“研究/实盘统一的合约主数据体系”。在需要跨多年回测或自动换月实盘时，如果策略只使用根符号（如 `--symbol ES`），则必须明确：每一根 K 线对应哪个具体合约月、何时 roll、价格是否拼接与回溯调整；仓库当前未看到一个可审计的“连续合约生成器/换月规则引擎”（可视为**仓库未提供**）。  

中风险：本地 Parquet 缓存的合并/覆盖策略可能导致“读失败即覆盖”的数据丢失。  
证据与分析：`src/market_data/storage.py` 的 `HistoricalDataProvider.cache_bars()` 在合并月文件时，会尝试读取既有数据并 merge；但若读取失败会记录 debug 并继续写入（覆盖/替换）路径，这在 schema 演进或文件损坏时可能造成“用新批次覆盖旧批次”。该策略对工程健壮性友好（不中断），但对研究数据是风险点：可能悄然丢失早期数据，且仅 debug 级日志不易被发现。建议将这类事件升级为告警指标（见改进清单）。  

中风险：行情 API 对上游异常多采用“返回空集合”而非显式失败，容易形成静默缺数。  
证据与分析：`src/market_data/routes/market.py` 的 `_fetch_ib_bars()` 在超时或 `MarketDataServiceError/IBError` 时进入退避，并多处返回 `[]`；注释明确指出“fallback best-effort，不应对客户端返回 503，以免 UI 被阻塞”，因此返回空可以保持请求成功。该设计对前端体验友好，但对交易研究/仿真意味着：缺数可能被“当成没有行情”，导致策略信号改变、回测结果偏差，且不一定触发失败流程。  

### 回测层风险

高风险：回测未包含系统化交易成本（佣金/费用/滑点/部分成交）模型，回测—实盘一致性基线不足。  
证据与分析：`scripts/run/simulate_strategies.py` 的 `CandleReplayEngine` 已实现若干接近实盘的细节：  
- 入场执行价默认取 candle close，允许 `metadata.entry_price_hint` 并夹在 high/low 内（`_resolve_execution_price()`）；  
- 止损/止盈在条内触发，并用 open 价格处理跳空（例如多头止损填价 `min(SL, Open)`，随后 clamp 到 [low, high]，`_check_exit()`）；  
- `single_trade_max_loss`、`daily_max_loss`、`max_position`、`forbid_pyramiding`、以及“周末/假期前强平并停止交易”的风控/交易门控（`_is_trading_blocked_at()`、`_should_force_close_*()` 与 `_check_offday_exit()`）。  
这些机制对“bar 级回放”而言相对完整，但仍缺少：手续费（至少需要支持 IB 股票/期货按股/按张费用）、交易所费用与监管费、以及滑点与点差影响。IB 的费用结构本身差异较大（股票/期货按股/按合约、不同定价计划），且期货按张费用的量级对短周期策略影响显著。citeturn2search0turn2search2 在没有成本模型时，回测收益与回撤往往乐观，后续优化极易过拟合。  

中风险：回测统计口径偏“单笔 pnl 序列 Sharpe”，未做年化、无风险利率、非正态与多重检验修正。  
证据与分析：`_calculate_sharpe_ratio()` 直接对 trade pnl 序列计算均值/样本方差并求比值，缺少收益频率归一与分布修正。若在多策略/多参数选择场景中使用该指标做选择，容易落入选择偏差与过拟合陷阱；学术界提出如 Deflated Sharpe Ratio、PBO/CSCV 等用于纠偏。citeturn1search1turn1search3  

中风险：回放时间轴把多周期 candle 合并排序后逐条驱动策略，可能引入“多周期顺序与对齐”差异。  
证据与分析：`CandleReplayEngine._build_timeline()` 将不同 interval 的 candle 放入同一 `timeline`，按 `(start_time, spec.seconds)` 排序。这意味着同一 start_time 下会先处理更小周期（秒数更小）再处理大周期；这是一种合理选择，但必须与实盘策略的事件顺序一致（例如实盘是否先收到 1m 后收到 5m 聚合）。仓库未看到一个统一的“事件时间戳与聚合完成时刻模型”，因此需要通过“回测—实盘并行回放”验证该顺序是否产生偏差（见漂移监控图）。  

### 执行/订单模块风险

中高风险：IB 断线/重置导致数据订阅丢失、回报延迟，若缺乏统一重订阅与对账补偿，会引发状态不一致。  
证据与分析：IB 官方指出 1100/1101/1102 等连接状态消息的语义，尤其 1101 代表“已恢复但数据丢失，需要重新提交市场数据请求”。citeturn0search0turn0search1  
仓库中 `src/ib/client.py` 已实现：  
- errorEvent 中对 1100/1102 触发 `_schedule_reconnect()`；  
- keepalive ping loop；  
- `add_resub_task()` 注册重订阅任务并在重连后执行。  
这说明作者意识到问题，但仍需确认：**订单服务、行情服务、策略服务**是否都在重连后注册了完整的重订阅任务集（否则可能出现“行情恢复但策略没收到”）。此外，订单/成交的最终一致性必须依赖 broker 的 open orders/executions 拉取对账；仓库中 IB 客户端提供 `request_open_orders()` 与 `request_executions()`，但对账任务是否覆盖所有失败场景，需要结合 `src/orders/service.py` 的落地实现进行验收演练。  

中风险：订单提交等待窗口固定，可能出现“同步返回时未完成最终状态”，依赖异步回调补齐。  
证据与分析：`IBAsyncClient._place_order_async()` 等待 trade 完成的循环有一个固定 deadline（约 20s），之后返回 `OrderResult`。这在高波动或复杂订单下可能并不足以得到最终 `Filled`/`Cancelled` 状态，需要订单服务在后台继续根据事件更新/轮询对账。若订单服务没有把“同步返回”与“最终状态”分离建模，可能导致上层策略误判（例如认为已成交、或认为失败但后来成交）。  

### 风控、对账/状态恢复、部署/监控风险

高风险：缺少“强一致、可审计”的对账闭环验收用例。  
证据与分析：仓库提供了风险与订单服务，但从仓库层面尚未看到一个明确的“broker 对账→内部头寸→策略状态→复盘报告”的统一审计入口（可视为**仓库未提供**一个完整的对账 runbook 与验收脚本）。生产级系统必须将对账从“后台任务”上升为“每日/每次重启必跑的验收步骤”，并将不一致作为 P0 告警。  

中风险：watchdog 能重启服务，但缺少与交易关键指标的联动告警（漂移、缺数、拒单等）。  
证据与分析：`tools/service_watchdog.py` 通过 `/healthz` 轮询并在累计失败后执行重启命令或 docker restart，带有冷却与启动门控；并可运行策略订阅的停滞探测（`strategy stream probe`）。`tools/strategy_watchdog.py` 则能检测 DOM/bar stream 的“最后更新时间”超过阈值后触发 resync，必要时重启策略服务。  
这些解决“服务挂了/行情流停滞”的问题，但不覆盖“服务还活着但交易质量变差”的问题，例如：回测—实盘漂移扩大、缺数但未触发健康失败、或成本上升导致策略失效。建议补齐指标采集与告警联动。  

高风险：密钥与凭据注入路径偏脚本化，需升级为 secrets 管理。  
证据与分析：`docker/README.md` 描述了运行脚本会采集 TWS 用户名/密码、VNC 密码、Redis 与 MariaDB 密码并写入 `.env`/配置后启动容器。这种方式在个人环境可行，但在团队/生产环境需要最小权限、轮换、审计与避免落盘明文。  

## 技术审计与架构问题清单

### 模块依赖与边界

服务级依赖可概括如下（按仓库提供的服务拆分与脚本默认端口推断）：

```mermaid
flowchart TD
  Strategy[strategy service] -->|REST:下单/查询| Orders[orders service]
  Risk[risk service] -->|REST:下单/风控动作| Orders
  Strategy -->|REST:订阅管理/查询| Market[market_data service]
  Risk -->|REST:订阅管理/查询| Market

  Market -->|IB API| IBGW[IB Gateway/TWS]
  Orders -->|IB API| IBGW
  Account[account service] -->|IB API| IBGW

  Market -->|PubSub:bar/ticker/dom| Redis[(Redis)]
  Orders -->|PubSub:status/fills| Redis
  Account -->|PubSub:positions| Redis
  Risk -->|PubSub:alerts/metrics| Redis
  Strategy -->|subscribe streams| Redis

  DB[(MariaDB)] <-->|策略配置/订单/风险规则等| Market
  DB <-->|策略配置| Strategy
  DB <-->|订单状态/对账| Orders
  DB <-->|风险规则| Risk
```

代码级（模块内）依赖的一个显著特点是：回放脚本 `scripts/run/simulate_strategies.py` 并非“纯研究层”，而是直接依赖市场数据服务客户端、历史数据缓存、策略仓库（数据库）、并复用多个实盘策略类。这能提升一致性，但也带来耦合：研究侧对服务侧的接口稳定性要求更高，并需要明确“回放用的数据源/撮合/成本模型与实盘一致”。  

### 关键问题与修复建议

问题一：回放撮合模型缺少成本与更细颗粒的成交机制（高，工作量：中）。  
证据：`CandleReplayEngine` 以 bar close/stop/take 为核心，对手续费/滑点未建模，且订单类型抽象为“BUY/SELL + quantity + metadata”，不区分限价/市价/止损单的细粒度撮合。  
建议：  
- 引入统一 `ExecutionModel`（成本+滑点+撮合）接口，回测与仿真共用；默认实现采用保守参数：期货至少 1 tick 滑点、股票按点差的一定比例滑点。  
- 成本参数来自配置（按品种/交易所），并参考 IB 官方费用表作为基线。citeturn2search0turn2search2  
示例改动（重构思路）：将 `_resolve_execution_price()` 与 `_check_exit()` 中的填价逻辑抽离到 `execution_model.fill_entry(...) / fill_exit(...)`，并在回放输出中记录“理论价/成交价/滑点/费用”。

问题二：IB 历史数据 pacing 与连接事件需“集中式限流+可观测”而非分散 backoff（高，工作量：中）。  
证据：IB 明确 pacing 规则与并发限制。citeturn0search2turn0search48 仓库中 backoff/重试逻辑分布在路由与脚本层（例如 market 路由的全局 backoff 变量、回补脚本的 request_pause）。  
建议：  
- 在 market_data service 内实现集中式 rate limiter（可用 Redis 令牌桶），所有历史请求通过 limiter；把 pacing 违规计数暴露为指标并告警。  
- 对 1101“数据丢失需重订阅”的事件，建立统一 resubscribe registry，确保所有订阅都可重放。citeturn0search0turn0search1  

问题三：静默失败路径需“分层错误语义”与“交易安全优先”（高，工作量：小/中）。  
证据：行情路由在多处异常时返回空数组以保持成功响应；存储层读失败可能覆盖旧数据；脚本层也存在广义 `except Exception` 路径。  
建议：  
- 把“UI 可用性”与“研究/交易正确性”分开：为研究/回测端提供 `strict=true` 查询模式，缺数即 4xx/5xx 并携带 reason；同时保留 UI 友好的 best-effort 端点。  
- 统一错误码与 reason（如 dataset_missing/index_out_of_date/window_empty），并将这些 reason 作为指标维度。  

问题四：回测选择偏差与过拟合控制缺失（中高，工作量：中）。  
证据：当前回测输出包含基本收益曲线与 Sharpe/回撤等，但缺少 PBO/Deflated Sharpe 等“多重试验修正”。  
建议：把 PBO/CSCV、Deflated Sharpe Ratio 或至少 walk-forward 固化为 pipeline 的必跑步骤。citeturn1search1turn1search3  

问题五：密钥注入与配置隔离需升级（高，工作量：中）。  
证据：docker 运行文档描述通过脚本写入 `.env` 与 service env 并注入容器。  
建议：迁移到 Docker secrets/KMS/Vault（任选其一），实现：不落盘明文、按服务最小权限、分环境隔离、轮换与审计。  

### 循环依赖、阻塞与幂等性关注点

- 同步阻塞：`src/ib/client.py` 使用单线程 `ThreadPoolExecutor(max_workers=1)` 承载同步调用，能避免线程安全问题但会把高并发请求串行化，可能在高频策略或多品种订阅下成为瓶颈。建议对“高频调用”分类：行情订阅走事件流，订单/对账走低频队列，并用指标监控 executor 排队延迟。  
- 幂等性：跨服务（strategy→orders→IB）需要端到端幂等键（client_order_id）与去重存储。IB 本身存在连接恢复与回报延迟场景，官方也强调重置期间订单管理可能中断且回报会延迟。citeturn0search0 建议以“事件溯源日志（append-only）+去重键”方式固化幂等。  
- 监控缺口：watchdog 主要以健康端点与“流停滞”作为触发。应补齐“交易质量指标”：缺数率、延迟、拒单、漂移等。  

## 可执行改进清单

下表按“先保命、再提质、后提效”排序，给出目标、步骤、验收标准与粗略工时（以单人投入估算，实际需按团队与现状调整）。

| 优先级 | 改进项 | 目标 | 实施步骤（概要） | 验收标准 | 估算工时 |
|---|---|---|---|---|---|
| P0 | 回测—实盘成本与漂移基线 | 让回测结果可被实盘解释 | 抽象 cost/execution model；引入佣金/滑点/点值；实盘记录成交与预期对齐 | 单笔漂移阈值可配置并告警；回测与实盘统计口径一致 | 中（3–6 人日） |
| P0 | 端到端幂等与对账闭环 | 防重复下单、重启可恢复 | 统一 client_order_id；订单事件落库（append-only）；启动必跑 open orders/executions 对账 | 重启演练：仓位/挂单一致；重复下单=0 | 大（7–15 人日） |
| P0 | IB 连接事件与重订阅一体化 | 解决 1100/1101/1102、重置与订阅丢失 | 服务级 resub registry；集中式 rate limiter；pacing 指标化 | 断线/重置演练：订阅恢复；pacing 违规=0 | 中（4–8 人日） |
| P0 | 严格数据模式与缺数告警 | 防“静默缺数”影响交易 | 增加 strict 查询；缺数 reason 上报；存储读失败升为告警 | 缺数/索引失效必告警；研究/回测 strict 下缺数即失败 | 小（2–4 人日） |
| P1 | 指数期货连续合约与换月规则 | 支撑跨月/跨年研究与实盘一致 | 建立合约主数据表；定义 roll 规则；生成连续序列并可追溯 | 回测时每根 bar 可追溯到合约；换月规则有单测 | 大（10–20 人日） |
| P1 | 美股复权与公司行为处理 | 降低幸存者/复权偏差 | 引入 corporate actions 数据源；构建复权价/分红处理流程 | 同策略在复权/未复权结果可解释；复权流水线可复现 | 大（10–20 人日） |
| P1 | 过拟合控制与研究 pipeline | 减少策略选择偏差 | 加入 PBO/Deflated Sharpe 或 WF；固定基准数据集回归 | 多参数搜索必须输出 PBO/修正 Sharpe；不过阈值不允许上线 | 中（5–10 人日） |
| P2 | 观测体系升级 | 从“活着”升级到“好用且安全” | 指标：缺数、延迟、拒单、漂移、对账差异；仪表盘+告警 | 告警可联动（暂停交易/降级）；运维手册完善 | 中（5–10 人日） |
| P2 | Secrets 与配置治理 | 降低凭据泄露与误配风险 | 迁移 secrets；配置校验与分环境；镜像版本化回滚 | 无明文落盘；配置变更可审计；可回滚 | 中（4–8 人日） |

## 回测与实盘漂移监控示意图

```mermaid
flowchart LR
  A[Market Data\n(实盘与回放同源)] --> B[Signal Engine\n(策略信号)]
  B --> C[Expected Execution\n(仿真撮合+成本模型)]
  B --> D[Live Orders\n(orders service -> broker)]
  D --> E[Broker Fills\n(成交/撤单/拒单)]
  C --> F[Drift Metrics\nprice/slippage/latency/pnl]
  E --> F
  F --> G[Alerts & Actions\n告警/降级/暂停/复盘]
  F --> H[(Metrics Store)]
  H --> I[Dashboard\n日/周/月报]
```

该监控的关键在于：**同一笔交易必须能够关联“信号时刻→期望成交→实际成交→最终对账”**，并把差异（漂移）作为上线与迭代的硬门槛，而非事后解释。

