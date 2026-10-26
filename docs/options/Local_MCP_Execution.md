# 本地期权执行 MCP

Studio MCP 负责策略研究、筛选、外部 AI 分析和保存研究组合。
`ati-options-local` 负责本地导入、复核、计划及账户交易。两者使用各自已有身份，
不让 Cloud 服务直接操作本地券商，也不把研究结论当作交易授权。

本地入口：`POST /options-api/v1/mcp`，经 Local Gateway 的现有登录和许可校验。
支持 MCP initialize、tools/list、tools/call、resources/list/read、ping 和 stateless DELETE。
执行指引资源为 `ati-local-options://execution/instructions`。

## 客户端连接

Codex 可注册标准 stdio 连接；启动命令不包含凭据：

```bash
codex mcp add ati-options-local -- /usr/local/bin/docker exec -i -w /app \
  algo-trader-backend python scripts/mcp/options_stdio.py
```

工具调用超时设为 150 秒。stdio 进程在现有 backend 容器中读取本地 `.env`，
经原 `/api/login` 获取本地访问令牌。令牌只在进程内存中使用。
认证失败保持失败；只有明确的 HTTP 401 才重新登录一次。
超时、5xx 和业务拒绝不自动重新发送交易命令。

按照 [OpenAI 官方 MCP 配置说明](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)，
新增服务器后，客户端须刷新 MCP 连接，才会在当前会话工具目录中出现新工具。
`codex mcp get ati-options-local` 只证明已注册；真实握手和工具调用另行验证。

## 操作顺序

跨次行为遵循共享 [期权 MCP 操作约定](../../../ati-shared-sdk/docs/options/mcp-operating-contract.md)。
当前工具 schema、服务端状态与 `allowedActions` 优先于旧文档和历史验收记录。

1. 使用系统当前绑定账户，不重复要求用户选择或擅自切换。`context` 可用于确认
   PAPER/LIVE 身份；具体金融动作由原生执行入口再次核对当前账户。
2. 在 Studio MCP 完成有证据的模板研究、筛选与 selection 保存。
   研究、导入、草案、模型估值和定价准备无需先调用 `account_readiness`、`limits`、
   `preflight` 或激活账户；旧执行策略或旧限额不能阻塞这些独立工作。
3. `cloud_selections` 按游标读取待导入项，`import_selection` 或 `receive_import`
   接收已有定义，再用 `review_import`、`accept_import` 建立本地草案。
   `import_reference` 保留原 Studio/Local 参考和时钟；`import_history`、`market_history`
   绑定实际合约及精确版本，保留覆盖不足。到期合约须重新筛选，不改写原经济腿。
4. 读取 `templates` 与 `algorithm_options`，按服务真实可用条件选择算法。
   盘前使用可用的盘前盘后标的行情与原生期权模型估值拟定开仓、SL、TP，保留
   IV、利率、股息、日历、来源时钟及研究状态；开盘后按实际期权报价、价差和 Greeks
   重新核对。模型能力缺失时记录具体缺口，不把旧期权报价冒充当前执行价。
5. 使用本次用户授权的资金、亏损上限、数量、费用、时段及规则；历史测试数值
   不是通用默认。`recommend_algorithm` 只保存建议，须实际采用可用 proposal
   或明确支持的 `exit_profile`。用 `save_plan` 直接保存并回读当前计划及算法。
   此路径不要求另行 `review_plan`、`prepare_plan` 或 `confirm_plan`。
6. 获准执行后调用 `start` 或 `daily_first`。原生账户准入与入场检查自动处理合格的
   同账户连接代次更新；没有独立账户对账前置。实际策略期限、资金、持仓、活动占用、
   Guardian、writer 和券商保护仍须满足，不能伪造许可或修改限额来绕过。
   `account_readiness`、`limits`、`preflight` 用于相关执行诊断或用户明确要求的检查；
   单项执行阻塞不暂停其他研究、导入和定价准备。
7. 通过 `round`、`execution`、轮次 `reconciliation` 验证真实订单、成交、持仓和费用。
   `start` 受理不是成交。控制前读取 `control_context`；按已有授权使用 `reprice`、
   `revise_prices`、`tighten`、`cancel`、`close` 或 `emergency_close`。
   `stop_entries` 仅停止后续开仓，不替代持仓退出。
8. 保存研究范围与事前选型理由，结束时用 `funnel`、`performance`、`execution_issues`
   复盘。未成交不算完成一轮，缺失费用或财务证据不能记为零。正常账本、轮次对账、
   交割与费用归属继续保留。需要收取既有原生事件时，管理员使用 `sync_journal`，
   保留捕获的 head 和逐页进度，不允许传入伪造金融事实。

以上业务名称均有 `local_options_` 前缀。目录另含账户切换及依赖诊断的
`local_broker_` 工具；以实际 `tools/list` 为准。
其中 `local_broker_stream_diagnostics` 是无参数的管理员只读诊断。它通过既有
Runner connection 快照，在适配器凭据边界内计算期权 `stream_identity`，并返回
小写 feed、固定 `ALPACA_OPTIONS_V1BETA1` endpoint 类型及已建立上下文的检查结果。
身份算法与 Cloud stream-owner 一致：SHA256(RFC8785([API key ID, lowercase feed]))；
不返回 key ID 或 secret，不连接、订阅、重连或建立新账户上下文。仅同 endpoint/feed
的身份相等才能证明同一 key/feed；身份不相等不能排除多个 key 共享供应商限额。
诊断不提供行情或入场授权，也不是研究、准备或交易的新增前置。既有上下文不可用时
明确返回 `UNAVAILABLE` 与原因，不把旧代次冒充当前。
每个工具只映射到一个既有业务路由，不能传入任意 URL 或调用私有券商端点。
工具输入 schema 来自同一 REST 校验模型；所有 mutation 必须提供
`idempotency_key`，原命令中的 CAS、review hash、账户代次及规则均保留。
未知结果先读持久状态，再决定是否以同一键、同一内容恢复；不能换键盲重发。

管理员可对同一 PAPER 账户调用 `retire_unsent`，使用当前连接和原轮次 CAS，
由 Risk/Orders 在原命令已过期、无 Runner 发送记录、券商关联、原生状态、成交及
其他同会话订单组的严格证据下，永久撤销原未发送命令并释放未使用占用。
保留原命令及撤销证明；出现任何发送或敞口证据即拒绝，必须执行原生对账。
此结果是本地 `CANCELED`，不能记作券商撤单、成交或交易平仓。

Gateway 使用共享工具注册表区分读取和修改权限，不接受调用方声明 readOnly。
账户限额及模板安装仍要求本地管理员；MCP 不扩大原业务权限。
没有新增账户认证门槛，也不自动更改现有交易开关或账户绑定。

## 可复现验证

在 Local backend 容器的 `/app` 运行：

```bash
python scripts/validation/verify_local_options_mcp.py \
  --output data/options/acceptance/local-mcp-verification.json
python scripts/validation/options_all_baskets_preflight.py \
  --output data/options/acceptance/all-baskets-mcp-preflight.json
```

第一项通过真实 stdio MCP 握手、发现和只读调用；第二项通过 MCP JSON-RPC
分页读取全部非归档本地组合，并逐一调用预检。结果仅为逐项观察，非原子快照。
第二项退出码 2 表示存在阻断/未知或没有组合，不能把它解释成订单失败。
预检始终 `execution_authority=false`，不会激活 Risk、确认计划或下单。
原生资金与持仓证据、独立 Risk 复核、Guardian 发单就绪及券商受理仍须沿原执行流程验证。

## 账户功能边界

独立账户对账的 Local REST、MCP 和 Risk 命令已移除。历史 `RECONCILE`
回执及数据库枚举仍保留用于读取既有记录，不提供新的执行入口。
正常资金、委托、成交、持仓与归属账本，以及每轮交易的对账和绩效投影继续保留。
以下日期快照记录当时的行为，不是当前需要重做的操作步骤。

## 执行会话策略配置与恢复

`account_snapshot` 是当前绑定账户的资金、仓位及未完成订单观察，不是账户对账
流程。默认 `refresh=false` 读取已有原生证据；明确 `refresh=true` 时由既有 Account
服务采集当前证据。调用前后校验同一当前账户与代次，保留源时钟和拒绝，不激活策略、
切换账户或授予执行权限。仅在诊断或明确观察需要时调用，研究和准备不依赖它。
原生读取失败时，错误保留固定 `resource_kind` 分类，诊断日志另保留错误类型及 HTTP
状态；不记录 URL、query、账户/订单标识或响应正文，404 不转换为空仓或空记录。

2026-10-26 的原生观察定位到历史 `FILL` 辅助订单详情返回 404，曾被统一映射为
broker 不可用并中断整个当前资金/仓位快照。修复限定于现金成交辅助解释的
`ORDER_DETAIL` 原生 HTTP 404：保留原 activity 证据，该条仍为未知，不生成现金
成交证明、不缓存缺失或推断它属于期权，继续读取其他证据。
快照以非阻塞 `advisory_quality_reasons=CASH_EXECUTION_ORDER_DETAIL_UNAVAILABLE`
保留该次采集的缺证；不将 `executions_complete` 改为 true。
Risk 仍须逐订单/成交精确匹配现金证明才可更新资金占用；缺失证明不能释放 claim。活动记录页、当前
仓位/挂单、生命周期合约及其他状态码失败保持拒绝，不能套用此特例。

重载后的首次真实采集还暴露了历史现金扫描超过外层 30 秒、Account→Runner
60 秒请求期限的问题。现金辅助扫描因此有独立 5 秒总工作预算，为当前资金、
仓位及挂单采集保留时间；这不延长任何报价、账户事实或风险许可的有效期。
仅自身预算到期时停止辅助扫描，保留已归档活动及已完成的真实证明，以
`CASH_EXECUTION_HISTORY_INCOMPLETE` 非阻塞提示未覆盖历史；下一次可重新读取。
原生权限、限流、服务器或网络错误仍失败，不建立全局现金经济证据缓存，
不提升 `executions_complete`，未知本单成交仍不能释放资金或风险占用。

`plan_defaults` 中的账户限额只是准备建议的可选来源。旧代次、过期准入或限额
服务暂不可用时，继续返回已保存条款和建议，并在 `account_limits.available`
与 `reason_code` 保留缺口；返回值始终没有执行授权。账户身份变化仍由绑定检查
拒绝，不能把其他账户的条款拿来执行。此修复避免执行诊断阻塞草案定价。

入场原生 `ensure_current` 比较当前连接与**当前合法配置策略**，而不是只检查
连接代次。同一代次下保留策略过期、已配置新策略时也会调用既有账户准入；自动
幂等键包含账户上下文和策略内容 hash，新策略不会重放旧日成功回执。该流程仍
执行原有独立资金、持仓、活动占用与准入检查；过期的配置本身不会被自动延长。

服务端会话策略当前通过 `config/risk_service.env` 的两个配置键管理，不是新增
MCP 编辑能力：`RISK_OPTIONS_ACCOUNT_POLICIES` 绑定账户资金、同时持仓风险及
有效期；`RISK_OPTIONS_ENTRY_POLICY_RULES` 绑定标的、结构、合约范围、数量、
尝试次数、费用边界与有效期。参数须来自本次用户授权及原生日历，不能沿用历史
测试预算。先生成可审查定义并通过原生模型校验，再精确更新这两个键；既有定义
使用新 ID 或新 revision，不能覆盖旧不可变定义。确认没有受影响活动交易后，
最小化重载 Risk，使其载入并留存定义；代码有调整时再重载对应服务。

之后经原生 MCP `activate_account` 或实际入场的自动准入恢复，并回读
`account_readiness`、`limits` 核对原账户、当前代次、策略期限与实际限额。
应用配置、服务健康或调用受理都不能替代成功准入证据。若真实账户、持仓或
执行保护仍拒绝，保留具体原因；其他研究、导入与定价准备继续进行。

`max_open_risk_cash` 是同时持仓风险上限，不是整晚累计亏损熔断。
每组合轮次限制使用 `daily_round_limit/total_round_limit`；`max_attempts`
限制同一轮的开仓及重价尝试，不等于轮次数。每次预留风险必须包含实际入场价、
允许滑点和重复尝试费用。模型中的 Paper 声明零费用、保守 Risk 费用边界及实际
成交账本费用分别保留，不混为实测费用。整晚预算需按行动层保留的剩余额度控制，
已实现亏损递减可用预算；禁止隔夜写入 `overnight=DENY` 与日历内时间退出。

## 早期核查快照（2026-10-20，后续状态见文末）

本轮通过 MCP 修复了 Orders 原生回报积压和 Risk 空连接上下文：
追平捕获的 journal head 后，独立 Account 完整，当前 Risk 与 Runner 均为
ALPACA PAPER generation 19。账户仍未激活、限额仍为零，没有续期旧准入
策略，没有确认计划、授予开仓或提交订单。

S14 的偏空方向是依据链上偏斜提出的条件偏好，不是概率预测。S15 的待发布
事件来自 [BLS 10 月日历](https://www.bls.gov/schedule/2026/10_sched.htm)中
10 月 21 日美国东部时间 10:00 的周薪数据；S16 使用
[美联储已发布的 10 月 16 日 G.17](https://www.federalreserve.gov/releases/g17/20261016/default.htm)，
并结合原生 20 个已闭合日收益测得的 RV。S17 的平坦 RV 参照面是明确声明的
条件模型假设，不能将历史 RV 当成未来真实 IV。各输入与来源保留在
`data/options/acceptance/renewal-20261020/chain-reference-research.json`。

新代表方案控制在 1–3 DTE。S02/S12/S15 另保留每组到期损失过滤上限
1500 美元的研究参照，以观察默认 500 美元过滤之外的高 Delta 和双买方结构；
这是可编辑研究参数，不是账户预算、下单数量或 Risk 限额。原 500 美元结果仍
保留。部分样本情景亏损、费用未估计或信用收入过低的组合只用于研究比较，
不能因为成功生成就列为建议交易。

本轮报价来源仍包含过期 indicative 观察，底层现货与期权观察日期也不一致。
这些模型结果继续标记 RESEARCH_ONLY / EXTERNAL_UNVERIFIED；不得通过改
时间戳或放宽 freshness 将其作为开盘可执行价格。完整结果、遗漏/阻断分母及
所有本地组合的覆盖见同目录证据和 `MCP_Readiness_20261020.json`。

本轮 21 个策略配置中，17 个保存了新的 1–3 DTE 研究代表方案；另将此前
待导入的 3 个有效方案完成审核导入。合计 20 个导入草稿，加上原有 18 个，
本地共 38 个非归档组合，均经 MCP 逐一预检。S07M/S08M/S19 因 Greeks
缺失或时钟偏差没有合格候选，S18 因 0 DTE 报价陈旧没有合格候选；未修改
其策略定义以强行生成结果。12 个已到期组合保留为历史记录，另行生成新方案，
没有覆盖旧的经济腿。历史草稿中冻结的 9 个旧代次继续单独标记，与已对齐的
当前 Risk 账户区分。

当前 SDK 下 Studio MCP 消费者测试 108 项通过；修复单元及契约测试 55 项、
独立 MariaDB 上下文事务测试 3 项通过。实盘组合的券商受理、成交与退出仍未
执行；已有隔离测试流程的通过结果不能替代这些账户级证据。

## 12:04 UTC 准备快照（已被后续状态取代）

经实际 MCP 操作和全量分页复核：12 个到期组合已归档；26 个未到期组合均已
保存参考定价草案，22 个已完成条件式计划确认，4 个保留草案。当前仍为同一
ALPACA PAPER 账户，Runner 行情恢复修复加载后的连接代数为 20，Risk 已对账，
全部当前草案和确认计划已重新绑定该代数。限额为用户批准的总风险 USD 13,500、
单组合 USD 1,500；每个计划 1 组、人工开始，禁止隔夜。没有下单或发放开仓许可。

21 类策略的分母不变：14 类已有条件式确认计划；S09/S10/S11 的 4 个组合因当前
保守交割资金要求超过账户可用资金而不能确认；S07M/S08M/S18/S19 仍没有合格的
新行情方案。保留这些明确状态，不把目录、草案或条件式确认标成全部交易就绪。
定价采用标注原始时钟的历史研究参考，实际入场仍须取得可执行同步报价、当前
Greeks、资金和保护证据；未修改时钟、放宽入场质量规则或伪造缺失数据。

T03/T05 已通过 Studio MCP 建立定义、验证、研究发布、签名导出，并通过 Local
MCP 安装。当前 10 个已安装模板覆盖 T01–T10，两个模型仍为 RESEARCH_ONLY。
新增 Studio 模板 MCP 入口保留原有所有权、版本、内容哈希、签名、配对及准入校验。

历史工作区已通过真实 MCP 读取复验。闭仓档案验证原金融计算、原始内容哈希和
终态平仓回执；过时的可变 Account 观察缓存明确列为遗漏，旧质量注记保留，不
追溯重做当前入场准入。若迟到成交令 Risk 重新出现敞口，仍走严格当前读取，
不能误归档。全量证据见 `data/options/acceptance/renewal-20261020/preparation-final-audit.json`。

隔离数据库上的原生完整流程回归通过，含准入、委托、迟到成交、退出与归档。
共享 SDK、Studio MCP、本地后端、行情恢复测试及本地前端构建通过；实际账户的
成交与退出仍未执行，符合本轮“先不下单”的范围。

## 13:26 UTC Alpaca PAPER 后备路线

用户已授权开盘后向当前 PAPER 券商提交订单。普通组合最大风险 USD 1,500，
总未平仓风险 USD 13,500；S19 另为独立 PAPER 阶段，尚未激活其单独账户预算。
此前“先不下单”只描述早期快照，不能作为当前授权范围。

IB PAPER 的盘前报价缺失，多腿原生 what-if 出现错误 201 权限拒绝；
空 margin/fee 或预演回执不计作订单受理。用户授权采用 Alpaca Indicative
验证后，通过 `local_broker_activate_paper` 完成受控切换，操作
`bsw_92389090b75a41dfa6fb3b2b6e8f9a47`。当前为 ALPACA PAPER generation 21；
独立 Account 对账完整，无持仓、无未归属订单，原生期权购买力 USD 99,979.97。

全部 21 类已有研究代表方案：原 26 个加 4 个明确标注 Workflow test 的组合，
共 30 个活动组合；12 个过期组合保持归档。新增 4 类放宽的是研究条件。
切换后逐个保存新代次草案并条件式确认，动态进度见
`data/options/acceptance/opening-20261020/alpaca-fallback-plan-journal.json`。

适配器已声明 Indicative 参考定价，保留 `RESEARCH_ONLY` 和原始时钟。
报价同步、新鲜、有效且通过独立 Risk 时，可用于当前 PAPER 验证；
OPRA 订阅拒绝不等于 Indicative PAPER 路线被拒绝。13:24 UTC 实际 MCP 读取
仍为 10 月 19 日收盘的陈旧报价。MCP 预检逐腿返回来源、质量、原始时钟、
接收时钟和年龄，即使阻断也保留这些诊断字段。

订单验收须记录券商原生订单 ID、状态、成交及退出/PnL；研究保存、条件确认、
隔离数据库回归或 what-if 均不能替代。新增来源诊断与参考定价消费者测试
共 23 项通过；此前原生完整流程隔离回归通过。当前仍未提交本轮开仓订单。
