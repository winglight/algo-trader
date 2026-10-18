# ATI Report 重设计与 Screener 组合回测方案

状态：方案已批准，开发中。日期：2026年10月13日。

最新范围：只保证升级后新成交数据统计正确，不排查、补齐或迁移旧数据。新成交在采集时标记 `fill-lot-performance.v2`；四个绩效入口仅查询该批数据。已有数据不补标记，服务启动也不执行旧数据清理。

已实现统一成交/开仓批次核算、四个入口接入、桌面账户 Report 和期间导航。组合身份、冻结快照及列表接口已写入代码；组合历史执行、调度与完整详情仍待实现。尚未重启本地运行服务；下文为已批准设计契约，不表示所有能力均已实现。

验证：核算、成交流程和报表相关回归109项通过；共享SDK24项通过；Cloud直接消费者20项通过；前端86个编译测试文件通过，生产构建与涉及文件的lint通过。扩大运行风险回归发现7项失败，已用修改前服务源码复现相同7项，未扩大本次工作处理这些问题。组合自动更新入口在执行服务接入前保持禁用。

## 1 产品决定与审核范围

整体重建本地系统的 `/reports` 页面，保留账户总览和组合回测两个页签。账户总览包含策略贡献，不再单独设策略表现页。采用系统现有 AppLayout、顶部栏、主题token、控件与字体，沿用系统当前固定的adapter＋account上下文；报表内部没有账户、adapter或PAPER/LIVE切换控件。

时间控件统一为日、周、月、年tag组，配前后导航和日历图标。日历弹窗的年和月可直接输入；定位日期后按当前粒度刷新。账户总览删除重复标题、说明、每日成交结果、生成周期报告、周期报告与执行质量、旧报表归档；组合列只显示Screener、策略和版本，不显示编号及修订说明。当前先完成桌面端，在内建浏览器审核，暂停移动端工作。

Screener 与策略由用户人工配对；同一本地实例内同一对业务 ID 只有一份持续更新的报表。历史回填与收市后增量共用逐日计算流程。每个组合每天按固定检查点选最多三只股票，创建最多三个逻辑 BACKTEST deployment，从选中时刻回测至 RTH 收盘。该功能不依赖研究 Gate、Agent、MCP 或自动 Paper 交易。

本轮新增两项约束：旧报表数据直接删除，不做数据迁移；策略卡片、策略绩效弹窗、PnL页面与新报表共用成交归属账本及绩效计算服务。统一计算是本次开发的前置工作，不能仅给新Report新增第四套算法。

### 审核时需要确认的六项决定

| 决定 | 本方案建议 |
| --- | --- |
| Report 改造范围 | 两个主报表页签重建；删除独立策略表现、周期报告生成及旧归档功能；直接删除旧报表数据，不迁移 |
| 全系统绩效口径 | 四个入口共用逐笔成交、开仓批次归属及统一绩效查询；净PnL默认指已实现净PnL，未实现PnL独立返回 |
| 配置版本 | 创建时冻结策略发布版本与有效默认配置；后续编辑源策略不改变已有组合；首版无配置编辑或换版本按钮 |
| 历史可计算范围 | 只计算具有可验证扫描历史与交易日历的日期；更早或缺失的历史标为不可回放，绝不把缺档当无候选 |
| 回测执行 | 在本地运行；从现有历史执行实现提取共享回测能力，禁止调用 Paper deployment 创建接口替代回测 |
| 绩效解释 | 股票实例独立按默认配置执行后按日汇总；不模拟组合共享资金竞争；使用快照中的参考本金计算日收益 |

## 2 设计依据与当前代码基线

需求来自 [设计Screener自动部署流程](chatgpt-conversation://6acb2d3b-b0e8-83ea-93a3-bfb68bf60535)，参考 [10月12日设计方案](https://chatgpt.com/space/page_729b561460a88191bd9b631399d8e3ef) 与 [原型](https://ati-combination-reports.winglight.chatgpt.site)。本轮10月13日的逐项审核修订优先：系统样式、桌面与内建浏览器、两个页签、固定adapter＋account、期间导航、精简文本与旧报表退役。引用方案的三个页签及旧数据保留建议已被本轮要求替换。方案已确认，按最新的新数据范围实施。

本地 `algo-trader` 检查基线为 `18ed82dee`。通过已打开的 Chrome 查看了最新原型的列表、C1 详情、账户和策略页，也查看了系统当前 `/reports`。系统当前页面显示空列表与无选中报告；这只能证明该次访问的可见状态，不能据此认定后端账本没有数据。下列缺陷来自静态代码检查，实际运行根因要在开发阶段用请求与日志验证。

| 已有代码及位置 | 已核对事实 | 设计影响 |
| --- | --- | --- |
| `frontend/src/router/index.tsx:199` | `/reports` 已有 strategy_spec service 和 reports entitlement gate | 保留路由入口与权限，不另建产品导航 |
| `frontend/src/pages/SpecReportsPage.tsx:302` | 页面共1416行，包含 catalog、period、legacy evaluation、LLM、task/settings 多套状态 | 用两个主报表视图、组合详情与typed query替换整体页面逻辑 |
| 同文件 `:341`、`:365`、`:475` | 周期报告首次加载和目录分别请求；详情请求没有取消或响应身份校验；失败可能保留旧详情 | URL 作为选中身份，查询 keyed by scope/type/id；用 AbortController、请求版本避免串报 |
| 同文件 `:111`、`:181` | 缺失数字可回退成0；月度执行视图取 weeklyTrendReport | 新财务字段可空且带原因；旧执行质量视图退役 |
| `runtime_evaluation_service.py:295` | catalog 从最近200个 period 和200个 evaluation 报告拼装后筛选 | 新组合列表在数据库层筛选、排序与分页；旧目录退役 |
| `runtime_evaluation_service.py:1544` | 默认绩效 scope 依赖 running deployment | 历史范围按实际交易归属查询，已停止或删除的部署仍计入当时绩效 |
| `runtime_evaluation_scheduler.py:44` | 现有 scheduler 按每天固定本地 reportTime 调用、然后睡至次日 | 组合计算新增持久化任务调度与交易日历驱动的补算，不能直接沿用这个日钟 |
| `runtime_evaluation_service.py:1440`、`:1451` | 近期交易日和月末判断只跳周末，没有交易所假日日历 | 组合覆盖与合约session使用有版本的交易日历；实际账户期间按统一美东自然日期，不搬动真实成交 |
| `src/server/routes/strategy_spec.py:180`、`:198` | 报表权限匹配旧路径；GET缓存键只有path/query，TTL30秒 | 显式覆盖v2权限；新报表读禁用该通用缓存或加入认证scope与reportRevision |
| `src/screeners/repository.py:1666`、`:1728` | RESULTS trace 保存 cycleId、cycleAt、rank，多次投影；展示查询取每cycle/symbol最新一行 | 有可利用历史，但最新投影不等于历史检查点当时可见结果 |
| `src/screeners/repository.py:177` | 候选和阶段结果受 retention 清理 | 回放档案独立保存；历史源导入必须验证可用性和覆盖 |
| `src/screeners/runtime_coordinator.py:352` | 可能按配置周期重新评估上次完整上游快照 | 区分 Screener 逻辑扫描与上游快照身份；同一逻辑扫描重试只能计一次 |
| `schemas.py:450`、`service.py:10355` | Screener deployment 请求为 MANUAL/AUTO_PAPER、paperOnly；上限是maxActiveDeployments | 不复用该请求执行报表；每日累计上限需要独立的事务与唯一键 |
| `service.py:1654`、`:11088` | deployment 默认值来自包/版本/manifest/override等有效解析 | 抽出默认配置解析函数并保存来源，禁止前端写死默认值 |
| `ati-shared-sdk/.../execution_templates.py:593` | 默认 backtest initialCash=100000、defaultQuantity=1、next_bar_open、flattenAtEnd=true | 旧原型的10000本金不作为业务默认值；以实际解析结果为准 |
| `ati-shared-sdk/.../workflow_runtime/workflow_engine.py` | 共享 workflow执行能力已存在 | 可复用信号/指标/Risk/EE语义，不另写策略语言 |
| `cloud/backend/src/strategy_studio_service/backtest_runner.py`、`history_execution.py` | 完整历史回测编排与预热边界在Cloud实现；本地spec API无等价组合历史执行接口 | 本地历史适配器是实际新增能力，需要提取共享执行内核及语义对照验收 |
| `src/risk_service/session_calendar.py` | 当前broker日历依赖合约实时liquidHours，明确区分历史cash RTH | 历史日期使用有版本的历史交易日历；实时broker日历不能直接覆盖所有历史 |
| `frontend/src/styles/global.css` 与 `frontend/packages/ui-kit` | 系统主题、DataTable、PanelCard、Typography已存在 | 原型读取系统token；实现复用已验证组件，不复用旧Report状态模型 |

文档中的新增字段、文件、接口都是拟实现契约，不代表当前已存在。本文保存到本地既有 `docs/strategy_spec`，便于与代码一起审核；原参考 Page 和站点不被覆盖。

## 3 新 Report 的信息架构与页面

```text
/reports                         → /reports/account
/reports/account                 核心指标、累计曲线、对账、策略贡献
  ?grain=month&anchorDate=        日/周/月/年区间与定位日期
  &packageId=                    账户内的策略版本明细抽屉
/reports/combinations            组合列表、人工创建、更新、回测天数排序
/reports/combinations/:comboId   唯一持续报表
  ?grain=month&anchorDate=&tab=   期间导航与每日结果/实例/交易/计算记录
  &day=                         当日选择
  &instanceId=                   deployment抽屉；刷新可还原
```

### 账户总览

读取系统当前固定adapter＋account的成交事实，不设计账户、adapter或交易来源选择器。adapterId和accountId作为后端统计、归因和缓存身份，不新增PAPER/LIVE维度。主指标展示已实现净PnL、完整交易轮次、胜率与费用；账户对账包括全部成交，策略贡献只含已归因成交，单列未归因/手工贡献与差异。

页面从两个报表页签和期间控件直接开始，下方为四项指标、累计净PnL、范围与对账、策略贡献表。不显示重复的“报表Reports”、描述、账户交易绩效标题、账户上下文文本及说明计算实现的提示。每日成交结果、周期报告生成与执行质量/旧归档区域删除。

### 统一期间导航

日/周/月/年tag组控制阅读区间；前后箭头按当前间隔移动，日历使用图标按钮，弹窗直接输入年/月并选择日期。日按所选日期，周按周一至周日，月与年按自然区间。账户包含今天截至asOf已发生的成交，标当日进行中；组合只发布已收盘且完整的RTH日结果，未来日期不伪造为完整零结果。周末/假日没有成交时为空；如当前adapter有周末真实成交则按实际日期展示，不自动跳到另一个日期。

前端发送grain与anchorDate，后端按市场时区解析边界并返回resolvedScope及最新可用日期；不向用户提供起止日期输入。日、周、月、年之间切换会重新取指标和曲线。组合详情共享控件，但全历史回测天数始终独立显示；期间筛选不改变组合快照、历史起点或补算目标。

### 账户内的策略贡献

策略表现并入账户总览的贡献表，以策略业务ID聚合，名称仅用于展示。展示版本、净PnL、交易轮次、胜率与费用；“版本明细”在当前账户页面内打开抽屉。没有独立策略表现页、重复指标工作台或周期报告生成动作。

### 组合列表

固定显示BACKTEST计算类型，提供组合搜索、Screener、策略和数据状态筛选。列为：组合、净PnL、Sharpe、回测天数、交易轮次、覆盖、数据状态、自动更新、操作。组合列只展示Screener、策略与版本；编号、唯一报表说明和修订号保留在详情与内部身份，不在列表重复展示；覆盖/目标列保留完成数、目标数和日期，不追加“全历史”。默认按更新时间倒序；回测天数、净PnL与Sharpe支持全量服务端排序，空指标排最后，comboId稳定打破并列。

回测天数是该组合全历史有效 COMPLETE/COMPLETE_NO_SELECTION/COMPLETE_NO_TRADES 日期去重计数。完整零结果计入；WAITING_DATA、FAILED、QUEUED、RUNNING、UNREPLAYABLE不计入。日期范围详情另显示“所选范围完整X/Y日”，不改写全历史天数。累计PnL、Sharpe、交易数量均标明统计完整日期，不悄悄纳入部分日。

“更新全部”先预览已创建组合的补算范围；默认包含自动更新关闭的组合，因为这是人工动作，页面明确说明。定时只处理开启自动更新的组合。自动更新开关和数据状态分两列；负收益不等于失败。暂停自动更新不取消正在运行的任务。

### 创建组合

弹窗必选Screener与已发布策略；名称自动生成。展示解析后的策略快照、执行默认配置、固定规则、历史可回放范围；不提供参数编辑。可选“创建后计算历史”和“收市后自动更新”，默认开启。保存先创建空报表，计算提交失败也能返回已有报表并重试。

相同配对重复提交返回已有组合，不创建新实体、不更新其快照或开关；显示“组合已存在”并提供打开按钮。源对象不可用时保留历史报表，组合状态为SOURCE_UNAVAILABLE，自动更新停止尝试，报表仍可读。

### 组合详情

1. 顶部显示组合ID、Screener与策略名称、冻结版本、BACKTEST、自动更新、最近更新时间、目标截止日和连续完整截止日。
2. 固定规则以紧凑单行展示；默认配置通过折叠详情读取。源对象名称只读，原型没有Screener/策略编辑页。
3. 缺口提示写明哪天、缺什么和恢复动作；区分数据待补、不可回放、计算失败。任务运行时展示已完成/目标日期和可取消动作；已有完成结果始终可读。
4. 净PnL、Sharpe、完整天数、有交易实例比例和交易轮次；曲线展示累计净PnL而非无资金模型支撑的账户收益率。
5. 日期覆盖日历；缺口用文字和图案标识。累计曲线在缺口处断开，不画成零收益或连续无缺档曲线。
6. 明细页签：每日结果、回测deployment、完整交易、计算记录。每日结果包含待算日期；选择当天后在原位置展示当日最多三只股票。
7. deployment抽屉显示选中时间、输入扫描ID、当时排名、累计次数、名额、策略版本、默认配置、预热/交易窗口、数据hash、回测状态、费用和每轮交易。
8. 导出遵守当前筛选范围和报表修订号；完整日期绩效与全部日期状态分文件，避免导出把缺档变成0。

### 全局状态与视觉规范

实际集成沿用系统已有顶部栏与固定adapter＋account上下文，报表不重复增加账户/adapter文本及切换控件。审核原型顶部仅保留系统品牌和模拟数据标识，不增加可操作的非报表页面。正文只显示数据和必要操作，删除用户明确移除的标题与说明。

沿用系统token：`--color-primary:#059669`、`--ati-dark:#07111f`、`--color-background:#f6f8fb`、白色surface、现有text/border token、6/8px圆角、Space Grotesk/Avenir Next/Inter/PingFang字体族。表格密度、PageHeader、Modal、按钮与系统保持一致，i18n沿用已有翻译体系。首版不做新颜色主题切换。

必须设计加载、首次无数据、过滤无结果、读接口失败、无权限、服务离线、缺历史、计算中、取消中、失败可重试和源对象删除状态。数值未知显示“—＋原因”；读失败展示重试，不能呈现成无数据或0。

当前只验收桌面端：主表铺满内容区，不保留旧Report左侧窄历史栏，曲线与对账并排，组合明细在当前页下钻。移动端工作暂停。键盘可操作排序、页签、期间tag、导航和弹窗，Esc关闭并还原焦点，错误用role=alert。

## 4 前端结构与数据契约

拟新增 `frontend/src/features/reports/`：

```text
pages/AccountReportPage.tsx  CombinationReportsPage.tsx  CombinationReportPage.tsx
components/PeriodNavigator.tsx  PeriodCalendarDialog.tsx  ReportMetric.tsx
components/StrategyContributionsTable.tsx  StrategyVersionDrawer.tsx  CoverageCalendar.tsx
components/PnlCurve.tsx  DailyResultsTable.tsx  ReportRunPanel.tsx
components/CreateCombinationDialog.tsx  BacktestInstanceDrawer.tsx
api/reportsApi.ts  contracts.ts  queryState.ts
```

保留React18、React Router6、Redux Toolkit和系统chart库；不额外引入另一套UI。使用现有ui-kit DataTable/PanelCard/Typography与Modal，图表可用已安装的lightweight-charts，按系统样式封装。业务计算由后端负责，前端只格式化；原型中的模拟指标计算仅用于演示。

URL承载筛选/分页/身份，Redux只保存可共享scope和任务状态；列表与详情采用明确查询key。列表请求分页与排序在后端进行，切换filter取消旧请求；切换detail清空前一身份或只保留带旧身份标签的缓存。每个响应返回schemaVersion、scope、revision与generatedAt；客户端拒绝scope不匹配或旧revision覆盖。

短读接口正常请求；长计算返回202。沿用websocketHub发送revision/operation状态失效通知，再按当前query key取新快照。断线时显示状态，重连全量同步；事件携带eventId和sequence。必要时仅任务运行期间以服务端nextPollAfterMs做有限退避兜底，任务终态停止，非持续轮询整页。

数值示例：`{value:null,reason:"INSUFFICIENT_DAYS",unit:"ratio"}`；货币用精确十进制字符串和currency，不使用NaN/Infinity，缺失字段不强转为0。Read DTO严格区分AccountReport、StrategyContribution、CombinationReport，不能靠无约束appendix Record判断报表种类。StrategyContribution是账户内数据维度，不对应独立页面。

## 5 后端边界与计算架构

主入口仍为现有server gateway；组合业务归属strategy-spec-service，实际成交归属账本与绩效查询归属orders-service，扫描档案归属screeners-service，行情读取market-data-service，共享计算语义在ati-shared-sdk。Report只编排查询与组合任务，不拥有另一份实际交易PnL算法。无新增MCP、云研究session或云扣费调用。

```mermaid
flowchart LR
    UI[Report页面] --> GW[本地Gateway]
    GW --> Q[Report查询适配器]
    GW --> CMD[组合命令服务]
    CLOCK[日历调度与启动补算] --> CMD
    CMD --> JOB[持久化逐日任务]
    JOB --> REPLAY[扫描时点回放]
    HIST[Screeners历史档案] --> REPLAY
    REPLAY --> EXEC[本地历史回测适配器]
    DATA[Market Data历史缓存] --> EXEC
    SDK[共享策略与Risk EE语义] --> EXEC
    EXEC --> FACT[回测事实与日结果]
    FACT --> Q
    LEDGER[逐笔成交及开仓归属账本] --> PERF[统一绩效查询服务]
    PERF --> Q
    PERF --> OTHER[策略卡片 绩效弹窗 PnL页面]
```

拟增 `report_query_service.py`、`combination_report_service.py`、`combination_report_repository.py`、`combination_report_schemas.py`、`combination_report_worker.py`、`combination_report_scheduler.py`、`historical_backtest_adapter.py`。API路由可以独立文件注册，不继续扩大现有巨大service类。

### 5.1 当前四个入口为何不一致

以下为本轮静态核对的实际计算路径；它们证明口径差异，不代替生产成交对账。路径以`algo-trader/`为基准，SDK路径单列。

| 入口/实现 | 已核对行为 | 必须替换的差异 |
| --- | --- | --- |
| 策略卡片：`SpecStrategiesPanel.tsx:414` → `specApi.ts:1157` → `/orders/spec-daily-metrics` → `src/orders/repository.py:206` | 读取订单行与entry links，用共享`allocate_order`分配；dailyPnl累加realized减commission，dailyTrades逐订单加1；状态推送在`src/orders/service.py:10605`附近重算 | 查询与推送必须都读统一投影；不再按订单数定义交易轮次；佣金更新也要刷新，不能仅依赖状态变化 |
| 绩效弹窗：`SpecPerformanceModal.tsx:77`、`:90` → deployment列表＋package详情 → `src/strategy_spec_service/service.py:15134` | 同样使用`allocate_order`，但netPnl为realized＋unrealized−commission；交易数/胜率按订单；回撤按已实现毛PnL，而Sharpe按另一套日net序列 | 删除独立汇总循环；净PnL、回撤、交易轮次与胜率均从同一服务取；同一弹窗列表、汇总使用同修订 |
| PnL页面：`src/orders/routes/orders.py:832`附近`_pnl_base_cte`，`:899`、`:1100`、`:1500` | 日历/绩效SQL直接累加`COALESCE(realized_pnl,pnl,0)`，不在此统一扣费用；按策略名称筛选、按订单计数；周末日期移到周五/周一 | 所有日历、图表、统计、overview、明细都改读归属投影；稳定ID筛选；真实成交时间归日，不搬动周末事实 |
| PnL成交明细：`src/orders/routes/orders.py:677` | 开仓价可用时按批次算毛收益，但把券商报告总PnL与毛收益的差额按数量分配；缺价格时整笔按数量分配 | 不把未知差额灌入各策略；逐批次净PnL和费用来自统一账本，券商差额独立对账 |
| 旧通用绩效：`src/orders/strategy_performance.py:140`附近`fetch_fills` | 只筛FILLED订单；直接owner不一致而entry_strategy_ids命中时按owner个数均分数量和PnL | 纳入本次统一，删除均分fallback；部分成交事实也计入；不能由订单平均价冒充逐笔fill |
| 共享归因：`ati-shared-sdk/.../performance_attribution.py:72`与`trade_attribution.py:92` | 前者已有按entry link价格/数量计算、入场费用留入场订单；后者匹配从最新lot向前查找，并容许account未知的候选；缺价格时前者返回None，调用方可静默少计 | 保留有证据的链接，新增逐fill数量归属与质量状态；禁止静默丢失、不按人数均分、不跨未知账户猜配；统一匹配策略及版本 |
| 原始成交：`src/orders/models.py:444`、`repository.py:911` | 已有order_fills，含adapter_execution_id、fill_time、qty、price、费用/币种/乘数；有幂等写入和后续更新 | 复用事实源；不能新建第二份没有必要的成交采集，也不能将父订单、子成交订单和order_fills重复累计 |
| 费用语义：`src/orders/service.py:2886`附近 | 有adapter声明`accounting.realizedPnl.includeCommission=true`的路径 | 接入时明确gross/net与所含费用，禁止无条件再扣一次commission；每个adapter用真实样例验收 |
| 共享OMS：`ati-shared-sdk/.../single_asset_oms.py:629` | 已有Decimal、grossRealized/fees/netRealized和mark校验投影；持仓reducer使用平均成本 | 复用精确数值/费用/mark契约；平均成本状态不能直接替代多owner批次归属，必须与新lot事实做一致性验证 |

弹窗目前还使用浏览器时区建立范围（`SpecPerformanceModal.tsx:58`）；卡片按美东今日，SPEC日桶截timestamp前10字符，PnL按美东转换并搬动周末日期。因此金额算法之外，期间、归日、scope、数据修订也必须统一。

### 5.2 唯一计算链路与职责

```text
adapter成交/费用更新 → 已有order_fills＋订单意图证据
                    → FactNormalizer（稳定fill身份、币种、gross/net语义）
                    → AttributionLedger（开仓lot、消耗分配、费用分配、修订）
                    → PerformanceService（期间、策略/版本/部署/合约聚合、统计）
                    → 卡片 / 绩效弹窗 / PnL所有接口 / Report查询适配器
历史回测fill sink   → 相同Normalizer/计算内核 → 隔离的BACKTEST归属与结果
```

共享SDK中扩展已有accounting/performance_attribution模块，提供纯函数契约与Decimal计算：规范化后的fill处理、lot match、费用分配、交易轮次、日/期间聚合、回撤及Sharpe。不复制到Cloud或本地仓库，不由前端重算。orders-service新增`performance_service.py`、`performance_repository.py`及归属投影更新器，负责真实事实读取、事务与查询；strategy-spec-service解析策略scope后调用它。组合adapter传入模拟成交，使用同内核，但真实和回测仓储及revision完全隔离。

所有接口以服务端已认证的`localScope + adapterId + accountId`隔离实际账本；不增加paper/live维度或账户选择控件。scope身份不全的历史事实进入待核对区，不匹配其他账户。合约必须用稳定instrumentId/contract identity，不能仅用显示symbol或期货根符号匹配；不同到期、行权价、币种不串仓。

### 5.3 PnL归属规则

1. **开仓建立owner。** owner采用稳定`spec-deployment:<id>`，保存当时packageId、versionId、positionGroupId、intent/command、instrument和开仓fill。deployment切版本后新开仓使用新版本，旧持仓收益仍归原版本。名称修改、停止或删除部署不改变归属；保存身份快照和墓碑关联，不按当前running列表寻找历史owner。手工开仓显式MANUAL；证据不足是UNATTRIBUTED，二者不混为某个策略。
2. **平仓继承被消耗lot。** 风控、EE、手工或系统执行平仓只记executedBy/exitReason，收益归原开仓owner。一个平仓fill消耗多个owner时生成多条allocation，按每个lot真实消耗数量与成本计算；不是按owner个数均分，也不是按总PnL的数量比例分毛收益。同一策略多次开仓也保持独立成本。
3. **匹配顺序固定。** 优先使用可验证的fill/lot或positionGroup消耗链接、明确的reduce-only目标与分配数量；校验账户/合约相同、开仓在前、lot尚余数量、close未超配。只有缺少明确目标且完整持仓历史可重建的账户级通用平仓，才按账户＋合约FIFO和稳定fill次序匹配，并记录`matchingBasis=FIFO_RECONSTRUCTED`及policyVersion。已有链接不能因为名字相同被重写；无证据或冲突标UNRESOLVED，不继承现有最新lot优先算法作隐式fallback。券商税务FIFO与策略明确目标不一致时另记broker差异，不能改写策略身份。
4. **部分成交与反向成交。** 每笔有效fill都入账，不要求父订单状态FILLED；部分成交后取消仍保留成交。一笔反向fill拆成旧仓closeQty和反向新仓openQty，费用按真实成交数量拆分；新开仓部分使用该入场意图owner，无意图则手工/未归因。跨日开仓读取期间以前的lot/checkpoint，不能先按阅读日期裁掉成本。成交父子订单只是关联，不再作为额外经济事实。
5. **精确价格PnL。** 对支持的线性合约，`gross = (closePrice − entryPrice) × direction × matchedQty × multiplier`，多头direction=1、空头=-1；数量、价格、费用与汇率采用Decimal。乘数来自有效合约/adapter契约，未知不能一律取1；非线性或特殊结算合约使用明确的共享核算模型，未支持返回原因。缺价/数量/乘数、无开仓历史、归属冲突都不能补0或使用限价冒充成交价。
6. **费用只计一次。** 规范化分别保存grossRealized、fees、netRealized，保留adapter原reportedPnl及`includeCommission`证据。净值已含哪些费用必须明确，不能根据PnL正负推测；语义未知标PNL_BASIS_UNKNOWN。入场费归开仓owner；平仓费按实际消耗数量分配，反向新仓费归新owner；精度舍入剩余按稳定allocation顺序一次分配。费用未知保持PENDING_FEES，authoritative zero才是0。迟到费用修订对应原fill的生效日期及相关轮次，不把旧费用记成今天的交易收益。
7. **券商差额不篡改归属。** 账户的canonical毛PnL、费用、净PnL来自同一allocation全集；券商reportedPnl保留独立比较，只有adapter提供明确费用/汇率/舍入依据才能生成有证据的调整。无法解释的差异返回reconciliationDelta与原因，不自动摊给策略。历史只剩总PnL而没有批次证据时可显示券商参考值，但精确策略归属为null/INCOMPLETE，不能用数量均分宣称准确。
8. **币种与估值。** 原币种金额始终保留；账户基准币种合计使用统一版本的生效时刻FX快照，缺汇率不能直接混加。未实现PnL仅对剩余lot在指定asOf mark估值，返回mark来源/时间/乘数与stale状态；不累加订单存储的多份unrealized。存取款不计交易PnL；funding/利息等非成交收支独立类型展示或按有证据持仓归属，不隐含塞入commission。

必须满足：每个close fill的消耗数量＝各allocation数量之和；每个开仓lot累计消耗≤实际数量；每笔费用＝各归属费用之和；账户canonicalPnL＝策略归属＋手工＋未归因（分别按币种/相同范围/修订）；重复fill回放不改变任何金额。对账恒等式成立不代表归属完整，必须同时检查UNRESOLVED和费用/价格覆盖。任何失败都暴露质量状态，不静默返回少计后的正常总额。

**具体算例。** A开仓10股@100，入场费1；B开仓20股@110，入场费2。明确平掉A的10股与B的10股@120，平仓20股费用3，按消耗数量各分1.5。若都发生在同一期间，A毛收益200、总费用2.5、净贡献197.5；B毛收益100、总费用3.5、净贡献96.5；账户已实现净PnL为`300 − (1+2+3)=294`。B仍持有10股，尚未结束其完整轮次。

完整关闭的A轮净收益197.5；B已平部分按入场费份额1和平仓费1.5计算为97.5，余仓已发生入场费1，故B期间贡献为96.5。B已平部分不进入完整轮次胜率。这区分期间PnL和轮次统计；不能将300按两策略各150或按持仓数量1:2分配。实现验收使用这些确定数值，原型日汇总不代替该测试。

### 5.4 统一指标与期间

| 字段 | 唯一定义 |
| --- | --- |
| grossRealizedPnl | 期间内实际close allocation的价格毛收益及有证据已实现调整 |
| fees | 期间内生效成交费用；入场与出场各一次，包含未平仓的已发生入场费 |
| netRealizedPnl | grossRealizedPnl − fees；四个入口默认“净PnL”均指它，卡片为同定义的今日值 |
| unrealizedPnl | asOf剩余持仓的有效mark估值；独立字段，不能加进已实现净PnL |
| netTotalPnl | 需要时显式命名“累计含浮盈净PnL”；累计netRealized＋asOf未实现，仅适用于同一成本起点且期初浮盈为0；不能把期间netRealized直接加期末全部浮盈充当期间收益 |
| totalPnlChange | 期间含估值变化的绩效＝期间netRealized＋期末unrealized−期初unrealized；首版Report仍以已实现净PnL为主，不用账户权益倒推 |
| tradeCount / winRate | owner＋合约＋positionGroup的一次完整开平轮次，非fill/订单数；部分减仓不提前算完整轮次，反向穿零拆旧轮/新轮；净收益含该轮全部入出场费用，按最终关闭日期纳入轮次统计；净>0胜、净<0负、净=0平，胜率＝胜轮/全部完整轮 |
| filledOrderCount / fillCount | 独立执行统计，去重订单/实际fill数量，不能命名交易轮次；账户tradeCount为归属经济轮次去重计数，一个物理平仓关闭两owner轮次可计2轮 |
| profitFactor | 完整轮次净盈利总额 / 完整轮次净亏损绝对额，分母0或无完整轮时null；按所有轮次重算，不平均策略PF或胜率 |
| dailyNetPnl / drawdown | 同netRealized口径日序列及累计峰谷差，含费用；maxDrawdown返回非负金额；记录缺口，不能用毛PnL算净回撤或称intraday权益回撤 |
| Sharpe | 共享第9节序列与算法；只有明确且版本化的收益分母/完整交易日集合才输出。回测用冻结参考本金；实际账户缺可靠历史收益分母返回null，不复制回测本金或当前权益 |

期间PnL包含当前期间发生的入场费用，轮次净收益包含完整生命周期费用。因此跨日、跨月或有未平仓时，期间净PnL不必等于“本期结束轮次净收益之和”；API分别命名并返回openingFees/openLots与生命周期解释，不能为了表面一致移动或重复扣费。策略卡片dailyTrades改为今日完整轮次；如需执行笔数以fillCount单独命名。

同一服务解析grain/anchorDate为美东日期的半开区间`[fromInclusive,toExclusive)`，保存UTC执行时间；当天返回截至asOf的实时数据及质量，未来区间不置完整0。四个实际绩效入口均按fill的美东自然日期`calendarDate`归日，包含盘前、盘后及周末真实成交，不迁到邻近工作日；迟到费用修订沿用所属fill的生效日期。另保存合约市场日历解析的`marketSessionDate`，用于期货跨午夜session和交易执行证据，不用cash RTH判断其他合约有效性，也不以该字段另改一套页面归日。周/月/年自然区间包含该期间的实际事实；组合BACKTEST按第6节cash RTH的sessionDate归日，响应声明dateBasis。完整无成交日为0，历史覆盖未知为缺口；resolvedScope、timezone、dateBasis和asOf在各实际入口一致。

### 5.5 持久化、修订与查询接口

新核算仅读取升级后新采集的`order_fills`及其订单归属，不补旧事实。以下为设计阶段的可重建投影候选，当前使用共享内核按新成交重放，未新增这些投影表：

| 投影 | 关键约束与内容 |
| --- | --- |
| performance_fact_revisions | 复用adapter_execution_id，保存adapter声明的稳定身份范围、account、源fill/hash、effectiveAt/availableAt、事实修订、gross/net basis、费用/币种/合约；规范fill去重不得随意截ID后缀；跨account冲突隔离 |
| performance_lots | lotId、sourceFill、openingOwner/版本/group、开仓价/数量/时间、剩余量、乘数、关联事实版本；可定位到原始事实 |
| performance_allocations | closeFillId＋lotId＋allocationRevision唯一；消耗qty、gross、入/出费份额、FX、economicOwner、executedBy、匹配证据、quality；activeRevision只计一次 |
| performance_trade_rounds | owner/group/instrument、entry/exit fill引用、CLOSED/OPEN、生命周期净结果、finalClosedAt；记录部分退出与反向拆分 |
| performance_daily / checkpoints | account/owner/version/instrument/sessionDate＋ledgerRevision；金额、轮次、coverage和质量；checkpoint保存未平lots，修订从受影响开仓点重放 |

更新先规范化fill，再在账户＋合约范围内串行事务更新lot/分配/投影与outbox；共享平仓所有owner同步更新。重复事件hash相同幂等，内容冲突形成新修订/告警，不能覆盖成新成交。佣金、成交价更正、撤销、归属修正与迟到早期fill重放受影响序列，原子发布新的ledgerRevision；旧有效revision在重算中可读但标stale，不混合读新旧owner投影。软删除订单不抹去有效fill，撤销成交通过明确reversal事实处理。

内部统一查询契约`PerformanceQueryV2`：固定系统accountScope、scopeKind(ACCOUNT/PACKAGE/VERSION/DEPLOYMENT)、scopeIds、grain/anchorDate或已解析兼容区间、instrumentIds、asOf、ledgerRevision与metricBasis。返回`PerformanceSnapshotV2`：schemaVersion、resolvedScope、ledgerRevision、calculationVersion、coverage/quality、metrics、byDay、contributions、reconciliation；所有财务字段使用十进制字符串/币种，缺失给reason。服务端可提供`/orders/performance/v2/snapshot`、`/contributions`、`/trades`用于统一查询及明细分页，旧路由只保留DTO适配，无独立公式。

| 调用入口 | 改造方式 |
| --- | --- |
| `/orders/spec-daily-metrics`及卡片WebSocket事件 | 统一服务的DEPLOYMENT今日批量查询；带tradingDate、ledgerRevision、calculationVersion；旧dailyPnl别名映射netRealized，dailyTrades映射完整轮次 |
| `/specs/performance/*`及package/deployment详情 | 作为统一查询适配器；服务端一次返回聚合快照，删除N次package请求与前端组合汇总；策略总览包含历史部署且版本归属由lot决定 |
| `/orders/pnl-calendar/{overview,calendar,performance,trades,charts/*}` | 全部委托同服务和修订投影；删除旧CTE/Python双重计算；strategy filter改稳定owner/packageId，name仅展示 |
| `/spec/reports/v2/account*` | 读取相同ACCOUNT/PACKAGE/版本快照；不直接sum原订单、调用旧报告或维护报告专属归因算法 |
| 组合BACKTEST | 同纯计算内核与指标契约，按combo/instance隔离；使用完整有效日版本，仅模拟成交，绝不混入实际账本 |

前端四入口共享`PerformanceSnapshotV2`类型、金额格式化及查询key；全部明确使用netRealizedPnl，浮盈单独命名。旧netPnl/dailyPnl只是有schemaVersion的过渡别名，不能继续把含浮盈总值和已实现净值映射到同一个无版本字段。空值保留null/原因，删除`Number(null)`和`??0`财务默认。旧route可保留以减少调用改动，但查询逻辑必须切到同服务。

响应/缓存/事件键都包含完整scope＋ledgerRevision＋calculationVersion；不同组件同日期、scope、basis、revision应完全相等。卡片收到历史费用修订也重新获取今日/受影响快照；午夜跨日主动切换tradingDate，断线恢复获取完整快照，旧事件不能覆盖新日期。弹窗、PnL和Report日期控件使用相同期间解析；不增加新页签，也不恢复已删除文本/账户控件。

### 5.6 实现顺序与准确性验收

审核后先建立成交归属与绩效内核，再接页面：盘点每种adapter的PnL/费用/执行ID语义 → 用真实脱敏fill样例建立确定账本 → lot/费用/修订服务 → 四入口一起切换 → 删除旧计算分支。上线只保留一份有效计算服务；短期对照旧结果用于发现差异，不把旧报表数据导入或保留两套长期算法。无法恢复的旧成交成本标覆盖缺口，不编造精确归属。

必须用共享黄金样例＋各adapter原始执行样例验证：

1. 第5.3节A/B不同成本共享平仓，毛收益200/100、净贡献197.5/96.5、账户294；B余10股，已平部分不算完整轮次。
2. Risk/EE/手工退出、部分成交后取消、同策略多次开仓、跨期入场、先部分退出后最终关闭、一次反向穿零；归属不随执行者/当前版本/部署状态改变。
3. 四入口同account、日期、策略scope、ledgerRevision的金额和完整轮次相等；相同owner集合的卡片DEPLOYMENT之和与弹窗/Report一致，不能拿仅运行中的卡片与含已停止部署的历史总额比较；全账户另含手工/未归因而非仅策略之和。
4. 多头/空头、股票/有乘数期货、不同到期合约同根符号、不同adapter/account同执行ID互不串账；不支持的核算模型有明确原因。
5. includeCommission=true/false、入场/出场费用、迟到佣金、authoritative零费用、手续费币种不同、缺FX与舍入尾差均正确且只扣一次；券商未知差额不分摊策略。
6. 重复/乱序/迟到fill、成交更正/撤销、父子订单重复展示、服务崩溃重放只发布一份有效修订；金额与allocation数量守恒。
7. 美东午夜、DST、期货session、周末实际成交、月末跨期持仓，各入口期间与日归属一致；无mark/缺成本不回退0。
8. 单策略亏损被另一策略盈利掩盖时，轮次胜率仍按各轮净值，不能按该日净正负决定；已实现净回撤、Sharpe使用明确的同口径序列。
9. 实际fill与回测相同输入在共享内核得出相同归属金额；读取回测、创建组合或重算不改变实际账户；同时验证SDK的Cloud消费者。

原型保留当前两页签桌面布局和模拟数据，用于交互审核；真实计算准确性由上述业务样例与对账验证。上述基线记录来自设计评审阶段；当前实现状态以本文开头为准。

### 回测能力的真实新增范围

现有本地Screener自动部署是Paper运行能力。报表中的deployment定义为 **历史回测逻辑实例**，对应独立 `report_backtest_instances`；其executionKind=BACKTEST、runId和combo/day关联，永远不能启动broker runtime。页面保留deployment术语，但接口返回实体类型与来源。实际运行系统原有`spec-deployment:<id>` owner保持；回测使用独立命名空间`report-backtest:<instanceId>`，不写入orders_service真实账本。

从Cloud现有回测实现提取可运行的历史执行内核到共享SDK，剥离Studio仓储、research/Gate、credit、remote worker与云服务依赖。本地adapter注入策略快照、行情provider、费用模板、交易日历、结果sink。复用共享workflow、指标、Risk/EE和fill语义；不得复制完整Cloud目录或自写一套信号策略。提取后需要同时验证Cloud消费者与本地消费者。

创建选项返回capabilities与reasonCodes：已发布、可解包、instrument可覆盖、历史数据可提供、节点可因果回放才允许计算。首版优先打通已有确定性workflow；ML或外部Agent策略只有具备当时可用信号/模型档案及对应历史内核时才能启用，否则在选择器中显示不可回放原因，不能静默换成其他策略。该能力范围需纳入开发验收。

### 默认配置解析

抽取现有有效deployment解析逻辑供Paper和历史adapter使用，记录每个字段的来源、源版本、SDK和引擎版本。系统填symbol、executionKind、selectedAt、sessionClose，其余策略/Risk/EE/数量/费用/fill参数从有效默认值快照解析。回测专用参考本金采用已选backtest模板的initialCash；默认模板当前是100000，不能取当前账户权益。原型注明该数字为默认模板示例。

策略入场窗口和指标预热照常生效，selectedAt只是最早启用边界。当前默认next_bar_open意味着检查点选中后不能在此前已形成的bar上开仓；必须在因果signal时钟之后的可用bar执行。预热数据只产生指标、不产生订单。只读取选中instrument所需行情及策略声明的依赖instrument/timeframe，不扫描所有候选的行情；如依赖前日数据，按编译history requirement读取并显示，不能硬截为同日后导致指标错误。

回测到真实历史RTH sessionClose；默认flattenAtEnd按共享fill/费用模型结算，并记录terminal_reason=RTH_END。收盘数据缺失或没有合法终止价格则该日待补，不以最后任意价格虚构平仓。策略结束前未能预热就绪的实例标NO_EXECUTABLE_WINDOW与原因，可在数据完整且行为确定时成为完整零交易实例。

## 6 可回放的扫描档案

不能只用screeners_candidates当前表或RESULTS每股最新投影，也不能把session runId当独立扫描ID。新增轻量不可变`screeners_scan_cycles`与`screeners_scan_rows`，记录：

| 记录 | 核心字段 |
| --- | --- |
| 扫描周期 | screenerId、sessionDate、logicalScanId/cycleId、definitionRevision、scheduledAt、observedAt、completedAt、availableAt、status、sourceSnapshotId、sourceObservedAt、inputHash、rowCount、coverageReason |
| 候选行 | logicalScanId、instrumentId/symbolKey、symbol、原始rank、eligibility、fields快照、当时可用时间、rowHash |
| 当日覆盖 | 日期与有效扫描窗口、计划周期数、完整/空/失败/部分数量、历史留档起点、覆盖结论与数据版本 |

status分COMPLETE、COMPLETE_EMPTY、PARTIAL、FAILED。完整空扫描必须有周期头和rowCount=0；没有记录绝不是空扫描。availableAt是真正可被消费的提交时间，observedAt是观察时间；不能把未来补齐字段或重排结果倒填到旧availableAt。一个周期原子提交完整排序，异步字段完成时提交新修订及其真实availableAt。

计数使用不同logicalScanId，重试、重读、通知重复、同周期重复行不加次数。当前Screener按配置节拍重新评估缓存快照时，只有当时有效、未过期的源数据且成功完成筛选才构成新逻辑扫描；保留sourceSnapshotId以解释扫描次数，不能凭换receivedAt制造上游新观测。

已有RESULTS历史可导入：利用cycleId、created_at、rank和revision保留原事实；只有能证明整轮完整与当时可用名单的日期才可计算。无法恢复的日期保留UNREPLAYABLE，不生成今天筛选条件下的历史名单。历史扫描档案独立于trace retention，已被组合引用的输入受保留策略保护。源数据修订必须有显式revision和修订原因。

### 每日选股算法

使用有版本的历史cash-equity RTH日历，保存来源、sessionOpen、sessionClose、timezone和日历hash；节假日、半日市、DST都由该来源确定。现有broker近期liquidHours用于运行风控，不能替代历史日历。查询历史日历不可用时等待CALENDAR_UNAVAILABLE。

```text
for t in sessionOpen + n * 20分钟, t < sessionClose:
  visible = 本交易日 availableAt <= t 的有效逻辑扫描修订
  repeatCount[instrument] = 包含instrument的不同有效logicalScanId数量
  current = 截至t最新COMPLETE/COMPLETE_EMPTY输出
  若current来源不满足冻结的时效约束 → 数据缺口，停止该日发布
  eligible = current中repeatCount >= 3 且本组合本日未选出的股票
  沿用当时rank稳定排序
  事务占用剩余名额，最多取 min(3, 3 - usedSlots)
  保存selectedAt=t，扫描引用、rank、repeatCount、slot与快照
```

盘前有效扫描可按参考方案参与当日累计，选中只在RTH检查点。Screener原有scanWindow决定计划输出范围，不改其扫描频率。首版时效约束取Screener已保存的scan cadence/TTL或source有效期；若历史没有这些证据，该检查点标不可验证而不是无限重用旧名单。完整空名单会清空current，不能继续使用之前非空名单；失败扫描不替换完整名单，但使相应覆盖待验证。整个日的相关扫描窗口达到名额上限之前必须满足可验证覆盖，之后的扫描不影响既定选择，可记录不需要消费。

09:30/09:35/09:40出现3次的股票，09:50检查点仍在最新完整名单且排名与剩余名额允许时，selectedAt=09:50。次数不要求连续；未选股票重新出现后继续当日累计；已选股票当天不重选。失败或零交易不释放名额。不同组合互不占用名额；下个交易日可再次选择同股。

## 7 数据模型与一致性

使用现有MySQL及SQL migrations，不引入新的数据库；精确货币采用DECIMAL，JSON只存证据和配置。组合本身承担报表身份，无需再造一个通用report表。

| 表 | 身份与约束 | 保存内容 |
| --- | --- | --- |
| report_combinations | PK comboId；UNIQUE(localScope,screenerId,strategyPackageId) | 冻结version/bundle/hash/config、配置来源、参考本金、ruleVersion、autoUpdate、状态、revision |
| report_combination_days | UNIQUE(comboId,sessionDate)；activeRevision指针 | 目标日期、覆盖状态、当前有效日版本、lease/fencing、连续截止信息 |
| report_combination_day_revisions | UNIQUE(dayId,revision) | scanInputHash、calendarHash、marketDataHash、snapshotHash、engineVersion、状态、日PnL、完整轮次与指标事实 |
| report_backtest_instances | UNIQUE(dayRevisionId,slot)、UNIQUE(dayRevisionId,instrumentId)、CHECK slot在1..3 | selectedAt、次数、rank、状态、runId、策略/配置hash、扫描证据 |
| report_backtest_results/trades | UNIQUE(instanceId,resultRevision/tradeId) | 执行事实、入出场、数量、费用与净PnL、数据hash；不写运行订单表 |
| report_operations / report_operation_days | operationId；同组合同输入日期合并 | 请求幂等key/hash、kind、计划日期、逐日状态、进度、错误、attempt、nextRetryAt |
| report_outbox | eventId唯一 | 事务发布后发revision/status通知；消费者按id/sequence去重 |

strategyPackageId为稳定策略身份，versionId为冻结版本；不是策略名或deploymentId。localScope由已认证本地实例/用户上下文生成，客户端不能任意指定。

报表日状态：PENDING → QUEUED → RUNNING → COMPLETE / COMPLETE_NO_SELECTION / COMPLETE_NO_TRADES；旁支为WAITING_DATA、FAILED、CANCELLED、UNREPLAYABLE。计算operation状态与日覆盖、autoUpdate三者独立，UI不把paused与failed混成一个枚举。

按combo/day数据库事务占用1..3名额，数据库锁是约束，不靠asyncio.Lock。worker使用lease、heartbeat、递增fencingToken；过期worker不能发布。实例逻辑ID先生成并持久化，再提交执行，执行端按run input hash幂等，崩溃后可认领原任务。手工与定时并发时，合并重叠日期，已完成同hash日直接复用；operation返回joined/reused信息。

普通重试沿用原selection与instanceId。候选输入修订需要新dayRevision重放；每个有效revision最多3名额，旧实例保留用于审计，不能与新结果相加。行情修订复用selection并生成结果修订。新日版本在全部所需实例成功且覆盖完整时原子切换activeRevision和报告revision，重算全期投影；刷新期间显示旧修订并标“重算中”。失败不会删除旧有效结果，但当旧输入已确定失效时指标标stale并从可信完整覆盖中排除。

取消operation仅停止未开始任务并对运行实例发协作取消；已完成日期保留。暂停autoUpdate只影响未来自动提交。首版不提供删除组合，以免重复创建改变唯一报告身份。

## 8 历史回填与调度

创建组合时freeze历史起点（最早可靠留档日）和snapshot。首次回填生成起点至最近已收盘日的完整目标日期集，不能只挑有候选的日期。不可验证的日期显示缺口；新组合0天、指标为空。源历史起点早于可靠留档时显示“早期历史不可回放”，可供用户决定是否继续计算可用范围。

每日实际RTH收盘＋5分钟提交增量。业务截止时刻仍为收盘，5分钟只是落地缓冲。服务启动/恢复也扫描已创建且autoUpdate开启的组合，补所有遗漏、失败和已知修订日；人工更新不受autoUpdate开关限制。新日期与历史缺口一起计划，不能仅查询date > lastSuccess。

计划器每分钟检查已到期任务，MySQL记录UNIQUE(comboId,targetSession,triggerKind)及计划版本，多个service实例也只提交一次。worker默认低并发（建议2个单股任务），按市场数据provider限流，共享相同instrument/date/timeframe/dataHash的缓存；重复或相同错误用退避，不无限热循环。运行内不发起live broker订单。

组合第一次人工历史任务完成前，自动调度可补齐同一目标集但不能改变起点/快照；日任务已存在即合并。WAITING_DATA保留nextRetryAt和明确原因；UNREPLAYABLE没有可修复输入时不反复自动重试。报告更新时间、最近完整日期与连续完整截止日分别返回。

## 9 统计口径

本节使用第5.2—5.5节共享计算内核；只是BACKTEST完整日集合与参考本金的特定参数，不另写Report计算算法。实际绩效与回测共用gross/fee/net及交易轮次定义，数据scope分别隔离。

以有效完整日版本为唯一事实源。`P_d = Σ该日有效实例NetPnL`，`r_d = P_d/C`，`Sharpe = sqrt(252) × mean(r_d)/sampleStd(r_d)`，无风险收益为0；C从组合默认回测快照取。完整无候选/无交易日以0进入序列，缺档和失败不置0；主PnL、Sharpe、交易轮次都使用同一个完整日期集。

少于2个完整日期或标准差为0时Sharpe返回null及原因；不显示0或Infinity。缺口存在时同时显示coverage X/Y和“仅完整日期/样本不连续”提示，年化数字不做研究资格结论。最大回撤为完整日累计净PnL峰谷差，非账户intraday drawdown；有缺口时声明该口径。增量或修订后从有效全序列重算Sharpe/回撤，不能平均个股或operation指标。

有交易实例比例 = 完整日期内有至少一轮完整交易的成功实例 / 完整日期内成功实例数；分母为0显示不可计算。完整交易轮次使用entry-exit归并后的净结果，部分成交、未平仓、取消订单不是完整轮次。PnL减入场和出场费用、默认slippage/fill已计入成交价格，不能再重复扣减滑点。

第一版是独立单股实例结果聚合；三只股票各自的现金/数量规则不会构成共享组合资金约束。参考本金用于归一化，不是三只股票共用的真实账户。因此详情明确标“独立实例汇总”，只展示累计净PnL，不宣称可直接复制到账户的投资组合收益。

## 10 API 契约

新接口采用已有gateway透传路径 `/spec/reports/v2`，上游同路径；不再复用旧`/spec/runtime/reports/{report_id}`承载不同DTO。gateway继承身份、entitlement、demoMode和错误格式，新增组合写操作需要reports及screeners对应权限。长请求只提交操作，无同步长回测。

| 方法与路径 | 行为 |
| --- | --- |
| GET /options | 策略稳定ID/发布版本、Screener、capabilities与不可用原因；账户上下文从系统解析 |
| GET /account?grain=&anchorDate= | 当前固定adapter＋account的指标、曲线、对账；后端解析期间边界 |
| GET /account/strategies?grain=&anchorDate=&sort=&direction=&cursor=&limit= | 账户内策略贡献；服务端排序分页 |
| GET /account/strategies/{packageId}?grain=&anchorDate= | 账户内策略版本明细，不新增页面 |
| GET /combinations?q=&screenerId=&strategyId=&dataState=&sort=&direction=&cursor=&limit= | 列表和全历史回测天数；executionKind固定BACKTEST |
| POST /combinations/preview | 解析并返回将冻结的策略/默认值/hash、历史范围和缺口 |
| POST /combinations | 人工创建；201新组合，200已有组合，409预览源版本变更 |
| GET /combinations/{comboId}?grain=&anchorDate= | 当前有效修订、所选期间指标与日期覆盖 |
| GET /combinations/{comboId}/days 或 /instances 或 /trades 或 /runs | 服务端筛选、排序、分页；details读固定reportRevision |
| GET /combinations/{comboId}/instances/{instanceId} | 单实例配置、选股证据、交易事实 |
| PATCH /combinations/{comboId} | 仅autoUpdate，带expectedVersion；冲突409返回最新版本 |
| POST /combinations/{comboId}/runs/preview | HISTORY/INCREMENTAL/RETRY计划、范围、数据缺口和estimatedWork |
| POST /combinations/{comboId}/runs | 202 operation；自动或人工共享同一command service |
| POST /combinations/runs/preview 和 /runs | 人工批量操作，只处理已创建组合，返回每组合operation/error |
| GET /operations/{id}、POST /operations/{id}/cancel | 状态与协作取消 |
| GET /combinations/{comboId}/export?grain=&anchorDate=&reportRevision= | 当前期间CSV及覆盖元信息；读指定修订，过期返回409可重新导出 |

grain为day、week、month或year，anchorDate为日期定位点；由后端解析市场时区及真实交易日历边界，响应返回from/to作为已解析结果。账户身份从当前系统上下文解析为adapterId＋accountId，客户端不通过报表控件切换。没有PAPER/LIVE请求参数，也没有新周期报告生成或旧归档API。

写请求携带Idempotency-Key；同key同body返回原结果，同key不同body返回409。创建preview返回snapshotToken与源hash，create验证源未变再冻结，不接受客户端提供的财务配置。操作预览token有期限，提交时已完成日变化可合并但源hash变化返回重新预览。

gateway的报表entitlement路径判断必须覆盖`spec/reports/v2`，不能仅依赖前端FeatureGate。新报表与operation默认跳过现有path/query通用30秒缓存；需要缓存时，键包含认证localScope、系统adapterId＋accountId、grain/anchorDate、查询条件、schemaVersion和reportRevision，并在日版本发布后失效。禁止不同用户scope或不同revision共享读响应。

```json
{
  "schemaVersion": 2,
  "comboId": "C1",
  "executionKind": "BACKTEST",
  "reportRevision": 7,
  "scope": {"grain": "month", "anchorDate": "2026-10-12", "from": "2026-10-01", "to": "2026-10-31", "lastClosedSession": "2026-10-12", "timezone": "America/New_York"},
  "coverage": {"completeDays": 6, "targetDays": 8, "gapDays": 1, "pendingDays": 1, "unreplayableDays": 0},
  "lifetimeBacktestDays": 6,
  "metrics": {
    "netPnl": {"value": "348.00", "currency": "USD"},
    "sharpe": {"value": 12.13, "reason": null},
    "tradeCount": 15,
    "referenceCapital": {"value": "100000.00", "currency": "USD"}
  },
  "calculationBasis": "COMPLETE_DAYS_ONLY",
  "autoUpdate": true
}
```

错误统一 `{code,message,retryable,details,requestId}`：SOURCE_UNAVAILABLE、INPUT_CHANGED、CALENDAR_UNAVAILABLE、SCAN_HISTORY_UNREPLAYABLE、MARKET_DATA_INCOMPLETE、UNSUPPORTED_REPLAY、OPERATION_CONFLICT等；财务字段未知不由前端补0。上述数字仅契约示例。

## 11 旧 Report 直接删除与开发验收

按用户要求，旧Report数据直接删除，**不迁移、不导入新报表、不保留旧归档**。审核后实施时先停止旧报表scheduler、生成/LLM评估任务及相关写入，再直接删除旧period/evaluation报告、报表专属任务记录、调度执行记录、文字评估与生成文件；移除旧报告列表、Scheduled Runs、Settings和生成入口。已确认的专属表为`spec_runtime_period_reports`、`spec_runtime_performance_reports`、`spec_runtime_report_task_runs`、`spec_runtime_report_schedule_executions`；停写后删除数据并在移除消费者时删除专属表/初始化代码。旧reportId深链接返回已退役状态并进入新账户总览，不恢复旧报告。原型的这些区域与模拟旧数据已删除；本轮没有执行真实数据清理。

删除范围为旧报表产物和仅供其使用的旧缓存/设置。`spec_runtime_daily_performance`等旧计算投影在消费者切换后直接删除并由统一账本重建；`spec_runtime_evaluation_settings`中的报表专属项删除，共享配置按依赖逐项处理。原始`orders`、`order_fills`、真实费用/币种、funding事实、开仓归属证据、position groups及部署版本身份是准确计算的依据，保留并读取，包括已停止deployment。运行风控使用的baseline和非报表配置不属于旧报表产物。新绩效投影从这些原始事实重放，不从旧Report或旧日统计迁移数字；无法恢复的事实显式标缺口。组合结果独立存储。旧报表删除完成后不提供旧归档回退，代码回退不恢复被删除的报表。

| 开发阶段（审核后） | 完成条件 |
| --- | --- |
| P0 统一实际绩效 | 第5节fill/lot/费用/归属/修订与统一查询；adapter样例对账；卡片、弹窗、PnL、Report同口径，删除旧算法 |
| P1 契约与Report重建 | 新DTO、日历provider、扫描原子归档、默认值freeze；两个页签、期间导航/可输入年月日历；旧报表直接删除；确认回测内核提取范围 |
| P2 单日回测 | 一组合一天真实输入→选股→本地共享内核→费用/交易/日汇总，全程无运行订单写入 |
| P3 历史与修订 | 多日回填、零结果/缺口区分、activeRevision替换、指标与回测天数一致 |
| P4 增量恢复 | 收市+5分钟、启动补算、并发去重、worker崩溃/取消/断线恢复与限流 |
| P5 回归发布 | Cloud/SDK与本地语义对照、四入口同修订/同scope一致、完整归属对账与报表权限、实际绩效不被回测污染、旧报表删除且无旧写入 |

### 必须通过的业务场景

1. S1+A重复创建返回同报表；S1+B、S2+A各自独立身份和每日名额。
2. 同扫描重读/重试、候选重复行不增加出现次数；第三次出现早于检查点不提前交易。
3. 异步字段或排序晚于检查点可用时，过去的选股不读取未来投影；完整空扫描终止旧名单资格。
4. 每日累计最多三实例，失败/零交易不释放名额；选中记录崩溃重试保留时刻和身份。
5. 半日市、DST、节假日来自可信日历，16:00不是全历史硬编码。
6. 完整无候选/无交易日计入回测天数；缺扫描/缺行情/失败不置0；所有列表与详情数字来自同修订。
7. 09:50 selectedAt的warmup订单数为0，实际交易仅在因果启用后、收盘前；费用/terminal平仓符合默认模型。
8. 10月8日缺口且10月9日完成，下次仍计算8日和新增12日；暂停自动时人工可一次补四日。
9. 两worker与人工/定时同时执行，只有一份日有效结果；过期worker不能覆盖新修订。
10. 候选修订重放最多三名额，旧新结果不相加；行情修订不改变原选中时刻。
11. null财务值、请求乱序、列表filter切换、期间导航和同ID不同reportKind均不串报；月末/闰年/跨年日期定位正确。
12. 当前adapter＋account历史绩效包含已停止部署，未归因贡献可对账；新增回测不改变实际账户账本。
13. 源策略升级后旧组合继续冻结版本；不支持历史回放的策略显示原因。
14. 创建/查询/计算/导出正确继承权限，demo模式不可提交真实任务，运行任务断线重连可恢复。
15. 账户内无账户/adapter/交易来源切换、独立策略表现、周期报告生成、每日成交结果或旧归档区域；组合列无编号/唯一报表/修订说明。
16. 日/周/月/年切换、前后导航和日历图标刷新同一报表范围；年/月直接输入有效，非法月份提示，累计回测天数不随阅读期间改变。
17. 第5.6节统一PnL验收全部通过；缺归属/费用/成本不补0；已停止/切版本策略历史不丢失，风控平仓归原开仓owner。
18. 旧Report表、文件与调度产物直接删除，无旧报表导入任务；原始成交事实保留，新投影由真实fill重放，四入口不再读取旧日统计或各自重算。

## 12 原型审核路径

独立原型位于 `new_proj/ati-reports-review`，在内建浏览器进行桌面审核，使用模拟数据与系统样式token。它包含两个报表页签、日/周/月/年与前后导航、年月可输入的图标日历、账户策略贡献、组合创建去重、回测天数排序、详情四类明细、选股证据、缺口补算、多日增量、首次回填、失败重试、取消及状态演示。

建议按顺序审核：账户总览期间导航与年月定位；组合列表→C1缺口与新增日期→当日选股与deployment→计算记录；C3关闭自动后的四日人工补算；C4首次回填；创建相同Screener＋策略的重复配对提示。检查系统样式、桌面数据布局与操作清晰度。当前已通过26项原型交互检查。

原型里的行情、成交、PnL和操作耗时均为示例。实现阶段必须接真实数据验证因果回放、覆盖和成本，不能把原型演示检查当作后端验收。用户确认本方案后，再按上述阶段开始业务开发。
