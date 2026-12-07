# IBKR 美股 23×5 上线验证与 ATI 改造计划

本计划覆盖 ATI Trader、ATI Strategy Studio 和 ATI Options。先验证 Gateway、客户端和行情源的实际能力，再按合约、交易场所、数据源及生效日启用扩展时段。IBKR 通知的计划首日为美东 2026 年 12 月 6 日，首个交易日标签为 12 月 7 日。IBKR、各场所和数据供应商分别记录实际生效时间。 [IBKR 通知 FAQ](https://www.interactivebrokers.com/lib/cstools/faq/articles/377199603) · [Nasdaq 上线公告](https://www.nasdaq.com/newsroom/nasdaq-explains-what-is-23-5-trading) · [NYSE Arca 监管备忘录](https://www.nyse.com/publicdocs/nyse/markets/nyse-arca/rule-interpretations/2026/Extended_Hours_Trading_%28Arca_Equities%29_%2811.10.2026%29.pdf)

## 排期与交付

| 时间 | 工作 | 完成条件 |
| --- | --- | --- |
| 11 月 30 日至 12 月 4 日 | 基线和离线改造。盘点镜像、依赖、活跃扩展订单策略和行情源。准备 SDK 时段契约、版本化测试数据、两端集成和验收工具 | 保存 04:00–20:00 美股、RTH、CME、期权及既有回测的基线。新规则在构建和测试环境可验证，正式环境按已验证的能力配置启用 |
| 12 月 7 日 07:00 和 10:00 北京时间 | 若 IBKR 确认上线，先读周日 EARLY，再读 21:00 ET 开盘。分别运行旧组合与候选组合，收集合约、日历、报价、历史 K 线和 scanner 证据 | 逐项记录支持、拒绝、无权限、无观察样本或未测，并保留版本、请求、回报与时间戳。若上线延期，按官方确认后的首个交易周重排 |
| 12 月 7 日 17:55、18:00 和 22:30 北京时间 | 观察 Nasdaq 五分钟暂停、盘前衔接、RTH，以及 IB SMART 的订单状态变化。经单独授权后在隔离 Paper 完成订单测试 | Gateway、API 客户端和 ATI 适配器各有独立结果。旧策略、挂单身份、成交累计量和风险周期测试通过 |
| 12 月 8 日 09:00、10:00 北京时间，随后至首周结束 | 验证工作日暂停和下一交易日开启。下载首周数据并做新旧窗口及跨边界回测。从节假日公告准备提前收市实测 | Trader 和 Studio 以同样的时段定义解释同一来源。按数据源和功能分批启用 |
| 首周后 | 分开发布行情与图表支持、精确覆盖和订单执行支持。跟进 12 月 24 日提前收市及下次夏令时切换 | 各批次可独立回退到上一个已验证的来源、规则或镜像。回退前先对账未终态订单 |

上述北京时间按 12 月冬令时换算。Nasdaq 公告列出的 03:55 ET 夜盘截止仍可能修订。NYSE Arca 的夜盘时段标为 21:00–04:00 ET。12 月 24 日要独立核对各场所延长时段、期权合约和 IBKR 实际规则。 [Nasdaq 夜盘技术公告](https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2026-72) · [NYSE Arca 时段](https://www.nyse.com/trade/equities/extended-hours-trading) · [NYSE 假日及提前收市](https://www.nyse.com/trade/hours-calendars)

## Gateway 与客户端上线验收

在隔离 Gateway 上建立四组对照。相同 Gateway 镜像分别连接 ATI 安装的 `ib_async` 和 IBKR 官方 API 客户端，再对候选 Gateway 重做两组。最后用通过的组合经过 Broker Runner 的正常入口重放。每组记录镜像 tag/digest、实际 Gateway build、协商的 `serverVersion`、客户端版本及来源 commit、ATI commit、合约 `conId`/`secType`/场所、行情类型与测试环境。本地公开安装配置的基线是 `10.42.1a`，这个默认值与运行中的镜像需分别记录。 [安装配置](../../algo-trader-ib/middle/docker-compose.yml)

2026 年 12 月 6 日，北京时间。运行中的 Paper Gateway 安装版本为 `10.53.1a`，容器配置引用 `ghcr.io/gnzsnz/ib-gateway:latest`。实际镜像与版本标签的 OCI 索引摘要一致，为 `sha256:3a2fe376a1bb8c77026e41246ec5655f766d58e33404a5df28ba31964198963d`。运行中的客户端为 `ib_async 2.0.1`，协商协议为 `178`。Broker Runner 返回有效 scanner 参数目录。普通扫描及只使用 `priceAbove` / `priceBelow` 的 `TOP_AFTER_HOURS_PERC_GAIN` 均返回完整快照并确认取消。相同扫描加上目录列出的 `floatSharesBelow` 后连续两次收到 IB `10360`，小盘筛选验收未通过。安装器默认使用此前通过验收的 `10.42.1a`。隔离环境可通过 `ATI_IB_GATEWAY_IMAGE` 指定上述摘要重复验证 23×5 候选组合。

同一筛选通过 Broker Runner 正常接口复核。价格过滤返回 HTTP `200` 和 10 行，加入流通股过滤返回 HTTP `409` 和原生码 `10360`。两项安装默认版本回归及相关 scanner 测试共 31 项通过。

本机 `ib_async 2.0.1` 的客户端协议范围是 157–178。离线检查在 `Order` 模型、发单发送路径、open/completed order 解析路径都未发现 `includeEarly` 或 `conditionsIncludeEarly`。IBKR 在 10.53 增加这两个独立字段。候选版本须补齐实际传输和回报，单凭存在属性或发行版本号无法验收。必要时以官方 API 建立真值，验证候选 `ib_async` 或受维护的协议补丁，并锁定实际通过的客户端构建。 [IBKR API 生产发布说明](https://www.ibkrguides.com/releasenotes/prod-2026.htm) · [`ib_async` 发行记录](https://github.com/ib-api-reloaded/ib_async/releases)

```bash
# 用被测 Broker Runner 所使用的 Python 执行。
python tools/probe_ibkr_sessions.py

# 在收样结束后，用只读测试 Gateway、独立 client ID 和已确认的合约执行。
python tools/probe_ibkr_sessions.py \
  --host "$ATI_PROBE_HOST" --port "$ATI_PROBE_PORT" --client-id "$ATI_PROBE_CLIENT_ID" \
  --contract "${ATI_PROBE_CONID}:SMART" --end '2026-12-07T20:00:00-05:00' --scanner
```

探针读取协议版本、原始 `ContractDetails` 时段、历史 `SCHEDULE`、`useRTH=true/false` 的 1m `TRADES` 时间分布和 scanner 参数。分别采集 QQQ、SPY、NVDA、一个已确认 `conId` 的真实期权和 MNQ 对照。对 Nasdaq 直连与 SMART 分开取证，也要通过 ATI 原生增量订阅或 IB 测试客户端观察实时 tick 和 bar。核对首个 1m bar、最后一根已完成 bar、合约时区、`refDate`、实际暂停和 20:00 后交易日归属。按计划窗口重复运行。缺少成交、无行情订阅、Paper 缺功能、实际休市和协议解码异常应各自记录。探针的成功退出表示请求返回，时段验收须核对实际返回内容及权限。Scanner 同时实测参数、既有过滤条件、首个快照和取消/重订阅，覆盖旧镜像固定原因。 [IBKR 历史行情文档](https://interactivebrokers.github.io/tws-api/historical_data.html)

| 订单用例 | 验收证据 |
| --- | --- |
| SMART RTH、SMART `outsideRth=true`，分别使用 DAY 和已支持的其他 TIF | 在 21:00、盘前、RTH 和盘后检查可执行状态。单独核对存量策略 04:00–20:00 的执行约束，涵盖已挂出的保护单和 GTC。策略开仓窗和 broker 端挂单有效窗分别验证 |
| `EARLY` 直连和 SMART `includeEarly=true` | 分别验证券商规定的字段组合、周日 18:00/21:00 和工作日 20:00/21:00。`conditionsIncludeEarly` 独立测 true/false、修改和读回 |
| 旧 `OVERNIGHT`、`OVT`、`OND` | 记录到期、取消、拒绝及旧 API 转至 `EARLY` 的实际差异。ATI 按原始业务意图拒绝不兼容映射并给出诊断 |
| 订单滚转、重连和部分成交 | 跨 03:55、04:00、09:30 及换日，核对 `orderId`、`permId`、`execId`、累计成交、剩余量和最终仓位。重放修改、撤单、断线恢复和重复回报，确认只生成同一笔有效执行意图 |
| 保护单、组合腿、条件单与不支持的订单类型 | 检查 native 接受和触发条件，验证拒绝后的状态归因。保护窗须与期权或股票实际产品能力一致。回退期间按 broker 回报确认挂单状态再恢复入口 |

IBKR 文档说明 12 月 6 日 02:00 ET 后旧 `OVERNIGHT` 停用及挂单取消，同时记录 TWS API 10.52.01 及以下的转发例外。文档中 SMART 示例仍用旧字段，按发布说明和实际协议测试核实。`transmit=false` 可验证字段传输及本地读回。服务器接受、路由、成交和滚转需要经授权的订单测试。Paper 无法验证的能力保留为待证。 [IBKR 订单文档](https://www.interactivebrokers.com/docs/tws-api/doc/orders/place-order)

## 共享日历、Trader 和 Options

1. **SDK 定义时段。** 以现有 `market_hours.py`、`market_data/session_profiles.py` 和 `session_grid.py` 为入口，共享交易日标签、UTC 半开区间、实际可撮合区间 `matchingIntervals`、来源、适用范围和版本。保留 `RTH`、既有 04:00–20:00 美股 ETH、已确认的 23×5 ETH 和独立的 IBKR EARLY 能力。按交易日解析生效规则，周日夜间映射到下一获准交易日，节前和提前收市用场所来源覆盖。只按有证据的场所扣除 03:55–04:00，SMART/合并源按实测覆盖计算。测试周末、假日两侧、提前收市、两次夏令时切换和每个边界前一秒/恰逢边界。
2. **Broker Runner 保留原生区间。** IB 适配器和 Runner 日历路由已补充 `matchingIntervals`，跨日会话可以保留原始暂停。Trader 现有的共享会话解析可读取这些区间，连续会话沿用原有响应。上线后以 `tradingHours`、`liquidHours` 和 `SCHEDULE` 实际 `refDate` 确定日期约定，单独测 CME、股票 SMART/直连和具体期权。承载订单时段意图的业务契约继续由 Broker Runner 映射为券商字段并保存回报，不向调用方引入券商或账户选择。
3. **Trader 多入口复用同一规则。** 替换 `market_data/daily_sessions.py` 和 `market_data/chart_session.py` 的时段推导，检查 `market_data/service.py`、图表查询/补数/订阅、订单看板、账户净值、风控订阅和策略恢复的 `is_market_open`、`next_market_open` 调用。用实际区间筛选 ETH 日 K，按交易日聚合 UTC 源记录，最后合法区间收盘后才发布完成状态。对照旧 RTH 日 K、实时与历史补数、5m/15m/1h 跨边界和缓存隔离。固定已有策略执行窗，测试预挂单跨窗、保护性退出、`NO_OVERNIGHT`、VWAP/ORB/ATR 和风控只重置一次。券商成交日根据券商证据，`equity_ledger.py` 现有纽约自然日字段按原账本语义解释，账户级风控策略继续走账户管理的「风控设置」。
4. **Options 标的 K 线使用股票会话。** `ati_options/market_views.py::history_page` 的 `history_date` 目前使用 04:00–20:00，默认窗口使用纽约自然日。股票标的按选定交易日和数据源求 ETH 窗口，期权腿的行情、交易日历和退出截止由自己的合约区间决定。检查 `broker_runner/option_underlying_routes.py` 的 `use_rth=False`、请求时长与闭区间裁剪，以及原生 quote/bar stream 的重连补数。区分股票和期权的查询边界、游标及权限错误，验证期权历史不可用时股票图仍可显示。测 QQQ/SPY 上一晚、午夜、下一日 RTH、假日、过期合约、无期权权限以及期权风控日/截止。通过工作台正常日期选择、翻页和推送路径验收。

## 数据更新与 Studio 验收

| 路径 | 修改及测试 |
| --- | --- |
| 本地下载和存储 | `algo-trader-ib/scripts/download_market_data.sh` 调用 SDK `local_download.py`。覆盖 IB `useRTH=False`、`formatDate=2`、以 UTC 分页、`[start,end)`、同源重跑去重及跨月分区。测试实际 Gateway 的单页最远到达时间和 DST，防止 `1 D` 请求与本地切页几何不一致。验证超时、限速、拒绝、空市场与无成交各自可诊断。保留来源 sidecar 和原子写入。同行情名称、不同合约或 feed 分开存储。IB 原生日线及跨区间 1h bars 分别验证其时间标签与可用时间，必要时由有证据的 1m 聚合。 |
| Studio 数据导入、增量与查询 | 检查 `cloud_market_data/providers.py`、来源版本、Parquet/Redis、补数和同步，以及 `scripts/maintenance/{download,import,publish}_databento_history.py` 实际使用的 dataset 和资产类别。期货导入的 Chicago 交易日逻辑按原产品保留。按股票源的实际覆盖发布新版本，记录 feed、合约、时段规则、生效时间、时区、成交过滤/复权口径和完整性证据。核对旧样本、首周样本、跨日增量、断线重试、重复导入及切换后旧版本仍可读。 |
| 普通回测和模拟 | 延续实际 bars 驱动。用同一股票策略和数据源分别跑旧范围、新范围、跨切换日期三组，选 1m 和聚合周期，并以 RTH 和 MNQ 作对照。实际 bars 决定触发价和成交机会。历史旧 ATS 若存在，按其原来源和规则解释。无夜盘历史的旧范围继续可回放。区间报告注明日历版本及各时段实际覆盖。验证策略开仓时点、warmup、费用、成交数和净值在 Trader/Studio、原生 Rust/Python 参考路径间一致。 |
| 精确覆盖和隔夜政策 | `session_profiles.py` 增加有证据的美股 ETH，审计 `research_coverage.py`、`input_sessions.py` 和 Rust 对 CME 专属分支的假设。用已确认的来源区间计算预期集合。覆盖率检查区分合法暂停、供应商设计为无交易不出 bar、未覆盖及应有数据缺失。旧版冻结证据和哈希继续可重放。验证普通回测与要求精确日历的研究在同一缺口下给出各自正确的结果。 |
| Studio 数据传输与 UI | 沿用注册的 `studio-market-data` query-session 和 `HistoricalMarketDataPipeline`，走 Redis 引用以及既有来源身份、TTL、校验机制和 single-flight。分别验证普通回测/模拟、精确覆盖、ML 分段及图表时段显示。数据读取和前端加载继续通过既有入口。 [Studio 约定](../../cloud/docs/studio_market_data_cache_design.md) |

复现样本至少包含 12 月 4 日旧范围、12 月 6 日夜间至 12 月 7 日的首个交易日、12 月 7 日工作日暂停至 12 月 8 日，以及跨切换的合并窗口。旧时间段的历史按旧源证据，新时间段只有同时具备**实际生效规则和数据源覆盖**才可列为支持。普通回测的覆盖说明应允许行情尚未核实的实际数据回放，依赖精确会话证据的执行策略应返回具体缺失原因。下载回归已用受控 IB 响应覆盖跨午夜、03:55–04:00 空段、UTC 分页边界、排他结束和重跑去重。真实数据须重复同样的端到端验收。

## 回归记录与发布

- 每条用例保存时间（UTC/ET）、产品与 `conId`、场所与 feed、规则版本及实际生效点、镜像/客户端/ATI 版本、请求参数、预期/实际值和复现命令。订单证据使用脱敏 ID，行情只留合规的聚合和样本。
- 本地基线沿用 SDK `test_market_hours.py`、`test_local_download.py`、`test_multi_interval_coverage.py`、`test_observed_bar_sessions.py`，Trader 的 IB adapter calendar/scanner、chart、Broker Runner calendar route 及账户/风险回归，Options 的 history/chart/catch-up 和工作台浏览器测试，以及 Cloud 的 `test_historical_market_data.py`、`test_studio_market_data_references.py`、原生 backtest/simulation parity 和受影响的 ML coverage 测试。每类增加本计划中现有测试缺少的边界。
- 11 月 30 日 Cloud 基线在当前 Cloud 和独立提取的 SDK `HEAD` 上为 47 通过、12 失败，失败集中在历史行情准备和精确 ETH 覆盖用例。部分测试替身缺少时间戳迭代或 storage selection，部分冻结引用使用旧读取契约。补齐新日历前先对照正式行情读取合同和测试夹具，建立可重复的通过基线。
- 依赖顺序为 SDK 契约和证据、Trader/Broker Runner 与 Options、Cloud 发布和历史数据版本。按工作区约定处理分支，Cloud 在独立分支完成并经人工确认合并。发布顺序为只读行情、数据回测、扩展订单能力。遇到旧策略执行窗变化、订单读回丢字段、合法暂停被当缺口或旧回测不可复现，暂停对应能力发版并用版本/来源证据复核。

### 12 月 1 日上线前实现

- SDK 提供统一的美国股票 RTH 和 ETH 交易日窗口。历史窗口以美东 12 月 7 日交易日切换，支持旧 ETH、合并 23×5 和 Nasdaq 直连的分段盘。股票与 ETF 的精确 ETH 覆盖可用实际数据验证。Studio 普通回测仍按真实输入行执行，行情证据分别记录计划切换前后的 bar 数和实际观察到的夜盘 bar 数。
- Trader 的股票延长行情监听与日 K 边界使用共享规则。Options 的标的图与期权腿历史各自取数，日期选择可读到上一晚股票 K 线。股票数据请求范围扩大只决定尝试读取的时段，券商/供应商实际返回的覆盖以实测为准。
- 本地 IB 下载用 UTC 秒数分页。权限、限速和超时会报告失败，既有 Parquet 保留。最初的 12 个 Studio 基线失败已修复，重放覆盖上线前、上线后和跨切换窗口。跨切换的测试行情为受控样本，Gateway、`ib_async` 和真实数据源的上线后证据仍按本计划采集。
- 扩展 ML 和分页模拟回归有 7 项既有失败，在变更前的 Cloud 和 SDK 上也能复现。它们涉及 Orchestrator 锁定版本和既有分页模拟行为。

### 12 月 7 日首夜只读验收

结论为部分通过。北京时间 12:42 至 12:52 在运行中的 Paper Gateway `10.53.1a`、`ib_async 2.0.1`、协议 `178` 上取证，使用上文记录的镜像摘要。未提交订单，未写入线上 Studio 行情，也未重启服务。

| 验收项 | 实测结果 |
| --- | --- |
| IB 历史和实时行情 | SMART 的 QQQ、SPY、NVDA 各返回 162 根 1 分钟 K 线，首根为美东 12 月 6 日 21:00。QQQ 的 `EARLY` 直连返回周日 18:00–21:00 的全部 180 根 1 分钟 K 线。`useRTH=true` 对照返回零根夜盘 K 线。QQQ SMART 实时订阅收到连续四根 5 秒 K 线，采样后已撤销订阅。MNQ 夜盘和 QQQ 当日期权合约的原生时段分别核对。 |
| Trader 与 Options | Trader 的 verified 历史接口返回新增夜盘 32 根及旧日期 24 根已完成的 QQQ 5 分钟 K 线。Options 标的历史服务返回首夜 164 根 QQQ 1 分钟 K 线，响应为 `PARTIAL`。同一窗口的 QQQ 期权合约仍按合约自身时段返回零根。Options 工作台浏览器验收待测。 |
| 日历归属 | IB 历史 `SCHEDULE` 把美东周日 21:00 开始的 SMART 会话标为 `20261207`。共享 SDK 和 Studio 使用 `2026-12-07`。Broker Runner 的 SMART `date` 返回 `20261206`，Nasdaq `ISLAND` 的 03:55 暂停前后区间也以两条记录分别返回。实际区间边界保留，交易日标签和分段的统一归属待修复。 |
| 下载及回放 | IB 下载器跨切换分页返回 158 根唯一的 QQQ 5 分钟 K 线，其中首夜 32 根。使用隔离 Parquet 写入并重跑，保留 68 根唯一 K 线。Trader 共享回放与 Studio 回放引擎使用同一组真实样本，分别处理旧范围 36 根、新夜盘 32 根和跨切换 68 根，成交笔数及净损益一致。 |
| Studio 线上覆盖 | 同一 QQQ 1 分钟来源的旧窗口覆盖 30/30。首夜 `2026-12-07T02:00:00Z` 至 `04:44:00Z` 覆盖 0/164，仍待线上数据源接入或补数后重验。 |
| 订单和余下边界 | 运行中的 `ib_async` 在订单模型、编码和读回中均缺 `includeEarly`、`conditionsIncludeEarly`。待经单独授权在隔离 Paper 验证订单。Nasdaq 原生日历已返回 03:55–04:00 ET 暂停，待北京时间 17:55–18:00 实际验证 K 线，随后验证 RTH 和下一交易日。 |

本次相关回归通过 250 项，包括 Trader 32 项、共享 SDK 72 项、Options 24 项、Studio 122 项。 [Nasdaq 首次上线公告](https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2026-77) · [Nasdaq 夜盘技术公告](https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2026-72)

### 12 月 7 日策略运行与筛选复核

- 北京时间 12 月 7 日，QQQ 策略于 10:00:10 完成本次夜盘首次评估，MNQ 策略于 07:05:07 完成首次评估。截至 13:25，两套策略分别完成 42 次和 77 次评估，核对窗口内均无发单事件。
- 运行中的 Broker Runner 使用 `ib_async 2.0.1` 和协议 `178`。上游 `2.2.0` 仍使用相同协议上限。已发布的 `3.0.0` 实现 `includeEarly` 和 `conditionsIncludeEarly`，发送端要求协议 `228`。Runner 镜像的依赖范围仍为 `>=2.0.1,<3`。迁移须同时验证 Gateway 版本、protobuf 客户端和 Trader 的订单映射。 [ib_async 2.2.0](https://pypi.org/project/ib_async/2.2.0/) · [ib_async 3.0.0 订单模型](https://github.com/ib-api-reloaded/ib_async/blob/v3.0.0/ib_async/order.py) · [ib_async 3.0.0 发送端](https://github.com/ib-api-reloaded/ib_async/blob/v3.0.0/ib_async/client.py)
- Paper 当前拒绝 `floatSharesBelow`（`10360`），`usdMarketCapBelow` 也被禁用。旧小盘筛选器已保存 `numSharesBelow=20_000_000`，原生接口以其完整条件返回三条候选。新建小盘模板与向导使用相同的总股本上限。总股本上限是流通股上限的保守替代，会排除总股本较大但流通股较少的公司。 [IBKR Scanner 接口](https://www.interactivebrokers.com/docs/tws-api/doc/market-scanner/subscription)

### 12 月 7 日 `ib_async 3.0.0` 候选验证

Trader 镜像可用 `IB_ASYNC_VERSION=3.0.0` 构建候选版本，常规安装仍选择 `2.0.1`。Studio 的兼容代码固定 `3.0.0`，两个 IBKR 历史行情入口使用只读连接并跳过启动同步。测试使用独立进程和客户端 ID，连接既有 Paper Gateway `10.53.1a`，协商协议 `228`。测试期间只请求行情、日历和 scanner。 [Studio PR](https://github.com/winglight/ati-cloud/pull/887) · [IBKR 发布说明](https://www.ibkrguides.com/releasenotes/prod-2026.htm)

| 验收项 | 结果 |
| --- | --- |
| QQQ 扩时数据 | SMART 从北京时间 10:00 开始返回 Trader 180 根 1 分钟 K 线和 Studio 36 根 5 分钟 K 线。IB 历史日历的 `refDate` 为 `20261207`。 |
| 实时行情 | QQQ 返回实时 5 秒 K 线和实时双边报价。Options 使用的 QQQ 标的快照也取得双边报价。只读探针结束后取消了对应行情订阅。 |
| Scanner | 参数目录可解析。`MOST_ACTIVE` 返回 10 条，使用 `numSharesBelow` 的现有小盘 `TOP_PERC_GAIN` 条件返回 4 条。`floatSharesBelow` 仍返回 `10360`。 |
| 订单映射 | Trader 的美股订单支持 `includeEarly` 和 `conditionsIncludeEarly`，保留显式 `true`、显式 `false` 和省略的区别。通过离线 protobuf 帧验证发送及 open/completed order 回报，并验证 Orders 账本及 API 读回。Paper 的实际订单接受、路由及成交留待后续订单验收。 |

Trader 的 3.0.0 和 2.0.1 回归分别通过 495 项和 497 项，另有 36 项 scanner 与 Runner 测试通过。Studio 的 245 项行情相关回归通过。Trader 候选镜像仅保存在本机。本次测试没有向 Paper 或实盘发单、改单、撤单或发出 what-if 请求，也未执行服务部署。

### `transmit=false` 订单验收准备

`ib_async 3.0.0` 的原生编码器通过省略 `transmit` 表达暂存。Trader 对显式 `false` 直接写入 protobuf，供验收时检查字段存在性。离线 socket 帧回归覆盖无 EARLY 字段，以及两个 EARLY 字段分别取 `true` 和 `false` 并附带时间条件的请求。测试帧由本地替身接收。

验收分两步。在专用 Paper Gateway 上用 `transmit=false` 核对实际暂存结果、原生错误与可取得的本地回报。只记录来自 Gateway 的回报或暂存订单证据，客户端创建的 `Trade` 对象不计入。IB 的未传输订单留在当前会话，而且 API 可能无法查询这类订单。Paper 服务端接受与仿真路由需要单独的发送样本。当前唯一已核实的 IBKR Paper Gateway 由运行中的 Trader 共用，尚待确认专用测试实例。 [IBKR 订单暂存说明](https://interactivebrokers.github.io/tws-api/order_submission.html)

### 12 月 7 日 Paper 订单实测

本轮经用户授权使用现有模拟账户。Gateway `10.53.1a` 与独立 `ib_async 3.0.0` 测试客户端协商协议 `228`。北京 15:29 起以 AAPL 一股限价单测试，保留发送帧和 Gateway 原生回报。未升级服务，也未修改 Gateway 预防设置。

| 用例 | Paper 观察 |
| --- | --- |
| `transmit=false` | 4 笔订单通过真实连接暂存。清理时逐笔收到 `Cancelled` 及 `202 Order was discarded`，无成交。未取得这组订单的 `openOrder` 或 `completedOrder`，活动订单查询为空。 |
| 无条件 SMART 单 | `includeEarly=true` 和 `false` 均由 `PreSubmitted` 变为 `Submitted`。开放和完成回报包含 `true`，两类回报均省略 `false` 字段。 |
| SMART 时间条件单 | 相同条件下，`includeEarly=false` 时两种 `conditionsIncludeEarly` 值均获接受并进入 `PreSubmitted`。后者为 `true` 时，开放和完成回报均携带该字段。`includeEarly=true` 时两种 `conditionsIncludeEarly` 值均被 `201` 拒绝，原因为该交易所和证券类型组合不支持条件单。 |
| 直接指定 `EARLY` | Gateway 返回 `10329`，指出 API 预防设置限制了直连。订单随后以 `201` 丢弃。 |
| SMART 模拟成交 | 北京 15:33 收到一股 `includeEarly=true` 的 `Filled` 与成交回报，`execution.exchange=ARCA`。该成交出现在已开放的扩展盘。 |

EARLY 时段内的条件评估与成交仍待验证。IBKR 的常规工作日 EARLY 时段为美东 20:00–21:00，当晚对应北京时间 12 月 8 日 09:00–10:00。 [IBKR EARLY 路由说明](https://www.interactivebrokers.com/docs/tws-api/doc/orders/place-order)

截至北京时间 15:44，逐笔成交对账确认本轮净买入一股 AAPL，Paper 原生持仓快照同为一股。平仓限价单未成交，市价平仓请求收到 `399`，提示只能在北京时间 22:30 常规开盘后送达。已撤销这些平仓请求并确认本轮无活动订单，模拟持仓仍余一股。
