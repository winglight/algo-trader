# Algo-trader 审计服务、PairMnqNvda、News LLM Trade 与回测体系重构方案与修改计划

## 当前代码状态与问题定位结论

从现有代码结构看，系统已经具备“把交易链路关键状态做成可观测数据”的一部分基础能力，但这些能力分散在多个模块里，尚未形成统一的“漏斗（funnel）分析”与“可操作的审计闭环”。其中最关键的现状是：策略服务内部已经实现了**订阅编排（subscription coordinator）+ 运行时遥测（runtime telemetry）+ 周期性快照发布（pubsub snapshot）**的一套机制，并且快照结构已包含“一个策略对应多个订阅目标（primary/secondary）”的表达能力，这为“多 symbol 订阅状态展示”和“审计漏斗的阶段统计”提供了非常直接的技术抓手。fileciteturn83file17L1-L1

与此同时，`pair_trading` 策略模板已存在（可作为 PairMnqNvda 的基础实现载体），它内部有相对完整的阶段过程与运行过程记录逻辑（例如对行情事件的处理、价差计算、信号判定等），但当前你遇到的“页面无法同时展示两个 symbol 的订阅状态”“看似订阅了，但长期不出信号/订单”更像是**订阅状态在前端展示层被截断/未消费 targets 列表**，以及**策略对行情事件 symbol 的归一化不一致导致事件被忽略**（尤其是期货根符号 vs 合约符号、`FUT:` 前缀等）。fileciteturn72file0L1-L1

在 News LLM Trade 方向，News Service 已经有明确的“来源（source）”概念与 ingestion 框架：`NewsIngestor` 会根据配置启用的 sources 把抓取到的原始新闻标准化后写入仓库。问题在于：当前 `SourceSettings` 只包含 `name/interval/enabled`，不足以表达 IB 新闻源（provider code、conId 解析、symbol mapping）与网页爬取源（list/detail 二级爬取、解析规则、浏览器模式等）的复杂配置。因此“IB 总返回空”很可能不是 LLM 环节，而是**新闻源采集层缺少可观测与可配置的采集器能力**，导致你无法定位到底是 provider、symbol、合约、接口参数还是回源时效性的问题。fileciteturn98file0L1-L1 fileciteturn99file0L1-L1

关于回测，系统当前已经大规模依赖“服务发现 + 统一的 REST 客户端/订阅引导器（bootstrapper）”这类模式，因此你提出的“通过一个 backtest 服务实现策略所需的 account/order/market-data 三类接口，并让策略服务保持可复用”在架构上是可行的；关键是要做到：**接口同形、数据隔离、回测执行可控（时钟/进度）、结果可复现**。策略服务内部对 market-data 依赖以 `MarketDataServiceClient + MarketDataSubscriptionBootstrapper` 为主，并有订阅健康与快照发布机制，回测服务只要模拟这些接口与消息通道，就能把策略服务“骗”成以为自己在跑实时。fileciteturn83file17L1-L1

## 审计服务方案与改造计划

### 目标与总体架构

你提出的新“审计服务（audit-service）”要同时完成两件事：

- **数据采集（稳定优先）**：采集来自日志、接口调用、订阅状态、策略/风控/订单关键事件、参数变更等信息；
- **统计分析（洞察优先）**：把采集到的关键事件抽象为“交易漏斗”，按时间窗口聚合统计、异常检测与预警、绩效归因与改进建议。

为了满足“采集稳定性最高、且尽量避免影响交易主流程”，建议按你期望把采集放到看门狗（watchdog）侧，并让审计服务专注于**接收、存储、聚合、展示、AI 解读**。同时，考虑系统已有大量结构化事件与数据表（orders、risk_rules、strategies、news_trade_signal、news_trade_execution 等），审计模块应以“**少量核心事件入库 + 关键表引用**”为原则，而非把所有日志全文入库。fileciteturn79file10L1-L1

建议形成三层：

- **Watchdog Collector（采集层）**：定时拉取接口 + 订阅 pubsub/redis channel（如 strategy.market_data）+ 解析关键日志（可选），将“审计事件”写入 audit-service；
- **Audit Service（分析层）**：提供事件接收 API、数据模型、聚合统计、告警与工单、AI 分析能力；
- **Audit UI（展示层）**：嵌入主前端（PnL 按钮右侧增加入口），展示漏斗、异常列表、时间序列统计、以及“一键发给 AI”。

### 漏斗模型与埋点事件设计

把“基础稳定性→数据→策略→风控→订单→绩效”规范化成漏斗阶段（stage），每个 stage 产生可计数的事件（event）。建议 stage 结构如下（示例）：

- **infra**：容器健康、重启次数、服务发现可用性、依赖（DB/Redis）连通；
- **broker_connectivity**：account/order/market-data 是否连接到 IB gateway（以及连接质量指标）；
- **market_data_pipeline**：订阅请求→订阅成功→推送开始→策略侧接收→数据新鲜度（staleness）；
- **strategy_pipeline**：策略 runtime 在线→收到数据→形成 signal（entry/exit）；
- **risk_pipeline**：信号通过/被拦截（原因分类）→ exit engine 触发/未触发；
- **order_pipeline**：订单创建→提交→接受→成交（部分/全部）→失败/拒单（原因分类）；
- **performance**：策略/组合收益、胜率、回撤、RR 分布、滑点、持仓时长分布等。

事件字段建议统一为（JSON + 规范字段）：

- `event_id`、`ts`（UTC）、`stage`、`event_type`、`severity`
- `service`（market-data/strategy-service/orders-service/risk-service/account-service/news-service/watchdog）
- `strategy_id/strategy_name`（可选）
- `symbols`（数组）
- `correlation_id`（用于从订阅→信号→订单串联）
- `payload`（结构化细节，如订阅返回、错误栈摘要、risk 拦截原因、order_id 等）

其中“订单与成交”不必重复存储细节：可以用 `orders`、`order_fills` 表作为事实来源，审计事件只存“关键状态跃迁”与“异常原因索引”，并保存外键引用（例如 `order_id`）。现有 MariaDB 初始化脚本已经包含 orders、order_fills、risk_rules、strategies、news_trade_* 等表结构，可直接复用并扩展 audit 相关表。fileciteturn79file10L1-L1

### 审计服务后端实现计划

建议新增一个独立服务目录，例如 `src/audit_service/`（或与现有 service 风格一致命名），采用 FastAPI（与 news_service 一致）并接入 MariaDB 与 Redis（可选）。News Service 采用 FastAPI router 聚合的模式可复用。fileciteturn90file3L1-L1

后端模块建议包含：

- `src/audit_service/api.py`：FastAPI router，暴露 `/audit/events`、`/audit/overview`、`/audit/funnel`、`/audit/issues`、`/audit/ai/analyze` 等；
- `src/audit_service/models.py`：SQLAlchemy/ORM 模型（audit_events、audit_daily_metrics、audit_issues、audit_ai_reports、audit_config_changes）；
- `src/audit_service/repository.py`：查询与聚合（按天/按策略/按 symbol/按阶段）；
- `src/audit_service/analysis.py`：漏斗计算、异常规则（例如：订阅成功但 5 分钟内无 push、push 有但策略无 receive、signal 有但没有 order、order 有但 fill 为 0 等）；
- `src/audit_service/ai.py`：调用现有统一 LLM 模块 `src/llm/service.py`，新增 audit 专用 prompt 模板（module 例如 `ops_audit` / `audit_review`），并把聚合后的统计数据与关键样本（错误摘要、代表性事件）打包发送到 AI。现有 LLM 模块已支持“模板存储在 config 表 + 文件兜底 + 请求日志落盘”。fileciteturn79file9L1-L1

数据库变更（建议追加到 `data/mariadb_init.sql`，再同步到 `public/mariadb_init.sql`，或单独 migration）：

- `audit_events`：核心事件表（只存关键事件）
- `audit_rollups_daily`：按天按策略/阶段聚合的统计表（可由定时任务生成）
- `audit_issues`：异常/工单表（可标记已处理、备注、关联事件）
- `audit_ai_reports`：AI 解读结果（时间段、prompt_id、输入摘要、输出、建议分类）
- `audit_config_changes`：策略参数、风控参数、退出方式配置的变更记录（watchdog 负责检测 diff 上报）

### Watchdog 采集层实现计划与定时策略

采集侧（watchdog）要做两类动作：

- **拉取类（polling）**：调用各服务健康与状态接口、数据库查询、策略 runtime 接口；
- **订阅类（streaming）**：订阅 redis/pubsub channel（例如策略服务发布的 `strategy.market_data` 快照），将关键信息转成审计事件。

策略服务已经会周期性发布 market-data snapshot（包含 subscriptions、strategies targets、health、telemetry 等），因此 watchdog 最优先应直接消费这个快照做“市场数据订阅/推送/接收是否正常”的准实时判断，而不是只看容器是否 alive。fileciteturn83file17L1-L1

定时策略按你要求实现成参数化：

- 初期：每天 **07:00 / 19:00（UTC+8）** 各跑一次“全链路审计任务（audit run）”
- 稳定后：切换为每周一次（例如周日 19:00 UTC+8），并保留“手动触发”能力

实现方式建议：

- watchdog 内置 scheduler（如 APScheduler）或容器内 cron；
- 用环境变量控制：`AUDIT_RUN_MODE=daily|weekly`、`AUDIT_RUN_TZ=Asia/Shanghai`、`AUDIT_RUN_TIMES=07:00,19:00`；
- 每次 run 生成一个 `audit_run_id`，写入 audit_events 作为关联键，并产出聚合结果与 issues。

### 审计前端页面与交互设计

前端入口：在主前端顶部导航栏，**PnL 按钮右侧增加 “Audit”**，进入审计页面（单页面路由）。你要求“页面仍放在主程序前端”，因此不建议单独建前端工程。NewsDashboard（模型/新闻训练）属于独立前端 `frontend-model-ops`，其组织方式可作为 UI 组件拆分的参考，但审计 UI 应集成在主前端工程中。fileciteturn90file8L1-L1

审计页面建议包含三个核心视图（尽量接近 Google Analytics 的可视化习惯）：

- **Funnel 视图**：按时间范围展示各 stage 的计数与转化率（例如 100 次订阅尝试→95 次订阅成功→90 次推送→70 次策略接收→5 次信号→2 次订单→2 次成交）
- **Issues 视图**：列出异常（“订阅成功但无 push”“策略接收为 0”“风控拦截率异常”“订单拒单激增”等），支持标记已处理、添加备注、关联日志片段/事件样本
- **绩效视图**：按策略/按 symbol 的表现、RR 分布、胜率、回撤、交易频率；并把“策略参数变更/风控参数变更/退出方式变更”叠加到时间线上用于归因

“一键发给 AI”交互：

- 用户在某个时间范围选择后，点击“Send to AI”
- audit-service 将聚合统计 + 代表性异常样本 + 配置变更摘要，传给 LLM 模块（新增审计专用 prompt 模板）
- 返回的建议写入 `audit_ai_reports` 并在页面展示，同时允许用户把建议转为 issue 或生成待办清单

Prompt 模板维护方式：复用 `src/llm/service.py` 的模板存储（config 表键 `llm.prompt.templates`），新增 module（如 `ops_audit`）和一个或多个 template_id，并在审计页面提供最小化的模板切换/预览功能。fileciteturn79file9L1-L1

### 审计服务交付与验收标准

验收建议以“可证明解决你前述几个核心问题”为导向：

- 能在审计页面明确回答：market-data 订阅是否成功、是否推送、策略是否接收（且能区分 primary/secondary symbol）
- 能定位：Candle 策略长时间不出单，是“没订阅/没推送/没接收/没 signal/被风控拦截/订单拒单”中的哪一段断了
- 能对 Exit engine 的不同退出组合做 A/B 测试统计（触发次数、平均收益、尾部风险、回撤改善）
- 能对 News LLM Trade 的新闻源质量做统计（每小时新闻条数、空返回率、延迟、不同源覆盖度）

## PairMnqNvda 策略修改方案

### 订阅状态多 symbol 展示的根因与修复路径

策略服务侧已经具备“一个策略多个订阅目标”的建模：订阅协调器在快照输出里包含 `targets` 列表，并标注 primary/secondary role，同时策略级快照也含 `secondary_symbol/secondary_timeframe` 等字段。你当前页面只能看到一个 symbol 的订阅状态，基本可以判定是**前端仍按旧结构读取单一 `symbol/timeframe`**，没有消费 `targets`。fileciteturn83file17L1-L1

修复建议分两步：

- **后端确保暴露包含 targets 的状态接口**：如果当前已有状态接口但返回被裁剪，则扩展返回 schema；如果没有，则新增 `/strategy/market_data/snapshot`（或类似）直接返回 `StrategyServiceResources.get_latest_market_data_snapshot()` 的结果（该缓存快照在策略服务内部已维护）。fileciteturn83file17L1-L1
- **前端改造为“按 targets 渲染”**：每个策略展示一个 targets 表格（多行），每行包括 symbol、timeframe、streams、subscribed_at/refreshed_at、missing_streams、last_failure_reason、以及数据新鲜度（从 telemetry 或 last push timestamp 推断）

### PairMnqNvda 长期无信号/无订单的高概率根因与代码修复建议

基于 `pair_trading` 策略模板的处理逻辑，你遇到的“看似订阅但没信号”通常不是统计阈值问题，而是更早阶段的“事件被忽略”或“一直等不到另一条腿的数据”。最常见的工程性根因是：

- **symbol 归一化不一致**：订阅时使用 `MNQ`，但事件回调传入的可能是 `MNQH6`、`FUT:MNQ...` 或包含交易所/本地合约信息的标识，导致 `if symbol not in {self.symbol, self.symbol2}` 直接忽略事件；
- **secondary leg 数据缺失或滞后**：只收到 MNQ 不收到 NVDA（或反之），价差计算永远不触发；
- **interval/timeframe 不一致**：primary 与 secondary 的 bar_timeframe 不一致、或 secondary 订阅被默认成不同 timeframe，导致数据对齐困难。

修复方案建议“先做强诊断，再做归一化修复”：

1) **在策略内增加明确的“忽略理由日志”与计数器**  
在 `pair_trading`（PairMnqNvda）策略模板中，对每次行情事件处理加结构化日志：

- `event=pair_trading.market_event.received`（symbol、interval、ts）
- `event=pair_trading.market_event.ignored`（reason：symbol_mismatch / interval_disallowed / missing_price / unknown_event_type）
- `event=pair_trading.market_event.waiting_for_peer`（已有一条腿缓存、另一条腿缺失，分别记录 last_ts）
- `event=pair_trading.spread.computed`（spread、lookback_len、zscore 等）
- `event=pair_trading.signal.generated`（side、confidence、entry_reason）
- `event=pair_trading.order.submitted` / `event=pair_trading.order.blocked_by_risk`

这些日志应同时写入 runtime telemetry（便于 UI/审计消费）与标准 logger（便于直接 docker logs 查）。策略模板文件位置：`src/strategies/pair_trading.py`。fileciteturn72file0L1-L1

2) **实现 symbol 标准化：将事件 symbol 映射到“策略配置 symbol 根”**  
建议新增一个统一函数（可放 `src/common/symbols.py`）：

- 去掉 `FUT:` 前缀
- 对期货合约符号提取 root（MNQ、NQ、ES 等）
- 对股票保持原样（NVDA）

然后在 `pair_trading` 策略入口处使用 normalized_symbol 做匹配，并把原始 symbol 记录在日志里（便于确认映射正确）。这一点对于 PairMnqNvda 极其关键，因为一条腿是期货、一条腿是股票，symbol 表达格式更容易出现“服务之间不一致”。策略模板文件位置同上。fileciteturn72file0L1-L1

3) **把订阅状态/数据新鲜度写入策略 runtime 可查询状态**  
策略服务已有订阅健康与快照发布机制（包括 per-strategy health 与 market-data snapshot 发布），建议前端在 PairMnqNvda 页面上展示：

- primary/secondary 的 `subscribed_at`、`refreshed_at`、active_streams
- 每条腿的 `last_bar_received_at`
- `missing_streams` 与 `last_failure_reason`

这些信息可从策略服务的快照中直接拿到（由资源层维护）。fileciteturn83file17L1-L1

### PairMnqNvda 对应的前后端修改清单

后端（策略服务）：

- 新增或扩展一个 API：返回 market-data snapshot（包含 targets）与 runtime telemetry；依赖 `StrategyServiceResources` 已有快照缓存能力。fileciteturn83file17L1-L1
- 若现有“策略状态”接口只返回单 symbol，升级 schema：`symbol/timeframe` → `targets[]`，并保持向后兼容（前端灰度切换）。
- 在 `pair_trading` 策略模板中加入 symbol 归一化与结构化日志（同时进入 telemetry 与 logger）。fileciteturn72file0L1-L1

前端（主前端策略页面）：

- 订阅状态组件改为渲染 `targets[]`：表格多行展示，每行显示 subscription_id、streams、subscribed_at、refreshed_at、staleness、missing_streams。
- PairMnqNvda 详情页增加“Data pipeline debug”卡片：展示最近 N 条策略事件（received/ignored/waiting/spread/signal）。

文档：

- `docs/strategy/pair_strategy_debugging.md`：记录 PairMnqNvda 常见失败模式（symbol mismatch、secondary missing、interval mismatch）、排查步骤（看订阅 targets、看 last_bar_received、看 ignored reason）。可在 `docs/strategy/` 下新增，与现有策略测试计划文档同目录。fileciteturn74file17L1-L1

## News LLM Trade 新闻源修改方案

### 现状结论与“IB 返回空”的定位框架

News Service 已存在 ingestion 概念：source 必须在配置中启用，`NewsIngestor` 才会接受该 source 的批量数据并写入仓库；同时可从 ingestion settings 读到 enabled sources。fileciteturn98file0L1-L1 fileciteturn99file0L1-L1

但当前 `SourceSettings` 只有非常简化的字段（name/interval/enabled），并且配置加载主要来自 `NEWS_SERVICE_SOURCES_JSON` / `NEWS_SERVICE_SOURCES`。这意味着：

- 你即使在 IB 里订阅了多个新闻源，系统也未必能表达“有哪些 provider”“当前启用哪些 provider”“某 symbol 对应 conId 是什么”“请求返回空的原因是什么”等关键诊断信息；
- UI 侧（如 `frontend-model-ops` 的 NewsDashboard）目前展示的是“数据集/训练/推理”的视图，不包含 source 的运行状态与外部访问日志。fileciteturn90file8L1-L1

因此，本次改造目标应明确为：**把新闻源采集层产品化**——可配置、可观测、可诊断、可回放。

### 新闻源统一抽象与配置结构升级

建议把 source 抽象升级为：

- `source_id`（稳定 id）
- `type`：`ib` / `web_crawler` / `rss` / `mock`
- `enabled`
- `schedule`（interval 或 cron）
- `params`（type-specific 参数）
- `runtime_status`（last_run、last_success、last_error、last_items_count、avg_latency）

实现路径：

1) **扩展 `src/news_service/config.py` 的 SourceSettings**  
将 `SourceSettings` 从简单 dataclass 升级为可携带 `type` 与 `params`（可用 dict 或 pydantic model）。同时保持对旧字段的兼容：若只配置 name，则默认 `type=mock`。fileciteturn99file0L1-L1

2) **在 news service 增加“sources 管理 API”**  
在 `src/news_service/api.py` 的 router 下新增：

- `GET /news/sources`：返回配置 + runtime_status
- `PUT /news/sources`：更新 sources 配置（落盘到 `data/news_sources_config.json` 或复用 config 表）
- `POST /news/sources/test`：对某个 source 做一次性抓取，返回样本与日志摘要

News Service 目前的 API router 结构清晰，继续 include 子 router 的方式扩展最合适。fileciteturn90file3L1-L1

### IB 新闻源接入方案

你遇到的“IB 获取 NQ 新闻为空”需要通过“可诊断链路”分解到以下可验证点：

- provider 列表是否正确拉取（reqNewsProviders）
- 是否为正确的合约/标的（NQ 是期货根，IB 可能需要 conId 或具体合约如 NQH6）
- 请求接口是否为历史新闻还是实时新闻，是否需要额外权限
- 返回空是因为“无新闻”还是“请求参数不对/权限不够/速率限制”

在代码层建议新增一个 `IbNewsFetcher` source（type=ib），实现：

- `list_providers()`：启动时与定时刷新 provider 列表并缓存；
- `fetch(symbol, providers, lookback_minutes)`：对每个 symbol 拉取新闻；返回 RawNewsRecord 列表；
- **全量日志**：每次请求必须写结构化日志（provider、symbol、conId、请求参数、耗时、返回条数、空返回原因分类）。

抓取到的结果通过 `NewsIngestor.ingest_batch(source_id, records)` 进入仓库，从而复用现有新闻展示与训练/推理管线。`NewsIngestor` 的设计已经明确：按 source 分组 ingest，并且仅允许 ingest enabled sources。fileciteturn98file0L1-L1

UI 改造（NewsDashboard）：

- 增加 “Sources” 面板：展示 IB source 的 provider 列表（provider code/name）、启用状态、最近一次抓取条数/延迟、最近错误；
- 增加 “IB Diagnostics” 面板：输入 symbol（支持 NQ/MNQ 这类期货根符号），选择 provider，点击 test，展示 conId 解析结果与请求返回摘要。

### Web 爬取新闻源方案（两级爬取 + Chromium）

按你的要求实现 `web_crawler` source：

- 配置项包含：`list_urls[]`、`list_selector`、`detail_selector`、`published_at_selector`、`symbols_mapping`（可选）、`headless=true/false`、`rate_limit`、`dedup_window`
- 执行流程：抓 list→提取 detail urls→逐个抓 detail→解析→转成 RawNewsRecord→ingest

技术选型建议 Playwright（chromium）：

- 默认 headless，提供开关用于你本地调试（headed + slowmo）
- 所有外部访问必须日志化：URL、HTTP 状态、加载耗时、解析成功/失败、抓取到的条数、失败堆栈摘要

前端配套：

- 在 NewsDashboard（`frontend-model-ops`）新增 “Crawler Sources” 配置表单：新增/编辑/启用/禁用、测试抓取（显示样本 headline 列表）
- 现有 DatasetManager 已有“把数据送入 ingestion”的交互模式（demo seed、CSV upload），爬虫模式可以复用相同的数据流入口，只是把数据提供者从人工/CSV换成爬虫 fetcher。fileciteturn83file9L1-L1

### 必须补齐的“外部系统访问日志”与审计对接

News Service 已经有 News LLM 请求日志（news_llm_requests.log）机制，说明你们倾向用“文件滚动日志 + API 查询”的方式做可观测。对 IB fetch 与 crawler fetch 同样应该建立：

- `news_fetch_requests.log`（或按 source 分文件）
- 对每次 fetch 记录：source_id、request_id、url/provider、symbols、返回 items count、错误分类

并且 watchdog 审计采集层要把“news source 空返回率/延迟/错误率”纳入审计漏斗的 infra/market-data 类指标，形成跨模块闭环。fileciteturn79file6L1-L1 fileciteturn80file0L1-L1

## 回测体系重构方案

### 总体思路：Backtest Service 替代 account/order/market-data 三类依赖

你希望“策略服务版本可复用、回测服务负责数据输入输出、策略服务与回测服务单独部署、数据隔离”，最稳妥的落地方式是：

- 新建 `backtest-service`，它实现与 live 环境一致的 **market-data、orders、account** 对外接口（同形 API）
- 策略服务通过服务发现拿到这些 endpoint（指向 backtest-service），无需改业务逻辑
- backtest-service 读取历史数据（bar/tick/dom），按可控时钟推进，把数据以“市场数据服务”的方式推送给策略服务（REST + pubsub/channel 两条路都可）
- 回测数据写入独立数据库（例如 `algo_trader_backtest` schema，或独立 MariaDB 容器），避免污染 live `orders` 等表。现有 DB 初始化脚本展示了 live 侧表结构，回测侧可复用同表结构但在独立库中落地。fileciteturn79file10L1-L1

### 三阶段实施计划

阶段一：数据回放驱动策略（不依赖真实成交）

- backtest-service 只实现 market-data 相关接口：
  - `healthz`
  - `start_subscription/list_subscriptions`（返回结构与策略侧 bootstrapper 兼容）
  - 按订阅配置从历史数据源回放，并通过 redis channel（如 bar channel）推送给策略服务
- 策略服务照常运行、照常订阅、照常产出信号与“拟下单请求”（可先在 orders client 侧 short-circuit 为 dry-run）
- 目标：把你提到的 `scripts/run/simulate_strategies.py` 的结果差异问题先归零到“同一套运行时”中，证明策略在系统内跑历史数据可以复现行为（尤其是 Candle 系列策略与 Pair 策略）。你后续要做 exit engine 多组合测试，也依赖这一阶段先把“信号能稳定产生”打通。

阶段二：引入订单撮合与成交回放（paper execution）

- backtest-service 增加 orders 接口：
  - `submit_order`：接收策略下单，写入 backtest DB
  - `update_order_status`：基于撮合模型（下一根 bar open/close、或更细粒度成交）生成 fills
- 同时实现 account 的基础查询：
  - `fetch_positions`：从 fills 汇总持仓
  - `subscribe_positions`：推送 position snapshot 到策略服务监听的 channel（策略服务资源层已支持 position subscriber 的机制）fileciteturn83file17L1-L1
- 目标：让“策略→订单→持仓→风控/退出”形成闭环，并能生成绩效报表。

阶段三：风险/退出/绩效报告体系化与隔离前端

- backtest-service 增加“回测报告生成器”：
  - 统一输出：订单列表、成交列表、PnL 曲线、回撤、胜率、RR 分布、持仓时长分布、信号→成交转化率
- 增加“多方案对比运行”能力：
  - 同一策略同一区间，切换 exit engine 参数组合（固定RR、固定RR+分批、以及你后续新增组合）输出对比报告
- 新建独立前端工程（例如 `frontend-backtest`）：
  - 完全独立运行（不同端口/不同环境变量）
  - 功能：选择策略与时间范围→启动回测→查看进度/log→查看报告→对比报告
  - 该前端只面向 backtest-service，因此不会污染主前端路由与权限边界

### 数据隔离与服务发现策略

数据隔离：

- backtest 使用独立 DB（推荐独立 schema/容器），并复制必要表结构（orders、order_fills、strategies snapshot、audit/backtest_runs 等）
- 通过环境变量 `DB_NAME=algo_trader_backtest`（示例）或独立连接串

服务发现：

- 让 backtest-service 以“market-data/orders/account”三类服务名注册到 registry（系统已有 service_registry 相关配置范式，news_service 就包含 registry 配置结构，可复用思路）fileciteturn99file0L1-L1
- 或在策略服务的 ServiceConfigResolver 层增加“backtest mode”开关，直接把三类 base_url 指向 backtest-service（更简单、可控）。

### 需要新增的文档

- `docs/backtest/architecture.md`：backtest-service 的接口同形约定、时钟推进模型、撮合模型
- `docs/backtest/how_to_run_local.md`：本地一键运行（docker compose + 环境变量示例）
- `docs/backtest/report_schema.md`：回测报告 JSON/CSV schema（便于后续 AI/审计复用）

## 前端改造范围与页面入口规划

现有 `frontend-model-ops` 的 NewsDashboard 能力主要围绕“新闻数据集、训练任务、模型注册、推理实验”，并已形成一套面板化 UI 结构（DatasetManager、TrainingJobsPanel 等）。这套风格适合作为“Sources 面板与 Diagnostics 面板”的承载位置：你要的“新闻来源展示 + 爬虫源配置 + test 入口”优先落在这个 dashboard 最自然。fileciteturn90file8L1-L1 fileciteturn83file9L1-L1

审计页面则必须集成到主前端（PnL 右侧按钮），实现跨服务的漏斗与问题闭环；它与 model-ops news dashboard 的用户心智不同，不建议混在同一个前端工程里。

回测前端必须完全独立运行，以避免与 live 主前端/策略管理 UI 的耦合，并可在未来引入更复杂的回测可视化（多曲线、多策略对比、参数扫面）。

## 交付节奏与变更清单摘要

建议整体按“先打通诊断闭环，再做功能扩展”的顺序交付：

- 第一周重点：审计服务最小闭环（events 接收 + 基础漏斗 + issues 列表 + 一键 AI），同时完成 PairMnqNvda 的“订阅 targets 展示 + symbol 归一化日志”修复，使系统能在页面与日志层迅速定位“为什么没信号/没订单”。fileciteturn83file17L1-L1 fileciteturn72file0L1-L1
- 第二周重点：News source 产品化（sources 配置 + IB diagnostics + crawler source + 外部访问日志），并把 news source 健康纳入审计事件。fileciteturn99file0L1-L1 fileciteturn98file0L1-L1
- 第三周及以后：回测三阶段推进；阶段一完成后立即用回测来复现并修复 Candle 策略“不出单”与 Pair 策略“不出信号”问题，然后再进入 exit engine 多组合测试计划。

docker/部署层面需要新增 audit-service 与 backtest-service 的 compose 配置（建议在 `docker/docker-compose.yml` 或你们用于本地的一套 compose 文件中追加），并为它们配置 MariaDB/Redis 的依赖与端口。fileciteturn100file4L1-L1
