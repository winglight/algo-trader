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

1. 在 Studio MCP 读取实际允许的操作，完成研究并保存有来源的 selection。
2. `local_options_cloud_selections` 按游标读取全部待导入项；使用
   `import_selection`，或 `receive_import` 接收已有签名包。
3. 使用 `imports`、`import`、`review_import`、`accept_import` 独立接受本地草案。
   `import_reference` 读取原 Studio 与本地复核价格对照；`import_history` 按精确
   selection/contract/date/cursor 读取原生成交历史。来源时钟与覆盖不足原样保留。
4. `context`、`capabilities`、`limits` 核对当前账户；对每个组合调用 `preflight`。
   `market_history` 绑定当前 `draft_version` 或确切 `plan_id`，按原有窗口分页。
   `workspace` 只读取确切已确认计划的观察；不存在确认计划时不能伪造工作区。
   `templates` 是内置规则目录，`installed_templates` / `template` 才能核实签名模型。
   目录存在不代表当前账户已具备模型、报价、预算或执行资格。
   用户授权修复账户上下文后，管理员可使用 `reconcile_account`，由 Risk 采集独立
   Account/Orders 证明并执行 Runner fencing，仅维护当前连接上下文；未激活账户
   仍未激活，策略有效期、限额和恢复阻断均保留，不产生订单。
   `account_readiness` 分列请求与保留上下文、原准入策略和恢复原因。
   `account_reconciliation` 读取独立 Account 的完整性和时钟；`sync_journal`
   通过原 Orders collector 分页接收已有原生回报，禁止传入游标或金融事实。
   先查看已消费游标、捕获的 head 和未解决回报，再继续有进展的下一页。
   已到期合约需重新研究生成 selection，不能修改原导入组合的经济腿。
   经授权使用 `archive_basket` 归档或恢复组合，保留历史并拒绝活动轮次，使用精确 CAS。
5. 明确数量、费用、预算、时段及规则后，使用 `save_preferences`、`estimate`、
   `propose`/`model_propose`、`proposal`、`adopt_proposal`、`save_draft` 准备计划。
   `installed_templates`、`template`、`install_template`、`apply_template` 保留精确规则版本。
6. `review_plan` 调用原可执行行情 Risk 复核。盘前可以显式使用 `prepare_plan`，
   独立检查固定经济参数、原生路由、日历和账户资金，再进行条件式确认。
   原历史报价时钟不变；可执行行情、Greeks、触发、当前资金和保护检查在入场时重新执行。
   此入口不支持跳过模型条款复核，准备回执不能作为订单准入证明。
   用户明确批准当前完整计划后才能 `confirm_plan`。
   只有明确的账户/计划交易授权才能调用 `start` 或 `daily_first`。
7. 使用 `rounds`、`round`、`execution`、`reconciliation` 读取原生委托、成交和对账。
   `order_identity` 读取原轮次与组的不可变客户端引用和已核实券商关联，
   允许在连接代次变化后取证；空关联不能单独证明订单从未发送。
   `control_context` 提供控制命令所需的当前上下文和版本；`control` 恢复持久指令结果。
8. 已授权时通过 `cancel`、`reprice`、`tighten`、`close`、`emergency_close` 管理交易。
   `stop_entries` 只停止后续开仓；`grant` 读取每日授权状态。
9. 通过 `lifecycle`、`review_lifecycle`、`allocate_lifecycle`、`delivery_lots`、
   `delivery_close` 管理真实到期/指派和交割；`overnight_review`/`carry` 复核隔夜持有。
   `pending_fees`/`allocate_fee` 保留真实费用归属，`writer` 只读现有 writer 证据。
   最后使用 `health`、`performance` 读取运行和财务结果。

以上业务名称均有 `local_options_` 前缀。目录另含账户切换及依赖诊断的
`local_broker_` 工具；以实际 `tools/list` 为准。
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
资金对账、独立 Risk 复核、Guardian 发单就绪及券商受理仍须沿原执行流程验证。

## 上下文维护迁移

新增 `RECONCILE` 幂等命令须同步应用 `data/algo_trader.sql` 中的
`risk_exposure_command` 增量约束。本地可在 Risk 容器执行
`python scripts/maintenance/migrate_options_context_commands.py --apply`；脚本只执行
该约束，拒绝非本地开发目标和未知命令集合，不更改账户、预算或订单行。

账户对账不会自动续期过期准入策略，也不会把已停用账户标记为可交易。
没有活动敞口时才允许迁移连接代次；活动敞口须沿原恢复流程处理。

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
