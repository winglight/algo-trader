# Algo Trader Intelligence：产品网站、会员体系与系统改造方案

> 状态：实施方案。本文以当前仓库的实际能力为边界；面向用户的名称使用“策略（Strategy）”，`workflow` 仅保留为内部技术对象和受限管理接口术语。

## 1. 结论与产品定位

产品统一名称为 **Algo Trader Intelligence（ATI）**。

对外定位：

> **AI-powered strategy research and paper-trading operations platform.**  
> Create strategies, validate them with data, and run them responsibly in your own paper-trading environment.

ATI 不是 AI 代客交易、投资建议或收益承诺产品。产品价值分为连续的两层，而不是两个令人困惑的并列软件：

1. **Strategy Studio（云端）**：创建策略、回测、比较、仿真、基于结果优化。
2. **Algo Trader Runtime（本地）**：在用户控制的环境中运行已验证策略，提供 paper account、分层风控、平仓规则、运行状态与账户/策略绩效报告。

所有公开叙事止于 **Paper Trading / Strategy Operations**。不使用 “AI trades for you”、“Trading Bot”、“Guaranteed returns” 或 “Live Trading” 作为主卖点；本地经纪商能力仅称为 “user-controlled broker integration”，且默认/演示只支持 paper account。

## 2. 现状核对与改造边界

当前代码已经具备可复用基础，不应另起一套计费或研究系统：

| 已有能力 | 现有位置 | 本次要改变的产品含义 |
| --- | --- | --- |
| 3 个付费计划：`basic` $39、`pro` $89、`developer` $199 | `cloud/backend/src/cloud_common/plans.py` | 改成 Free / Research / Pro 的价值分层与权益 |
| 注册验证后赠送 credits（默认 200） | `cloud_platform/routes/auth.py`、`cloud_common/config.py` | 改为一次性 100、仅可用于异步计算任务 |
| credits 总账、过期和月度配额 | `cloud_platform/state.py` | 增加额度用途/桶，不让免费额度支付 LLM |
| 网关按路由预扣 credits | `cloud_gateway/routes/proxy.py` | 在扣费前执行 AI 权益和免费首创策略规则 |
| 回测、批量回测、比较、Monte Carlo、回测 AI 评估 | `src/strategy_studio_service/backtest_*` | 增加“从回测结果生成可验证策略修订”的闭环 |
| 仿真建议及“应用到草稿” | `simulation_runner.py`、`StudioSimulationsPage.tsx` | 复用其审计、差异预览、人工保存模式 |
| Studio UI | `frontend-studio/` | 只改用户可见词汇为“策略”，保留 API/storage 的 `workflow` 兼容性 |

当前 `cloud/frontend/` 是登录、会员中心与管理后台，不是营销官网。因此公开官网应新增为独立的 public marketing surface（可部署为同站点的公开路由），不能把管理员/会员中心页面改造成首页。所有 Studio API 继续经 Cloud Gateway (`/strategy-studio`、`/agents`、`/cloud`) 访问，不暴露 8112/8113/8212/8213。

## 3. 网站信息架构与页面方案

### 3.1 导航和主路径

公开导航：`Platform`、`How it works`、`Pricing`、`Resources`、`Sign in`、主 CTA `Start free`。

`Platform` 只出现以下两个结果导向入口：

* **Strategy Studio** — Create, validate and improve strategies.
* **Algo Trader Runtime** — Paper-run, protect and monitor your strategies locally.

首页 Hero：

> **Research smarter. Validate deeper. Run responsibly.**
>
> Create strategies with AI, test them against historical data, improve them from evidence, and operate them in your own paper-trading environment.

按钮为 `Start Strategy Research Free`、`See how it works`；不在 Hero 放下载本地软件。首屏下方以 5 步流程表达：**Create → Backtest → Simulate & stress-test → Improve → Paper-run & monitor**。

其中 Simulation 不是“再跑一次回测”的同义词。页面和产品内引导必须明确其位置：先以历史回测验证绩效，再用仿真做参数比较、样本稳定性/过拟合检查与 Monte Carlo 压力检验；只有在这些证据完成后，才建议将策略交给本地 Paper Runtime 长期观察。

### 3.2 首页模块

1. **“What do you want to do?” 分流**：
   * “I want to research a strategy” → 免费注册 / Studio。
   * “I have a tested strategy” → Runtime 页面，说明需要 Pro 订阅与本地安装。
2. **Strategy Studio 价值段**：AI 创建（首次免费）、历史回测、回测比较、仿真和 Evidence-based improvement；明确“回测看历史绩效，仿真检验稳健性与参数”，展示真实但去敏后的回测报告/优化前后比较，不展示收益承诺。
3. **Runtime 价值段**：分层风险限制、退出规则、策略健康状态、告警、账户/策略绩效；文案固定为 paper operations。
4. **Responsible by design**：用户拥有策略与账户决定权；ATI 不提供投资建议、不代表用户下单；历史/模拟结果不代表未来表现。
5. **Pricing teaser**：仅展示三档的价值差异和 “credits included”，把 credits 的具体换算放到对比页及升级弹窗。

### 3.3 必须新增的页面

| 页面 | 用户要得到的答案 | 主 CTA |
| --- | --- | --- |
| `/how-it-works` | 我先在线研究，再在本地 paper-run；不必先安装 Runtime | Start free |
| `/platform/strategy-studio` | AI 创建、回测、仿真/Monte Carlo、基于回测优化各做什么 | Create a strategy |
| `/platform/runtime` | 本地 Runtime 负责风险、平仓、监控、报告，不替我做投资决定 | View Pro plan |
| `/pricing` | Research 与 Pro 的具体权益差异、credits 的大致工作量 | Choose plan |
| `/responsible-use` | paper-only 范围、风险说明、数据/隐私和责任边界 | Read docs |

官网截图和流程中的用户术语一律为“Strategy”；可在开发者文档中说明 Strategy Studio 的策略由内部 workflow engine 运行。

## 4. 会员与 Credits

### 4.1 推荐计划

价格沿用当前已配置档位作为初始上线价格，支付 Price ID 改为对应新 code 后才切换；已有订阅必须通过显式迁移，不可静默降级。

| | Free Explorer | Research | Pro — Strategy Operations |
| --- | --- | --- | --- |
| 价格 | $0 | $89/月 | $199/月 |
| 定位 | 体验研究闭环 | 持续策略研究 | 研究 + 本地策略运营 |
| 策略数量/结果保留 | 3 / 7 天 | 10 / 90 天 | 30 / 180 天 |
| 首次 AI 创建策略 | 已验证账号一次 | 包含，消耗计划额度 | 包含，消耗计划额度 |
| 继续 AI 创建、修改、回测 AI 解读 | 升级后可用 | 可用 | 可用 |
| 回测/仿真最大历史窗口 | 6 个月 | 2 年 | 5 年 |
| 异步回测/仿真 | 可用，消耗免费任务额度；1 并发 | 可用；1 并发 | 优先队列；2 并发、批量实验 |
| 回测比较、Monte Carlo、基于结果优化 | 基础结果查看 | 可用 | 可用 |
| 本地 Runtime | 安装后 24 小时体验，随后需绑定会员 | 含：1 个本地环境、基础 paper operation | 含：最多 3 个本地环境和高级 operations |
| 月度 included credits | 无；仅一次性 100 task credits | 1,000 | 3,000 |

“Strategy Studio access” 不再是 $39 Basic 的名称。当前尚未实际开放使用，因此直接以 Free / Research / Pro 替换现有 `basic` / `pro` / `developer` 计划种子、支付 Price ID 映射和 entitlement；不保留 legacy plan、兼容分支或用户迁移流程。以下“Pro”即此前方案中的 Trader Pro，避免用“Trader”暗示 ATI 代客交易。

### 4.1.1 回测与仿真窗口必须由后端执行

新增 entitlement：`studio.backtest.max_history_days` 与 `studio.simulation.max_history_days`，分别设为 183 / 730 / 1826。Strategy Studio 在创建、rerun、batch、suggested sweep 和优化验证任务时都必须以服务端最终解析出的 `from/to` 检查窗口；不可只限制日期选择器，也不可自动截断为较短窗口。超出范围返回带 `requiredPlan` 和 `maxHistoryDays` 的可解释业务错误，前端以升级弹窗和 warning toast 说明“此验证需要更长历史窗口”。

免费引导顺序固定为：创建策略 → **6 个月基础回测** → 回测完成页说明“绩效结果尚不足以证明稳健性” → 进入 Simulation（同样最多 6 个月）检查参数敏感度、过拟合风险和 Monte Carlo → 显示升级价值（2 年/5 年验证窗口、批量实验、更多额度）→ 本地 Paper Runtime。Research/Pro 的 onboarding 使用相同流程，只把可选窗口和实验能力按权益展开。

### 4.1.2 本地 Runtime：Research 开放，Pro 分层

保留当前未绑定本地系统的 24 小时体验，作为安装/绑定转化入口；体验到期后不应把用户误导为只能购买最高档。**Research 与 Pro 都可绑定和使用本地 Paper Runtime**，Free 不可续期运行。所有档位的 Runtime 一律保留基础安全防护，不能为了制造差异而关闭最大亏损、紧急停止或基础仓位限制。

建议的可实施分层如下；以 entitlement 约束后端/本地 license 的实际能力，不以灰掉的前端按钮代替授权。**风控是两档共同的安全能力，不做会员区隔。**

| Runtime 能力 | Research | Pro — Strategy Operations |
| --- | --- | --- |
| Paper Runtime 与风控 | 完整开放：多层风控、平仓规则、状态监控与告警 | 与 Research 相同的完整开放能力 |
| PnL Calendar | 不含 | 含 |
| 策略报表 | 不含；`/reports` 不可访问 | 含；开放 `/reports` 的策略/账户绩效报告 |
| Audit | 不含 | 含：Audit 功能与相应审计查询 |
| Simulation | 不含本地 Simulation 功能 | 含：本地 Simulation 功能 |

落地时使用清晰的 entitlement：`local_trading.enabled`、`local_trading.risk.enabled`、`local_trading.exit_rules.enabled`、`local_trading.monitoring.enabled`、`local_trading.alerts.enabled` 对 Research 与 Pro 均为真；仅 Pro 设置 `local_trading.pnl_calendar.enabled`、`local_trading.reports.enabled`、`local_trading.audit.enabled`、`local_trading.simulation.enabled` 为真。现有 Runtime lease 和 `allowedServices` 已能承载服务级限制；`/reports` 与对应 Audit/Simulation API 还必须在本地后端执行 entitlement 校验，不能只在导航中隐藏。

### 4.2 免费用户规则

* 邮箱验证完成时，发放 **100 Free Task Credits**，一次性、不可购买、不可转赠、不可用于任何 LLM/Agent/AI-evaluation/AI 修改/AI 创建以外的 AI 请求。
* 这 100 credits 只覆盖明确标价的异步计算任务（如基础回测、仿真）。前端在提交前显示任务成本和余额；不足时显示升级/购买适用计划，不静默降级任务规模。
* 第一次 “Create strategy with AI” 是独立的 welcome entitlement：成功创建并保存一份策略后即消耗，不从 100 credits 扣除。失败、超时或未产生策略不能消耗次数。
* 后续 “Ask AI to change/explain/optimize” 一律返回可识别的 `subscription_required` 业务错误，由 UI 显示右上角 warning toast + 升级弹窗；不得把成本错误伪装成系统 error。

防刷不能依赖浏览器 localStorage。服务端为 verified user 保存不可逆的首创资格/消费审计，按账户、租户、验证邮箱及反滥用风险信号执行；网关还应对 AI 创建施加 IP/账号速率限制并记录审计。高风险请求进入人工审核/拒绝路径，不再发起 LLM。具体风控阈值配置化且不在公开页面披露。

### 4.3 Credits 的呈现方式

Credits 是后台资源计量，不是首页主标题。仅在以下场景出现：余额不足、任务提交确认、会员对比、账单页和升级弹窗。

升级页显示“约等于”，并以当前管理员配置的费用模型实时计算，不能写死营销数字。例如当前默认任务价格（策略生成/研究 20、回测 50、仿真 100、一次普通 LLM 请求 8）下：

| Included credits | 粗略可完成的工作量（取一项或混合使用） |
| --- | --- |
| 1,000 | 约 50 次策略初稿、20 次标准回测、10 次仿真，或约 125 次简短 AI 请求 |
| 3,000 | 约 150 次策略初稿、60 次标准回测、30 次仿真，或约 375 次简短 AI 请求 |

页面必须标注“实际消耗取决于策略复杂度、数据窗口、并发和模型 token；提交前显示本次估算”。对于实际按 token 结算的 Agent 任务，展示 min–max/预计范围，不把 8 credits 当作保证价。

### 4.4 后端计费模型改造

现有 ledger 只有统一余额，无法安全表达“免费 credits 不能支付 AI”。增加 credit grant 的 `allowedOperationClasses`（如 `async_compute`、`ai`）及消费时的 `operationClass`，余额计算按可用桶匹配，保持 FIFO 和过期规则。最低要求：

* `signup_free_task`：仅 `async_compute`；
* `subscription_included`、`credit_purchase`：按计划允许的 `ai` / `async_compute`；
* `welcome_first_strategy`：不是 credit，单独 entitlement/event；
* 消费记录包含 operation class、route、任务/运行 ID、估算与最终结算，失败严格走现有 terminal failure refund 机制。

在 Cloud Gateway 增加 `AI_ROUTE_RULES`。顺序固定为：认证 → entitlement → 首次免费策略判定（仅创建）→ AI 订阅 gate → 对可用额度做原子预留 → 转发 → 终态结算/退款。禁止只在前端隐藏按钮或仅根据 credits 余额允许 AI 路由。`/agents/*`、AI evaluation、研究/生成策略以及新优化 API 都必须纳入此规则。

## 5. 前端边界：官网、Studio 会员中心与管理员后台

### 5.1 可行性结论

将**会员中心**（账户资料、当前计划、升级/支付、credits、账单、Runtime 绑定）合并进 Strategy Studio 是可行且推荐的：这些操作都是用户在研究/运行策略时需要即时理解的上下文，现有 `cloud/frontend/` 已通过 Cloud Gateway 使用 `/cloud/me/subscription`、`/cloud/me/credits`、checkout 和 local-environment APIs，Studio 也已经使用同一 Gateway 和登录会话。

但不能把 `cloud/frontend` 原样嵌入 Studio，也不能把管理员功能混进普通用户导航。建议拆分为三个部署/路由责任：

| Surface | 责任 | 访问方式 |
| --- | --- | --- |
| 原产品域名根路径 | 公开官网、定价、注册、登录、责任披露、checkout return | 无需登录；成为唯一营销入口 |
| Studio 应用 | 策略研究 + `Account & billing`、Credits、Runtime binding | 登录后；所有 API 经 Gateway |
| 管理员后台 | 用户/计划/支付 webhook/运营统计/审计 | 独立受保护入口（`/admin` 或 admin subdomain），只对管理员渲染 |

因此，“原来的域名完全交给产品网站”可行：根域名不再承载 member-center UI；注册、登录和支付成功后带受控 `returnTo` 进入 Studio 的对应页。管理员可暂时保留在同一部署的受保护 `/admin`，但在构建上应从营销 bundle 分离，后续可迁至专用子域名。严禁把 session token 放入 URL；复用现有短时 Studio launch token 交换机制、HttpOnly cookie 和 Gateway 认证。

### 5.2 Studio 内的会员中心

Studio 右上角用户弹窗成为唯一的会员入口。弹窗直接展示头像/邮箱、当前计划、credits 余额、订阅状态、通知未读数和本地授权状态，并提供以下导航和动作：

| 弹窗入口 | 目标 | 交互边界 |
| --- | --- | --- |
| Reset password | 表单 modal | 不建立用户中心页面；提交后走现有 reset-password 后端流程，并以 toast 反馈 |
| Plan & upgrade | 订阅购买 modal | 免费用户触发 AI、长历史窗口或 Pro 功能时复用同一 modal；展示计划对比、credits 粗略换算并发起 LemonSqueezy checkout |
| Billing history | `/account/billing` | 单独页面；支付/订阅记录服务端分页、筛选和明细，不在 modal 中塞长列表 |
| Credits history | `/account/credits` | 单独页面；credits ledger 服务端分页、按来源/用途筛选和明细 |
| Feedback | `/feedback` | 单独页面，左侧反馈列表/筛选与分页，右侧选中反馈详情、状态和追踪回复 |
| Local authorization | 用户弹窗内 | 显示 24 小时体验或已绑定环境；不提供手工输入 fingerprint 的表单 |
| Notifications | Studio 顶部统一通知中心 | 合并 Cloud 会员通知和 Studio 通知，按类型/未读状态展示与操作 |

### 5.2.1 受限功能的锁定与订阅交互

页面上所有当前用户无权使用的功能入口都必须**保留可发现性**：按钮或菜单使用 disabled-looking 的视觉样式，并在文字旁显示统一的灰色小锁图标（使用现有图标系统的 `Lock` 图标，非图片资源）。锁图标和整个入口都可点击；点击不执行原功能，而是打开 `Plan & upgrade` 订阅购买 modal。该 modal 根据所点击功能传入 `requiredPlan`、缺少的 entitlement、可解锁能力和当前计划，自动聚焦推荐套餐（例如长历史回测/仿真推荐 Research，PnL Calendar、`/reports`、Audit、本地 Simulation 推荐 Pro）。

此规则覆盖 Studio 侧栏菜单、回测/仿真日期范围和提交按钮、AI 创建/修改/优化、Runtime 绑定后可见的 Pro 页面、PnL Calendar、`/reports`、Audit、Simulation，以及会员弹窗中的受限动作。无法授权的功能不得以普通 disabled HTML button 阻断点击，也不能让用户先提交后才收到模糊的系统报错；鼠标/键盘 focus 时提供简短 tooltip，说明所需计划。后端仍必须执行 entitlement 校验，返回结构化 `subscription_required` / `entitlement_required` 业务错误；前端接到同类错误同样打开订阅 modal 并显示普通 warning toast，防止通过直接 URL 或 API 绕开锁定。

本地授权的绑定流程改为 **local-initiated binding**：用户在本地系统点击 Bind，local license-agent 注册安装并携带一次性、短时、签名的 bind request 打开 Studio URL；Studio 用户弹窗显示本机名称、指纹摘要和当前账号，用户只需确认或拒绝。确认请求由 Cloud Gateway 发送给平台绑定 API，成功后本地 agent 轮询/heartbeat 获得 lease 完成同步。Studio 不接受用户手工填写 fingerprint，也不得从 URL 直接信任绑定结果；request 必须单次使用、过期失效、绑定前再次校验当前登录用户和环境数量权益。

`/account/billing` 与 `/account/credits` 的列表 API 都必须采用后端全量排序后分页返回（`page`、`pageSize`、`total`、稳定 cursor 或 page），并保留筛选条件于 URL query；禁止浏览器对当前加载片段排序或伪分页。账单购买本身仍在 LemonSqueezy 托管页面完成；支付返回 Studio 后只显示“正在确认”，最终计划与记录以 payment webhook/平台订阅状态为准，不信任浏览器回跳参数。

现有 `cloud/frontend` 中普通用户 Overview、Billing、Feedback、Local License 及 Notification Center 将按上述边界迁至 `frontend-studio`；普通用户 Overview 页面删除。先抽出 `cloud/frontend/src/services/api.ts` 中用户侧 API、鉴权和通知协议至共享 package 或 Studio client，再迁移页面和测试。管理员 API、权限校验、支付 webhook 和数据存储不移动，避免把管理权限扩大到 Studio 用户。

### 5.3 云平台管理员后台：独立路由与二级导航

当前 `cloud/frontend/src/App.tsx` 以单一页面状态承载普通用户与管理员的大量功能，导致菜单、详情和上下文挤在同一页面。管理员后台应拆为独立的受保护 SPA 路由（建议 `/admin/*`；可后续部署到 admin subdomain），每个菜单有可复制、可刷新、可深链的独立 path。普通会员页面全部从该后台删除，管理员只处理平台管理。

一级菜单与二级菜单：

| 一级菜单 | 二级路由 | 内容 |
| --- | --- | --- |
| 用户管理 | `/admin/users` | 会员/账号合并：账户状态、邮箱验证、角色、当前计划、绑定环境、订阅摘要、禁用/恢复与审计 |
| 用户管理 | `/admin/entitlements` | 会员权益：计划定义、功能 entitlement、计划版本和管理员 override |
| 用户管理 | `/admin/credits` | credits package、账本、人工调整、用途/失败退款审计 |
| 设置 | `/admin/payment` | LemonSqueezy provider 状态、产品/variant/计划映射、checkout/webhook 事件与重放 |
| 设置 | `/admin/agents` | Provider 管理，见下文 |
| 设置 | `/admin/security/workflow-encryption` | workflow 加密状态、策略、迁移任务 |
| 设置 | `/admin/email` | SMTP 健康检查、发件设置、邮件模板 |
| 运营 | `/admin/analytics` | 营销漏斗、订阅、任务与产品使用统计 |
| 运营 | `/admin/logs` | 平台、Cloud 服务与本地 Runtime 的可检索日志 |
| 运营 | `/admin/feedback` | 用户反馈工作台 |
| 运营 | `/admin/system-status` | 服务健康、worker、队列、支付 webhook、通知通道与关键依赖状态 |

列表页统一采用 URL filter、后端过滤/排序/分页和详情深链（如 `/admin/users/:userId` 或 query `?selected=`）。详情不是塞在长页面底部：宽屏使用左侧列表 + 右侧详情，窄屏以详情 route/panel 呈现。每一次管理员变更必须记录 actor、对象、before/after 和 request ID。

**会员/账号合并**：一个用户详情整合原 Users、Tenants、Subscription、Local Environments 的必要投影；tenant 仍是后端授权边界，但不在日常 UI 中成为与会员并列的复杂菜单。**会员权益与支付绑定**：LemonSqueezy 是默认且唯一启用的 provider。每个可售计划必须绑定一个有效 LemonSqueezy variant；计划编辑页显示映射状态，未绑定 variant 的计划不得发布或出现在 checkout。credits package 同理。Stripe/Waffo 等旧 provider 配置不作为普通管理功能或备用 checkout 路径保留。

**Agents 重设计**：`/admin/agents` 仅保留 provider 列表和详情工作台。左侧为 provider 列表（名称、类型、状态、是否当前），右侧显示选中 provider 的连接/模型配置、健康状态和 CRUD 表单；支持创建、编辑、删除、健康检查和“设为当前 provider”。删除当前 provider 前必须先选择新的当前 provider或明确禁用 Agents。移除 agents definitions、prompt templates、revisions、sessions、runs 等与产品运营无关的后台菜单与页面。

**数据统计重设计**：不再用当前没有足够数据支撑的通用折线图。`/admin/analytics` 默认以 KPI 卡片、可解释漏斗表、分组表和可下载明细为主：访客/注册/验证/首策略/首回测/首仿真/升级门槛/checkout/激活订阅/本地绑定，各阶段人数、转化率、流失率和中位耗时；按 UTM、landing、计划和 cohort 分组。仅当时间桶数据达到最低样本量时才展示趋势，并提供 table fallback；“无数据”要明确说明事件尚未接入或所选范围无事件，不能画零值折线。

**日志重设计**：当前 Logs 页面只读取聚合日志文件且缺乏可用数据源。改为统一日志索引：Cloud Platform、Gateway、Strategy Studio、Agents、支付 webhook、worker 与本地 Runtime 通过结构化事件写入共享日志表/索引，至少包含 UTC timestamp、service、level、message、request/correlation ID、tenant/user（脱敏显示）、run ID、environment ID 和异常摘要。`/admin/logs` 支持时间范围、服务、级别、用户/tenant、request/correlation/run/environment ID、全文关键词的后端过滤与 cursor 分页；详情抽屉显示关联事件和安全脱敏上下文。保留文件日志仅作故障恢复来源，不能作为管理员页面唯一数据源。日志保留期、PII 脱敏和访问审计须配置化。

## 6. Studio：把 workflow 变成策略

这是术语迁移，不是高风险数据迁移：数据库实体、内部 Python 名称、`/strategy-studio/workflows` API、加密边界和管理员导入/导出暂时保留 `workflow`，避免破坏已有版本、运行和 Runtime 合约。面向普通用户的 UI 改为：

| 当前可见名称 | 新名称 |
| --- | --- |
| Workflows / Workflow | Strategies / Strategy |
| Create workflow | Create strategy |
| Workflow designer | Strategy builder |
| Workflow draft / revision / version | Strategy draft / revision / version |
| Run workflow | Run strategy |
| Generate/modify workflow with agent | Create/improve strategy with AI |

修改范围包括 `frontend-studio/src/pages/StudioWorkbenchPage.tsx`、`StudioBacktestsPage.tsx`、`StudioSimulationsPage.tsx`、`StudioGuidance.tsx`、toast、空状态、i18n 字典、document title、Agent 的用户提示和公共截图。不要把完整 workflow JSON 暴露给普通 UI；继续只用安全摘要、节点投影、专用动作接口，保持现有安全边界。

## 7. 新功能：由回测结果优化策略

### 7.1 用户流程

1. 用户完成一个回测，在结果页看到 **Improve this strategy from results**（Research/Pro 权益）。
2. 后端读取该 run 的指标、交易样本、曲线、执行假设、Monte Carlo（若有）和策略版本，生成诊断：有效区间、弱点、风险警告、建议实验，而不是收益承诺。
3. 后端产生一个**不可变的候选 Strategy Revision**和结构化 patch；UI 展示改动、证据、预计影响、不确定性与反例。
4. 用户选择 “Run validation experiment”，系统用基线和候选版本在固定样本内/样本外窗口回测并比较。此任务消耗 credits，必须异步推送状态，前端不得轮询。
5. 只有比较完成且通过预设稳定性/风险门槛时，允许 “Apply to Strategy Draft”。它只创建/更新草稿，仍需用户审阅、保存和再次验证；绝不自动激活、更不自动部署或改变 paper account。

### 7.2 服务设计

新增 `backtest_optimization_service.py`、`backtest_optimization_repository.py`、`backtest_optimization_schemas.py`，复用 backtest runner、AI evaluation repository、Monte Carlo repository、用户异步队列和 WebSocket topic。

建议 API（均经 Gateway）：

* `POST /strategy-studio/backtests/runs/{run_id}/optimization`：创建异步优化建议任务；
* `GET /strategy-studio/backtests/runs/{run_id}/optimization`：获取最新建议/状态；
* `POST /strategy-studio/backtests/optimizations/{id}/validation-runs`：建立候选与基线比较任务；
* `GET /strategy-studio/backtests/optimizations/{id}`：返回证据、patch、验证结果；
* `POST /strategy-studio/backtests/optimizations/{id}/apply-to-draft`：仅在验证条件满足时生成草稿 patch。

优化判断必须先做确定性 guardrail，再允许 LLM 给出解释或受限 patch：最少交易样本、样本外窗口、最大回撤恶化、成本假设、参数搜索幅度、过拟合/Monte Carlo 风险、策略版本一致性。LLM 不能单独把候选标成“已优化”；无足够证据时状态为 `experiment_required` 或 `insufficient_evidence`。每个建议持久化输入 run/version、prompt 模板版本、patch、比较指标与审计 ID。

前端新增 Backtest Result 的 “Optimization” 标签，沿用现有 Simulation recommendation 的 diff 预览和 `Apply to Workflow Draft` 的人工审阅模式，但可见文案改为 Strategy。优化失败、证据不足或权益不足均为可解释的 warning/info toast；网络/5xx 才是 error toast。

## 8. 营销漏斗进入管理员统计

现有管理员 Statistics Dashboard 已有 `analytics/dashboard`、业务任务统计和粗粒度 Membership funnel（waitlist/trial/subscriber/cancelled），因此可直接扩展而非另建 BI。它目前缺少官网访问、CTA、注册验证、首个价值结果、升级拦截和 checkout 阶段，不能用于衡量新营销漏斗。

新增只记录最小必要数据的 `productAnalyticsEvents` 存储及内部事件 API。匿名阶段使用短期随机 visitor/session ID；验证注册后由后端关联为 user/tenant ID。保存事件时间、event name、匿名/已登录主体、landing path、UTM source/medium/campaign、referrer 域名、experiment variant、plan code 和结果，不保存策略内容、prompt、交易数据或完整 IP。遵从同意/隐私设置、数据保留期限和删除请求；事件采集接口要有来源校验、限流、幂等键和服务端审计。

标准事件与漏斗：

1. `marketing.landing_view`
2. `marketing.cta_start_free` / `marketing.pricing_view`
3. `auth.registration_started` → `auth.registration_completed` → `auth.email_verified`
4. `studio.first_strategy_created` → `studio.first_backtest_completed` → `studio.first_simulation_completed`
5. `billing.ai_gate_viewed` 或 `billing.history_window_gate_viewed` → `billing.checkout_started` → payment webhook `billing.checkout_completed` → `subscription.activated`
6. `runtime.installer_started` → `runtime.environment_bound` → `runtime.first_paper_run_started`

管理员后台在现有 Statistics Dashboard 增加“Marketing funnel” tab：按日/周/月、UTM、landing page、国家（若合规采集）、计划和 cohort 查看人数、阶段转化率、阶段流失、从注册到付费/绑定的中位耗时、Research→Pro 升级、退款/取消。付款成功和订阅激活只以支付 webhook/平台订阅状态为准，前端事件只用于归因。该视图应支持 CSV 导出和不含个人标识的聚合数据，管理员明细查看仍受现有审计权限限制。

## 9. 开发计划与验收

### Phase 0：产品与数据迁移准备（1 周）

* 固化三档权益、替换现有计划种子与价格/支付 Price ID 映射、免费任务允许清单与成本模型，以及 6 个月/2 年/5 年的回测和仿真窗口 entitlement。
* 设计 credit grant/consumption schema migration：本地交易系统的表结构同步 `data/algo_trader.sql`，云平台的表结构同步 `cloud/data/cloud_platform.sql`；按表所属服务严格维护边界。
* 定义所有用户文案、免责声明、策略术语表和 analytics event taxonomy。

验收：旧计划种子、支付映射与 entitlement 均已被三档新计划完全替换；管理员能查看每一种额度来源/用途；升级与退款不丢失账务。

### Phase 1：免费层与计费安全（1–2 周）

* 将 signup default 调整为 100 credits，且仅在 email verification 后发放。
* 实现 scoped credit buckets、原子预留/终态结算、AI gate、第一次 AI 创建策略 entitlement、反滥用审计/限流。
* 改造 Gateway 的 credit/AI rules，补齐 403/402 结构化业务码和 entitlement/ledger 测试；在所有回测、仿真、rerun、batch 与优化验证入口执行历史窗口检查。

验收：Free 用户能提交允许的异步任务但无法用 100 credits 调用任意 AI route；第一次成功 AI 建策略可用一次；第二次 AI 创建/修改必定返回升级业务码；Research/Pro 能按额度调用；所有任务窗口均由服务端拒绝越权请求；失败任务准确退款且无双扣。

### Phase 2：套餐、Runtime 分层与会员中心迁移（1–2 周）

* 实现 Free/Research/Pro plan seeds、管理后台计划编辑；移除旧计划种子及其支付/权益配置；实现 Research/Pro 的 Runtime entitlement 与本地 lease 强制。
* 将用户弹窗、重置密码 modal、统一通知中心、升级/购买 modal、credits 估算卡、任务确认、服务端分页的账单/credits 页面、左右布局 feedback 页迁至 `frontend-studio`；删除普通用户 Overview。
* 将本地授权改为 local-initiated binding 和用户弹窗确认，删除手工 fingerprint 输入入口；公开域名只保留营销与认证入口。
* 实现统一的 entitlement lock 组件和订阅 modal 路由：所有无权限菜单/按钮显示灰色锁图标，点击直接进入对应套餐的购买流程；补齐键盘访问、tooltip 与直接 API/URL 访问的业务错误处理。
* 所有短暂结果使用右上角 toast；业务拒绝不显示调试/issue UI。

验收：计划对比准确反映 entitlement；Research/Pro 都能在 24 小时体验后继续绑定 Runtime，且都保留完整风控；仅 Pro 可访问 PnL Calendar、`/reports`、Audit 和 Simulation，且相应本地 API 被 lease/entitlement 实际限制；每个无权限入口均显示可点击灰色锁图标并打开正确的订阅 modal；1,000/3,000 的换算从服务端成本模型生成；价格/credits 改动无需前端发版。

### Phase 3：Strategy 术语迁移与 Simulation 引导（1 周）

* 完成 Studio 所有普通用户可见文案、导航、空状态、Agent dialog、通知和 i18n 替换；更新标题为 “ATI Strategy Studio”。
* 在 onboarding、回测结果页和 Simulation 页增加“Backtest → Simulation → Improve → Paper Runtime”的下一步引导，说明模拟的参数优化、过拟合检查和 Monte Carlo 目的及证据边界。
* 保持内部 API、数据库、版本和加密迁移兼容；补回归测试，确保 UI 不发送完整 workflow 明文。

验收：普通用户页面没有 “workflow/工作流” 术语（管理员内部边界和开发文档除外）；从回测完成可进入 Simulation 并理解其目的；既有策略/版本/运行仍可访问。

### Phase 4：回测优化闭环（2–3 周）

* 交付优化任务/证据存储、确定性 guardrail、受限 LLM patch、候选 revision、比较回测和草稿应用。
* 在回测页交付结果解释、改动 diff、验证状态与实时推送；新增 credits 操作类和审计。

验收：优化从 completed backtest 开始；无证据不会产生可应用 patch；通过验证也只更新 draft；每一条建议可追溯至原回测、版本和费用；无前端轮询。

### Phase 5：公开官网与转化分析（1–2 周）

* 构建上述公开页面，接入注册、定价与 Studio launch；使用真实产品截图和统一 paper-only 文案。
* 埋点：visit → sign-up → verified → first strategy created → first backtest → first simulation → AI/history gate viewed → checkout started → subscribed → Runtime installed/bound；在现有管理员 Statistics Dashboard 增加按来源、计划和 cohort 的 Marketing funnel。不得采集策略明文或敏感交易数据。

验收：新访客在首页 10 秒内可区分云端 Studio 与本地 Runtime；免费用户能直达首个价值结果；升级点均有明确“为什么需要升级”和下一步。

### Phase 6：管理员后台重构（2–3 周）

* 将现有单页状态式管理员 UI 拆为 `/admin/*` 独立路由和三级页面组件，实现用户管理、权益、credits、LemonSqueezy 支付、Agents、workflow 加密、邮件、运营统计、日志、反馈和系统状态的二级导航。
* 合并会员/账号详情；支付页面只启用 LemonSqueezy 并强制可售计划/credits package 的 variant 映射；将 Agents 收敛为 provider CRUD + 当前 provider 选择。
* 实现最小化营销事件采集、聚合 analytics API、KPI/漏斗/分组表/CSV；替换无数据折线图。
* 建立结构化日志索引与本地 Runtime 日志上报，交付服务端筛选、cursor 分页和关联详情；把原始文件日志降为恢复用途。

验收：每个管理员二级菜单均有独立 URL 且刷新不丢失上下文；后台没有普通会员页面；所有列表均由后端分页；无事件或无日志时显示明确空状态；LemonSqueezy webhook、营销漏斗和 Runtime 日志都可在管理员后台审计查询。

## 10. 交付顺序与风险控制

先上线 Phase 1，再公开宣传 “first AI strategy free”。否则营销扩大注册时会先扩大模型成本和滥用面。Phase 3 可与 Phase 2 并行，但不要先改变 API 名称。Phase 4 的“优化”只能描述为 evidence-based suggestion / validation experiment，不能描述为保证优化或自动获利。Phase 6 依赖 Phase 2 形成的用户/支付页面边界与 Phase 5 的营销事件模型，但管理员路由拆分可提前进行。

每期均需执行相应 Python tests、`./scripts/run/frontend_studio.sh check`、Cloud frontend build/check，并通过 Gateway 做端到端验收。服务重启/恢复遵循 service-watchdog 边界；外部入口始终只经 Cloud Gateway。
