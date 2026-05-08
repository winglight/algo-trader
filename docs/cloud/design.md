# ATI 云端授权与本地运行控制详细设计

本文档定义 ATI（Algo Trader for IB）云端订阅授权平台与本地运行时授权控制的完整方案，目标是同时完成：

- 云端平台的账号、订阅、授权、计费、Waiting List、管理员后台详细设计
- 本地 Docker/服务运行时的授权校验、容器停启控制、离线宽限与强制下线机制
- 注册流程中的 EULA 同意与合规约束

补充约束：

- 云端平台必须是独立前后端项目，不再复用本地 ATI 主程序的 `src/server` 或 `frontend`
- 推荐项目结构为 `cloud/backend` 与 `cloud/frontend`
- 独立部署说明见 [docs/cloud/deployment.md](/Users/chenyu/work/opensource/algo-trader/docs/cloud/deployment.md)

本文档覆盖的 ATI 本地系统范围仅包括：

- `api`
- `account`
- `orders`
- `market_data`
- `risk`
- `strategy`
- `audit`
- `agents`
- `simulation`
- `strategy_studio`
- `service-watchdog`
- `frontend`

明确排除范围：

- `ai_model_ops`
- `news`
- `backtest`
- 以上三类服务对应的前后端与付费/授权能力

## 1. 设计目标

ATI 授权系统必须满足以下目标：

1. 云端账号、Stripe 订阅和本地运行环境彻底解耦。
2. 本地所有服务入口统一经过主程序转发，授权控制优先落在服务注册、客户端创建和 watchdog 管控链路。
3. 本地离线时仍可短时运行，但不能无限离线绕过授权。
4. 管理员可直接覆盖订阅结果，执行人工授权、试用延长、计划映射和 Stripe 配置。
5. Waiting List 不只是记录名单，还要自动发送邮件通知。
6. 所有用户在注册前必须同意 EULA，且必须明确仅允许运行在 IB Paper 账号上。

## 2. 总体架构

### 2.1 核心原则

ATI 不使用“永久 License Key”模式，而使用“云端 Entitlement + 本地短租约 Lease”模式：

```text
Cloudflare Account/Auth
        +
Stripe Subscription
        +
Admin Override / Trial / Waitlist
        ↓
Cloud Entitlement Service
        ↓
Environment Binding
        ↓
Signed Runtime Lease
        ↓
Local License Agent (inside service-watchdog)
        ↓
Service Registry Gate + Watchdog Enforcement + Client Creation Gate
        ↓
ATI Local Runtime
```

### 2.2 云端组件

- Cloudflare Workers: API、鉴权、Stripe Webhook、管理员后台 BFF
- Cloudflare D1: 账号、订阅、计划、环境绑定、通知、审计、账单镜像
- Durable Objects: 环境绑定并发控制、租约签发串行化、防重复激活
- Cloudflare KV: 公钥、功能开关、缓存态 plan 映射
- Cloudflare Queues: 邮件通知、Telegram 通知、异步统计任务
- Cloudflare Email Service: Waiting List、注册、试用、到期、账单、离线提醒邮件
- Stripe: 产品、价格、订阅、发票、Checkout、Customer Portal

### 2.2.1 云端项目结构

代码层面应拆为独立项目：

```text
cloud/
  backend/   # Cloudflare Workers + D1 + Queues + Durable Objects
  frontend/  # Cloudflare Pages 用户门户与管理员后台
```

职责约束：

- `cloud/backend` 只处理云端账号、授权、Stripe、邮件、Waiting List、管理员接口
- `cloud/frontend` 只处理用户与管理员的浏览器界面
- 本地 `frontend` 仅处理本地系统 UI 与 onboarding 跳转，不承载云端订阅后台

### 2.3 本地组件

- `service-watchdog`: 承载健康检查、容器拉起/停止、License Agent、离线倒计时
- `license-agent` 子模块: 本地授权状态机、租约刷新、签名校验、服务白名单判定
- `service registry gate`: 服务注册前检查授权状态，非法服务不注册
- `client factory gate`: 主程序和其他服务在创建下游客户端前检查当前服务是否被授权

本方案不新增独立 `license-agent` 容器，MVP 直接将其并入现有 `service-watchdog`。后续如需隔离，可从 watchdog 中拆出。

## 3. 产品与授权模型

### 3.1 产品对象

云端只维护单账号订阅，不引入组织、多租户、多 seat。

核心对象：

- `user`: 云端账号
- `plan`: 订阅等级定义
- `subscription`: Stripe 或人工授权后的订阅状态
- `entitlement`: 某订阅在当前时间点可用的运行权限快照
- `environment`: 一套本地运行环境绑定
- `runtime_lease`: 云端签发给本地的短期运行凭证

### 3.2 计划设计

建议计划模型按“能力集”定义，而不是按“月付/年付”定义。

`billing_interval` 只影响价格，不直接控制本地服务；本地只识别 entitlement。

示例：

| Plan | 说明 | 最大环境数 | 允许服务 |
| --- | --- | ---: | --- |
| `starter` | 基础交易工作台 | 1 | `api,account,orders,market_data,risk,strategy,frontend,service-watchdog` |
| `pro` | 含工作台与高级功能 | 1 | `starter + audit + agents + simulation + strategy_studio` |
| `admin_grant` | 管理员人工授权 | 1 或自定义 | 由管理员直接覆盖 |

说明：

- 不再为 `ai_model_ops`、`news`、`backtest` 保留任何 entitlement 字段。
- `simulation`、`audit`、`agents`、`strategy_studio` 可以作为 `pro` 默认包含，也可以由管理员针对 plan 覆盖。

### 3.3 Entitlement 字段

云端向本地下发的授权快照至少包含：

```json
{
  "plan_code": "pro",
  "billing_status": "active",
  "license_status": "active",
  "max_environments": 1,
  "allowed_services": [
    "api",
    "account",
    "orders",
    "market_data",
    "risk",
    "strategy",
    "audit",
    "agents",
    "simulation",
    "strategy_studio",
    "frontend",
    "service-watchdog"
  ],
  "service_policies": {
    "audit": { "nav_visible": true },
    "agents": { "nav_visible": true },
    "simulation": { "enabled": true },
    "strategy_studio": { "enabled": true, "nav_visible": true }
  },
  "grace_policy": {
    "offline_max_hours_after_expiry": 24
  }
}
```

## 4. 本地环境绑定与运行租约

### 4.1 Environment 绑定

首次授权绑定的是“运行环境”而不是“本地用户”。

环境标识建议包含：

- `environment_id`
- `machine_fingerprint_hash`
- `install_id`
- `hostname_hash`
- `docker_host_hash`
- `platform`
- `agent_version`
- `last_seen_at`

本地只上传摘要，不上传原始硬件序列号。

### 4.2 机器指纹

本地 `license-agent` 在首次启动时生成：

```text
machine_fingerprint = SHA256(
  normalized(os, arch, hostname_hash, docker_host_hash, install_secret)
)
```

补充规则：

- `install_secret` 首次安装时生成并持久化到本地卷
- 硬件变更允许小范围漂移，但核心摘要变化时需要重新绑定
- 同一个 `environment_id` 只能对应一个活跃 fingerprint

### 4.3 Runtime Lease

云端签发短期 `runtime_lease`，由本地 `license-agent` 校验并缓存。

建议字段：

```json
{
  "iss": "ati-cloud",
  "aud": "ati-local-runtime",
  "sub": "env_01",
  "user_id": "usr_01",
  "subscription_id": "sub_01",
  "plan_code": "pro",
  "license_status": "active",
  "allowed_services": ["api", "account", "orders", "market_data", "risk", "strategy", "audit", "agents", "simulation", "strategy_studio", "frontend", "service-watchdog"],
  "machine_fingerprint_hash": "sha256:...",
  "issued_at": "2026-05-08T08:00:00Z",
  "expires_at": "2026-05-09T08:00:00Z",
  "offline_hard_deadline_at": "2026-05-10T08:00:00Z",
  "token_version": 7,
  "jti": "lease_01"
}
```

建议：

- `lease_ttl`: 24 小时
- 正常在线续租间隔: 每 15 分钟尝试一次，至少每 6 小时续租成功一次
- 离线硬截止: 到期后最多继续 24 小时

`offline_hard_deadline_at` 必须由云端写入并由本地强制执行，不能只靠云端判断。

## 5. 本地授权控制落点

用户已明确本地所有服务入口均通过主程序转发，并且存在看门狗，因此授权控制落在以下三层。

### 5.1 服务注册发现前置校验

落点：各服务写入 `services:registry` 前。

规则：

1. 服务启动时先向 `license-agent` 请求 `authorize_service(service_name)`。
2. 若服务未出现在 `allowed_services` 中：
   - 服务不写入 `services:registry`
   - 服务不启动对外 REST 接口，直接退出或进入 locked 状态
3. 若授权已过期但仍处于 24h 离线宽限内：
   - 核心服务维持已有运行
   - 新启动服务禁止注册
4. 若授权硬截止已到：
   - 所有服务取消注册
   - 仅保留最小化“授权失效说明页”能力

需要同步的实现点：

- `src/redis_client/service_registry.py` 调用前增加 license gate
- 每个服务 `application.py` 中 `registrar.register()` 之前插入授权判定

### 5.2 下游客户端实例创建前校验

落点：主程序与服务内部的客户端工厂。

规则：

1. 主程序在为 `simulation`、`audit`、`agents`、`strategy_studio` 创建客户端前检查授权。
2. 若对应服务未授权：
   - 不创建客户端实例
   - 主程序不暴露对应转发路由，或返回 `403 feature_not_licensed`
3. 若授权被撤销：
   - 已缓存客户端实例在下一次刷新周期内回收

这样可以避免“容器未停但主程序仍可继续透传调用”。

### 5.3 前端顶部入口显隐

主页面顶部按钮必须按 entitlement 实时显隐，不能仅做点击后报错。

当前明确要求：

- 若 `audit` 服务未授权，则不显示 `audit` 按钮
- 若 `strategy_studio` 服务未授权，则不显示 `studio` 按钮
- 若 `agents` 服务未授权，则不显示 `agents` 按钮

前端建议实现：

1. 登录后先拉取 `/api/app/subscription` 或 `/api/license/environment/current`
2. 从返回的 `allowed_services` 和 `service_policies` 生成导航可见性
3. 顶部导航、侧边快捷入口、路由守卫保持同一份授权快照
4. 若 entitlement 运行期变化，前端收到刷新事件后立即移除未授权入口并跳离当前未授权页面

说明：

- 导航按钮显隐属于前端体验要求，不替代后端授权检查
- 后端仍必须对 `audit`、`agents`、`strategy_studio` 的 API/代理路由做硬校验

### 5.4 本地首装授权引导

用户完成本地初始安装并首次打开前端后，系统必须主动引导用户登录云端并完成支付授权，而不是要求用户自行理解授权流程。

本地前端首装引导页目标：

1. 识别当前环境是否处于 `unbound`
2. 若未绑定，则进入专用 onboarding 流程
3. 引导用户登录云端账号
4. 引导用户完成试用或订阅支付
5. 支付/订阅确认后回到本地前端完成环境激活

首装页建议展示：

- 当前 ATI 本地环境未授权
- 当前设备摘要名称或环境 ID
- 可选 plan 与月付/年付说明
- 默认试用 7 天，试用结束后默认转月付
- “登录云端并继续”
- “查看 EULA”
- “已有账号，直接登录”

本地前端不直接采集 Stripe 卡信息，支付始终在云端 Checkout 页面完成。

### 5.5 Watchdog 强制执行

落点：`service-watchdog`。

`service-watchdog` 新增 `license-agent` 子模块并承担：

- 周期拉取云端租约
- 校验签名、公钥轮换、token_version
- 监控本地正在运行的 ATI 容器
- 对未授权容器执行停止
- 在到期后 24h 强制下线整个系统

强制执行策略：

| 场景 | 行为 |
| --- | --- |
| 在线且授权有效 | 正常运行 |
| 在线且授权被降级 | 停止不在新 entitlement 中的容器，并清理注册 |
| 离线且租约未到期 | 继续运行 |
| 离线且租约已过期但未超过 24h | 前端持续告警；禁止新服务注册；允许用户主动上线续租 |
| 离线且超过 24h | 停止全部 ATI 服务容器，仅保留 watchdog/授权页或直接整套下线 |

建议下线顺序：

1. 停止 `agents`
2. 停止 `strategy_studio`
3. 停止 `simulation`
4. 停止 `audit`
5. 停止 `strategy`
6. 停止 `orders`
7. 停止 `risk`
8. 停止 `market_data`
9. 停止 `account`
10. 停止 `api`
11. 前端改为授权失效页

说明：

- 之所以先停高级功能，是为了在降级时尽量保留最基本的可见性。
- 真正超过 24h 时，必须整套停用，满足“最多过期 24 小时会下线整个系统”要求。

## 6. License Agent 状态机

本地 `license-agent` 状态机定义如下：

| 状态 | 含义 |
| --- | --- |
| `unbound` | 未绑定环境 |
| `active` | 已绑定且租约有效 |
| `grace_offline` | 已离线且超过租约有效期，但仍在 24h 宽限内 |
| `revoked` | 云端已撤销 |
| `expired_hard` | 超过离线 24h 硬截止，必须停机 |
| `locked` | 指纹不匹配、租约签名无效或 token_version 落后 |

状态转移规则：

- `unbound -> active`: 完成首次授权
- `active -> grace_offline`: 本地无法续租且当前时间超过 `expires_at`
- `grace_offline -> active`: 重新上线并成功续租
- `active/grace_offline -> revoked`: 云端取消授权或管理员停用
- `grace_offline -> expired_hard`: 当前时间超过 `offline_hard_deadline_at`
- 任意状态 -> `locked`: 租约签名失败、环境不匹配、重放攻击

## 7. 在线、离线、到期与通知策略

### 7.1 在线续租

- 本地每 15 分钟执行一次心跳和续租尝试
- 心跳内容包含：
  - `environment_id`
  - `lease_jti`
  - `agent_version`
  - `allowed_running_services`
  - `service_health_summary`
  - `last_online_at`

### 7.2 离线检测

云端维护 `environment.last_seen_at`。

判定：

- `15 分钟未心跳`: 标记 `offline_suspected`
- `1 小时未心跳`: 发送首封提醒
- `距离租约过期 < 12 小时且仍离线`: 发送第二封提醒
- `租约过期`: 发送到期提醒
- `过期后 12 小时`: 再提醒一次
- `过期后 24 小时`: 标记 `force_shutdown_expected`

### 7.3 通知渠道

必须支持：

- 邮件
- Telegram

邮件由 Cloudflare Email Service 发送。

Telegram 由 Worker 调用 Bot API 发送；用户可在云端 Dashboard 中绑定 `telegram_chat_id`，管理员可查看通知状态但不可读取历史私聊正文。

### 7.4 本地硬停机

本地不依赖云端“实时下发停机命令”。

本地依据已缓存租约中的：

- `expires_at`
- `offline_hard_deadline_at`

自行判断是否必须停机。这保证用户离线时仍能被本地规则强制收敛。

## 8. 云端平台前端设计

### 8.1 公开站点

页面：

- Landing
- Pricing
- Waiting List
- Login / Register
- EULA / Privacy / Risk Disclosure

Landing 核心内容：

- 只支持 IB Paper 账号
- 本系统仅用于教育、研究与工作流演示
- 明确声明不支持 `ai_model_ops/news/backtest`
- 展示 Plan 差异与本地可运行模块

### 8.1.1 本地首装引导页

除了云端公开站点，本地前端还必须增加“首装授权引导页”。

触发条件：

- `license-agent` 返回 `unbound`
- 当前没有有效 `environment_id`
- 当前没有有效 `runtime_lease`

页面流程建议：

1. 前端加载 `/api/license/environment/current`
2. 若状态为 `unbound`，进入 `Local Onboarding`
3. 点击“登录云端并继续”后，请求本地后端生成云端跳转链接
4. 浏览器打开云端登录页，登录后进入云端订阅/Checkout 页面
5. 用户完成试用确认或支付后，云端跳回本地前端回调地址
6. 本地前端轮询或订阅本地激活状态，拿到租约后自动进入正常工作台

首装引导页状态：

- `detecting_environment`
- `login_required`
- `subscription_required`
- `checkout_in_progress`
- `activation_pending`
- `activated`
- `activation_failed`

说明：

- 若用户已在云端登录且已有有效订阅，则可跳过支付，直接进入激活确认
- 若用户没有有效订阅，则云端必须展示试用/订阅选择，再进入 Checkout
- 若用户已有试用资格，则默认进入 7 天试用并创建自动转月付的订阅计划

### 8.2 Waiting List

流程：

1. 用户提交邮箱、姓名、使用场景、地区、是否已有 IB Paper
2. 系统校验 Turnstile
3. 写入 `waitlist_entries`
4. 异步发送两类邮件：
   - 给用户的确认邮件
   - 给运营/管理员的新增提醒

状态：

- `pending`
- `reviewed`
- `invited`
- `converted`
- `rejected`

Waiting List 页面需展示：

- 已登记确认
- 若获邀将收到邮件
- 邮件未收到时的重发入口

### 8.3 用户 Dashboard

用户后台页面：

- `Overview`
- `Subscription`
- `Environment`
- `Invoices`
- `Notifications`
- `Security`
- `EULA Records`

各页面要求：

- `Overview`: 当前 plan、授权状态、最近心跳、离线告警、试用剩余时间
- `Subscription`: Stripe 状态、月付/年付、续费日期、试用截止、升级/降级入口
- `Environment`: 当前绑定环境、最近 IP、最后在线时间、解绑按钮
- `Invoices`: Stripe 发票列表、支付状态、下载链接
- `Notifications`: 邮件/Telegram 开关、通知历史摘要
- `Security`: 登录会话、2FA 预留位
- `EULA Records`: 当前生效版本、用户同意时间、IP、版本号

首次激活相关要求：

- Dashboard 应显示“待激活本地环境”列表或最近一次激活请求
- 若用户从本地前端跳转而来，云端需保留 `activation_session` 上下文
- 支付成功后，Dashboard 或专用回调页需提供“返回本地并完成授权”

### 8.4 管理员后台

管理员后台需要参考常见订阅 SaaS 管理界面，至少提供以下页面：

- `Admin Overview`
- `Users`
- `Subscriptions`
- `Plans`
- `Entitlements`
- `Environments`
- `Waitlist`
- `Billing / Stripe`
- `Invoices`
- `Notifications`
- `Audit Logs`
- `System Settings`

关键能力：

1. 直接授权免支付
2. 延长或设置试用期
3. 修改某订阅等级映射到的服务/容器
4. 配置 Stripe 测试/正式账号
5. 查看用户支付详情、授权详情、环境详情
6. 查看 Stripe 账单、发票、Webhook 状态
7. 查看通知发送结果
8. 手动解绑环境
9. 手动撤销授权
10. 导出统计数据

## 9. 管理员后台交互详细设计

### 9.1 用户详情页

用户详情页至少显示：

- 基本资料
- 注册来源
- Waitlist 转化路径
- 是否同意最新 EULA
- 当前订阅
- 当前 entitlement 快照
- 当前绑定环境
- 最近 30 天心跳
- 最近通知
- 最近支付
- 最近发票

管理员操作按钮：

- `Grant License`
- `Start Trial`
- `Extend Trial`
- `Pause License`
- `Revoke License`
- `Unbind Environment`
- `Resend Welcome Email`
- `Send Expiry Reminder`
- `Open Stripe Customer`

### 9.2 计划与 Entitlement 配置页

计划页需可视化编辑：

- 计划编码
- 展示名称
- 默认试用天数
- 默认试用结束后自动转入的 Stripe price
- 月付 price
- 年付 price
- 年付折扣说明或等效折扣率
- 默认允许服务列表
- 是否允许 `simulation`
- 是否允许 `agents`
- 是否允许 `strategy_studio`
- 最大环境数
- 默认离线宽限小时数

注意：

- 页面上显示“服务/容器”时，后端实际以 `allowed_services` 为准。
- `service-watchdog`、`frontend` 始终为系统保留项，不允许从 entitlement 中删掉。

### 9.3 Stripe 设置页

需要支持：

- 选择 `test` 或 `live`
- 存储对应的：
  - `publishable_key`
  - `secret_key`
  - `webhook_signing_secret`
  - `price_id` 映射
- 可测试 webhook
- 可查看最近 webhook 事件与失败原因

建议：

- 同一时刻仅允许一个 mode 生效
- 所有 Stripe 配置更新写入审计日志

### 9.4 统计页

管理员统计页建议包括：

- 活跃订阅数
- Trial 用户数
- Waitlist 转化率
- 最近 30 天新增用户
- 过期未上线用户数
- 通知送达率
- Stripe 支付成功率
- 各 plan 的环境绑定数量

## 10. 云端后端对象模型

### 10.1 `users`

字段建议：

- `id`
- `email`
- `password_hash` 或外部登录标识
- `status`
- `created_at`
- `updated_at`
- `agreed_eula_version`
- `agreed_eula_at`
- `telegram_chat_id`
- `notification_email`

### 10.2 `plans`

- `id`
- `code`
- `name`
- `status`
- `billing_mode`
- `default_trial_days`，默认值为 `7`
- `monthly_price_id`
- `yearly_price_id`
- `annual_discount_percent`
- `max_environments`
- `allowed_services_json`
- `grace_policy_json`
- `created_at`
- `updated_at`

### 10.3 `subscriptions`

- `id`
- `user_id`
- `source` (`stripe`, `admin_grant`, `trial`)
- `stripe_customer_id`
- `stripe_subscription_id`
- `plan_id`
- `status`
- `trial_ends_at`
- `auto_convert_to_price_id`
- `billing_interval`
- `current_period_end`
- `cancel_at_period_end`
- `granted_by_admin_id`
- `created_at`
- `updated_at`

### 10.4 `subscription_overrides`

用于管理员直接覆盖 entitlement。

- `id`
- `subscription_id`
- `override_type` (`grant`, `trial_extension`, `service_override`, `pause`, `revoke`)
- `allowed_services_json`
- `trial_ends_at`
- `reason`
- `operator_user_id`
- `created_at`
- `expires_at`

### 10.5 `environments`

- `id`
- `user_id`
- `subscription_id`
- `machine_fingerprint_hash`
- `install_id`
- `hostname_hash`
- `platform`
- `status`
- `bound_at`
- `last_seen_at`
- `last_ip_hash`
- `last_lease_expires_at`
- `offline_hard_deadline_at`

### 10.5.1 `activation_sessions`

用于串联“本地前端 -> 云端登录 -> Checkout -> 回跳本地 -> 激活环境”流程。

- `id`
- `user_id`
- `environment_id`
- `machine_fingerprint_hash`
- `selected_plan_code`
- `selected_billing_interval`
- `status`
- `return_url`
- `checkout_session_id`
- `created_at`
- `expires_at`

### 10.6 `runtime_leases`

- `id`
- `environment_id`
- `jti`
- `token_version`
- `issued_at`
- `expires_at`
- `offline_hard_deadline_at`
- `revoked_at`

### 10.7 `waitlist_entries`

- `id`
- `email`
- `name`
- `region`
- `use_case`
- `has_ib_paper`
- `status`
- `invited_at`
- `converted_user_id`
- `created_at`

### 10.8 `notification_deliveries`

- `id`
- `user_id`
- `environment_id`
- `channel` (`email`, `telegram`)
- `template_code`
- `status`
- `provider_message_id`
- `sent_at`
- `error_message`

### 10.9 `stripe_accounts`

- `id`
- `mode` (`test`, `live`)
- `publishable_key_ref`
- `secret_key_ref`
- `webhook_secret_ref`
- `is_active`
- `updated_by`
- `updated_at`

### 10.10 `audit_logs`

- `id`
- `actor_type`
- `actor_id`
- `action`
- `target_type`
- `target_id`
- `payload_json`
- `created_at`

## 11. 云端 API 设计

### 11.1 Public API

- `POST /api/public/waitlist`
- `POST /api/public/waitlist/resend-confirmation`
- `GET /api/public/plans`
- `GET /api/public/eula/current`

### 11.2 Auth API

- `POST /api/auth/register`
- `POST /api/auth/login`
- `POST /api/auth/logout`
- `POST /api/auth/password/forgot`

注册时强制要求：

- 勾选 EULA
- 记录 `eula_version`
- 未同意不得创建账号

试用策略要求：

- 新用户默认试用 7 天
- 试用开始后默认自动创建“试用结束后转月付”的订阅意图
- 管理员可在后台修改默认试用天数，也可为单用户延长试用
- 用户在订阅页面可主动改选年付；若未改选，则试用结束后默认转为月付

### 11.3 Subscription API

- `GET /api/app/subscription`
- `POST /api/app/subscription/checkout`
- `POST /api/app/subscription/portal`
- `POST /api/app/subscription/trial/request`
- `POST /api/app/subscription/change-billing-interval`

### 11.3.1 首装引导与激活 API

本地前端 / 本地主程序需要补充以下流程接口：

- `POST /api/license/onboarding/start`
- `GET /api/license/onboarding/:session_id`
- `POST /api/license/onboarding/complete`

建议流程：

1. 本地前端调用 `POST /api/license/onboarding/start`
2. 本地后端携带：
   - `machine_fingerprint_hash`
   - `install_id`
   - `return_url`
   - 可选 `selected_plan_code`
   - 可选 `selected_billing_interval`
3. 云端创建 `activation_session`
4. 云端返回：
   - `activation_session_id`
   - `login_or_checkout_url`
5. 用户在浏览器中完成登录、试用确认或支付
6. 云端重定向回本地 `return_url`
7. 本地前端调用 `POST /api/license/onboarding/complete` 或轮询 `GET /api/license/onboarding/:session_id`
8. 本地完成 `environment` 绑定并换取 `runtime_lease`

### 11.4 Environment / License API

- `POST /api/license/activate`
- `POST /api/license/renew`
- `POST /api/license/heartbeat`
- `POST /api/license/unbind`
- `GET /api/license/environment/current`

返回值必须包含：

- 当前 entitlement
- 当前环境状态
- 当前租约过期时间
- 离线硬截止时间

补充要求：

- `POST /api/license/activate` 必须支持由 `activation_session_id` 完成最终环境绑定
- `GET /api/license/environment/current` 需要返回 onboarding 所需的本地状态，至少包括：
  - `license_state`
  - `environment_id`
  - `activation_required`
  - `activation_session_id`
  - `available_plans`

### 11.5 Admin API

- `GET /api/admin/users`
- `GET /api/admin/users/:id`
- `POST /api/admin/users/:id/grant-license`
- `POST /api/admin/users/:id/extend-trial`
- `POST /api/admin/users/:id/revoke-license`
- `POST /api/admin/users/:id/unbind-environment`
- `GET /api/admin/plans`
- `PUT /api/admin/plans/:id`
- `GET /api/admin/stripe/settings`
- `PUT /api/admin/stripe/settings`
- `GET /api/admin/stripe/invoices`
- `GET /api/admin/waitlist`
- `POST /api/admin/waitlist/:id/invite`
- `GET /api/admin/statistics`

## 12. Stripe 设计

### 12.1 原则

- Stripe 只负责计费事实，不直接决定本地运行细节
- 本地只认云端 entitlement
- 管理员可以绕过 Stripe 直接授权

### 12.2 计费周期

用户可以选择：

- 月付
- 年付

其中年付应提供优惠，推荐在 `plans` 中显式配置：

- `monthly_price_id`
- `yearly_price_id`
- `annual_discount_percent`

前端展示要求：

- Pricing 页面同时展示月付与年付价格
- 用户后台可查看当前 `billing_interval`
- 若当前处于试用期，应明确显示“试用结束后默认转月付”
- 本地首装引导页也必须展示月付/年付选择，但支付行为仍在云端完成

### 12.3 试用与自动转订阅

默认试用规则：

- 默认试用时长为 7 天
- 默认自动开始月付订阅
- 管理员可在后台修改默认试用天数
- 管理员可对单用户单独延长或覆盖试用结束时间

实现建议：

1. 用户注册后进入 `trialing`
2. 云端创建带 trial 的 Stripe Subscription Schedule 或直接创建带 `trial_end` 的 subscription
3. 默认绑定月付 `price_id`
4. 若用户在 trial 期间改选年付，则在 trial 结束前把后续 price 切换为年付

与本地首装引导的配合要求：

- 若用户从本地首装引导进入云端，且选择“先试用”，则云端在创建 trial 后直接返回激活确认页
- 若用户从本地首装引导进入云端，且选择“直接订阅”，则先完成 Checkout，再回到激活确认页
- 无论试用还是支付，最终都必须回到“绑定当前本地环境并签发首个 runtime lease”

### 12.4 订阅来源

订阅可来自：

- `stripe`
- `trial`
- `admin_grant`

### 12.5 状态归一化

建议归一为：

- `trialing`
- `active`
- `past_due`
- `canceled`
- `revoked`
- `paused`

本地允许运行的状态：

- `trialing`
- `active`

### 12.6 发票与账单

管理员后台和用户后台均需可查看：

- 最近账单
- 发票状态
- 金额
- 付款时间
- 下载地址

## 13. Waiting List 与邮件通知设计

### 13.1 发送链路

`POST /api/public/waitlist` 成功后：

1. 写 `waitlist_entries`
2. 写 `notification_jobs`
3. 推入 Cloudflare Queue
4. Queue Consumer 调用 Cloudflare Email Service 发信
5. 结果写回 `notification_deliveries`

### 13.2 邮件模板

至少包括：

- `waitlist_confirmation`
- `waitlist_invite`
- `welcome_after_registration`
- `trial_started`
- `trial_expiring`
- `subscription_activated`
- `subscription_payment_failed`
- `license_offline_warning`
- `license_expired`
- `license_force_shutdown`

### 13.3 Cloudflare 邮件实现约束

当前推荐直接使用 Cloudflare Email Service 的 Workers 绑定或 REST API 完成事务邮件发送。Cloudflare 官方文档已支持：

- Workers 绑定发送
- REST API 发送
- 发信域名配置
- 发送限额与状态管理

设计建议：

- Worker 内优先使用绑定发送
- 批量或异步任务经 Queue 消费发送
- 模板渲染和发送结果持久化在 D1

## 14. Telegram 通知设计

Telegram 为可选渠道，但“离线即将硬停机”建议默认开启。

流程：

1. 用户在 Dashboard 绑定 Telegram
2. 系统保存 `telegram_chat_id`
3. Notification Queue 消费器根据模板组装文本
4. Worker 调用 Telegram Bot API
5. 成功/失败写回 `notification_deliveries`

通知触发场景：

- 试用即将结束
- 租约已过期
- 离线超过 12 小时
- 离线距离强制下线不足 6 小时

## 15. EULA 集成设计

注册流程必须加入 EULA 同意，且需版本化。

要求：

1. 注册页展示摘要和完整协议链接
2. 用户必须勾选“我已阅读并同意”
3. 后端保存：
   - `eula_version`
   - `agreed_at`
   - `ip_hash`
   - `user_agent_hash`
4. EULA 更新为强制版本时，用户下次登录必须重新确认

协议内容单独维护在 [docs/cloud/eula.md](/Users/chenyu/work/opensource/algo-trader/docs/cloud/eula.md)。

协议中的产品强约束必须包括：

- 仅允许运行在 IB Paper 账号
- 禁止连接 IB Live 账号
- 若用户违反该限制，全部后果由用户自行承担
- 系统中的策略、交易、分析与输出仅用于教育和研究，不构成投资建议

## 16. 安全设计

### 16.1 本地不保存 Stripe 凭据

本地只保存：

- 当前租约
- 云端公钥缓存
- 本地 install secret

不得保存：

- Stripe secret key
- 管理员 token
- Cloudflare API token

### 16.2 签名与轮换

- 云端私钥只在 Worker Secrets 或受控密钥服务中使用
- 本地缓存公钥集合，按 `kid` 轮换
- 若租约 `kid` 未知，本地先拉取公钥再校验

### 16.3 幂等与防重放

- `activate`、`renew`、`heartbeat` 请求包含 `nonce`
- 服务端记录短期 `nonce` 或 `request_id`
- 同一 `jti` 被撤销后不可再续租

### 16.4 审计

以下操作必须写 `audit_logs`：

- 管理员直接授权
- 延长试用
- 修改计划 entitlement
- 切换 Stripe 模式
- 解绑环境
- 撤销授权
- 重发 EULA 或通知

## 17. 开发与落地顺序

### Phase 1

- 完成 `plans/subscriptions/environments/runtime_leases` 数据模型
- 完成注册、登录、Waiting List、EULA 流程
- 完成 Cloudflare Email Service 邮件发送链路

### Phase 2

- 完成 Stripe Checkout、Webhook、Invoice 展示
- 完成管理员后台基础页和手工授权能力

### Phase 3

- 在 `service-watchdog` 中实现 `license-agent`
- 实现租约拉取、签名校验、离线状态机

### Phase 4

- 在各服务注册逻辑前加入授权 gate
- 在主程序客户端工厂前加入授权 gate
- 完成 unauthorized 服务停止策略

### Phase 5

- 完成 Telegram 通知
- 完成统计页、导出、审计增强
- 完成计划覆盖、Stripe test/live 切换

## 18. 与当前代码基线的对齐要求

本方案与现有代码基线的直接对齐点如下：

1. `service-watchdog` 已存在，License Agent 直接并入该进程。
2. `services:registry` 已是现有服务发现注册键，授权 gate 必须落在注册之前。
3. `APP_MANAGED_SERVICES` 和 watchdog 对 Docker 容器已有停止/重启能力，可直接扩展为“按 entitlement 停止未授权容器”。
4. 主程序已通过聚合和转发访问下游服务，未授权服务应在主程序客户端层直接收口。
5. 前端当前已存在 `/agents` 路由，顶部导航中的 `audit`、`studio`、`agents` 必须由 entitlement 驱动显隐，而不是仅依赖前端静态路由表。
6. 本地前端需要新增“首装授权引导页”，并与云端登录、Checkout、激活回调串联。
7. `ai_model_ops/news/backtest` 已从本方案范围中剔除，不再进入 entitlement 和管理后台配置。

## 19. 最终结论

ATI 的授权控制不能只做“云端支付成功”或“本地放一个 license key”。

正确落地方式是：

1. 云端以 Cloudflare + Stripe 维护账号、订阅、计划、通知、管理员操作。
2. 本地以 `service-watchdog` 内置 `license-agent` 维护短租约、离线宽限、环境绑定和容器执行。
3. 授权限制同时落在：
   - 服务注册发现前
   - 下游客户端创建前
   - watchdog 容器停启层
4. 离线到期后最多保留 24 小时，之后整套系统必须下线。
5. 注册必须绑定 EULA，同意“仅限 IB Paper、禁止 Live、仅教育研究用途”的强约束。
