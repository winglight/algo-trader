下面是一套适合 **ATI / Algo Trader for IB 本地部署 + 云端订阅授权** 的完整方案。核心原则是：**云端只负责账号、订阅、机器绑定、授权额度；本地系统只负责运行与本地业务登录，两者彻底解耦。**

---

# 一、总体设计结论

推荐采用：

> **Cloudflare 授权平台 + Stripe 订阅 + 本地 License Agent / Watchdog 授权门禁 + 短期签名运行凭证**

不要把云端账号密码直接写进本地系统，也不要让每个业务容器直接调用 Stripe。正确边界应是：

```text
云端账号 / Stripe 订阅
        ↓
云端 Entitlement 授权额度
        ↓
机器绑定 / 环境绑定
        ↓
签发 24h 左右的本地运行 Token
        ↓
本地 License Agent 校验并控制容器/服务启动
        ↓
ATI 本地服务运行
```

参考类似产品的做法，Keygen 这类软件授权平台通常使用 **license + machine activation + fingerprint + heartbeat / checkout** 的模式：激活机器至少需要 license 和设备 fingerprint，fingerprint 可以是机器 GUID 的 SHA-256/HMAC 摘要，而不是直接上传硬件原始信息；同时它也明确提醒不要把高权限 token 嵌入客户端软件中。([Keygen][1])

这正好适合 ATI：用户本地部署的是容器系统，但真正需要控制的是 **账号订阅是否有效、绑定了几台运行环境、允许启动哪些服务、允许多少服务实例/容器实例**。

---

# 二、本地系统授权与验证方案

## 1. 本地组件设计

建议在 ATI 本地部署中增加一个明确的授权边界：

```text
ati-license-agent / watchdog
```

可以有两种实现：

| 方案                           | 说明                           | 推荐程度        |
| ---------------------------- | ---------------------------- | ----------- |
| A. 独立 `ati-license-agent` 容器 | 专门负责授权、token 缓存、服务白名单、容器数量检查 | 最推荐         |
| B. 合并进现有 watchdog 容器         | 复用现有看门狗，增加 license 模块        | 可行，MVP 可用   |
| C. 每个服务独立连云端校验               | 每个容器都调用云端授权                  | 不推荐，复杂且故障面大 |

**建议：MVP 阶段把 license 模块合入 watchdog；正式版拆成 `ati-license-agent`。**

本地容器结构可以变成：

```text
frontend
base-service-1
base-service-2
base-service-3
base-service-4
base-service-5
base-service-6
advanced-service-1
advanced-service-2
advanced-service-3
advanced-service-4
watchdog / license-agent
```

其中：

```text
license-agent 是本地唯一授权裁判
业务服务启动时必须向 license-agent 请求运行许可
frontend 只显示授权状态，不直接做授权判断
watchdog 负责发现异常容器、过期 token、服务越权运行
```

---

## 2. 机器唯一 ID 与授权码设计

用户要求“根据机器环境生成唯一 ID 和授权码”。这里要避免一个常见错误：**不要直接把 CPU 序列号、MAC、磁盘号等原始硬件信息上传到云端。**

推荐生成三层 ID：

```text
1. machine_fingerprint
2. environment_id
3. activation_code / authorization_code
```

### 2.1 machine_fingerprint

本地 license-agent 第一次启动时收集以下信息：

```json
{
  "os": "linux|macos|windows|wsl",
  "machine_guid": "...",
  "docker_host_id": "...",
  "disk_serial_hash": "...",
  "mac_hashes": ["..."],
  "cpu_arch": "x86_64|arm64",
  "hostname_hash": "...",
  "install_secret_id": "..."
}
```

然后本地生成：

```text
machine_fingerprint = HMAC-SHA256(local_install_secret, normalized_machine_profile)
```

注意：

```text
上传云端的永远是 machine_fingerprint_hash
不上传原始硬件信息
```

类似 Keygen 的建议是可以用机器 GUID 的 SHA-256 作为 fingerprint，HMAC 会更适合隐私保护；同时虚拟化/云环境需要考虑 fingerprint 容错。([Keygen][1])

### 2.2 environment_id

`environment_id` 由云端签发，不由本地生成。

示例：

```text
env_01HX_ATI_7F3K9Q2M
```

它代表：

```text
某个云端账号绑定的一套 ATI 本地运行环境
```

不是本地用户，也不是本地登录账号。

### 2.3 activation_code

第一次授权时，本地生成一次性授权码：

```text
ATI-ACT-7K4D-M9Q2-P6RW
```

它由以下内容生成：

```text
activation_code = Base32(HMAC-SHA256(device_private_key, machine_fingerprint + nonce + timestamp))
```

用途：

```text
1. 展示给用户
2. 嵌入打开的云端授权 URL
3. 让云端知道这次授权请求来自某台具体机器
4. 防止复制旧授权链接重复激活
```

---

## 3. 首次授权流程

首次部署本地 ATI 后，用户访问本地前端时，如果未授权，显示：

```text
当前 ATI 环境尚未授权
[前往云端授权]
```

流程如下：

```text
1. 用户本地运行 docker compose up
2. license-agent 启动，生成 machine_fingerprint 和 device key pair
3. 本地 frontend 调用 license-agent，发现无有效 token
4. frontend 显示“授权此机器”
5. 点击后打开云端 URL：

   https://ati.example.com/authorize?
     activation_code=ATI-ACT-xxxx
     machine_challenge=...
     device_pubkey=...
     return_url=http://localhost:xxxx/license/callback

6. 用户在云端登录账号
7. 云端检查：
   - 账号是否存在
   - Stripe 订阅是否 active / trialing
   - 当前 plan 允许几个 environment
   - 是否已有绑定机器
   - 是否超过服务/容器额度

8. 如果允许，云端展示：

   是否授权这台机器运行你的 ATI 订阅？
   机器名：MacBook-Pro.local
   系统：macOS arm64
   首次请求时间：xxxx
   当前订阅：Pro Monthly
   可运行服务：base + strategy-studio + simulation 等

9. 用户点击确认
10. 云端绑定 environment
11. 云端签发短期 license token
12. 本地 license-agent 保存 token
13. 本地 ATI 服务进入可运行状态
```

这里的云端用户登录和本地 ATI 登录完全无关。本地 ATI 可以有自己的用户名/密码，也可以关闭本地登录；这不会影响云端授权。

---

## 4. 本地运行 Token 设计

不要使用永久 license key。推荐使用：

```text
短期签名 entitlement token
```

格式可以是 JWT/JWS，也可以是自定义 signed JSON。推荐 JWS / JWT，云端用私钥签名，本地用公钥验证。

Token TTL：

```text
默认 24 小时
本地每 4-6 小时自动续约
网络异常允许 48-72 小时 grace window
```

这样比“每天手动授权一次”更可靠，尤其 ATI 涉及交易系统，不能因为短时网络问题导致本地服务突然停掉。

示例 payload：

```json
{
  "iss": "ati-cloud",
  "aud": "ati-local-runtime",
  "schema_version": "1.0",
  "account_id": "acct_xxx",
  "subscription_id": "sub_xxx",
  "environment_id": "env_xxx",
  "machine_fingerprint_hash": "sha256:xxx",
  "plan_id": "pro_monthly",
  "billing_status": "active",
  "entitlements": {
    "max_environments": 1,
    "max_service_instances": 12,
    "allowed_services": [
      "frontend",
      "market-data-service",
      "strategy-service",
      "orders-service",
      "risk-service",
      "audit-service",
      "strategy-studio",
      "watchdog"
    ],
    "advanced_services": [
      "strategy-studio",
      "simulation"
    ],
    "features": [
      "paper-trading",
      "backtest",
      "workflow-preset-import"
    ]
  },
  "iat": 1778140800,
  "exp": 1778227200,
  "jti": "tok_xxx",
  "kid": "ati-signing-key-2026-05"
}
```

云端 Worker 可以使用 Web Crypto 做签名/验签相关工作；Cloudflare Workers runtime 支持 Web Crypto API，并通过 `crypto.subtle` 提供常见加密能力。([Cloudflare Docs][2])

---

## 5. 本地如何控制容器和服务

这里要区分两个概念：

```text
容器数量控制 ≠ 真正的授权安全
服务授权控制才是核心
```

因为用户拥有本地机器 root 权限，单纯数 Docker 容器很容易被绕过。更可靠的做法是：

```text
1. 用订阅等级控制 allowed_services
2. 用 license-agent 控制服务启动
3. 用 watchdog 检查实际运行容器是否越权
4. 用每个服务内部 license SDK 做二次校验
```

### 5.1 启动前校验

推荐提供统一启动命令：

```bash
ati up
ati down
ati license status
ati license activate
ati license unbind
```

`ati up` 做以下事情：

```text
1. 检查本地 token 是否有效
2. 如果无效，调用云端续约
3. 读取 allowed_services
4. 生成 docker compose profiles
5. 只启动当前订阅允许的服务
```

示例：

```bash
ati up --profile base
ati up --profile pro
ati up --service strategy-studio
```

但用户也可能绕过 CLI，直接 `docker compose up`。所以还需要服务内部校验。

### 5.2 服务启动时校验

每个后端服务启动时调用：

```http
POST http://license-agent:8170/v1/local/authorize-service
```

请求：

```json
{
  "service_name": "strategy-studio",
  "service_version": "2.1.0",
  "image_digest": "sha256:xxx",
  "container_id": "xxx",
  "project_id": "ati-default"
}
```

返回：

```json
{
  "allowed": true,
  "reason": "licensed",
  "environment_id": "env_xxx",
  "expires_at": "2026-05-08T12:00:00Z"
}
```

如果不允许：

```json
{
  "allowed": false,
  "reason": "service_not_in_plan",
  "required_plan": "pro"
}
```

服务必须拒绝启动或进入 degraded mode。

### 5.3 Watchdog 运行中检查

watchdog / license-agent 周期性检查：

```text
1. 当前 token 是否过期
2. 当前运行服务是否超过 allowed_services
3. 当前容器实例数量是否超过 max_service_instances
4. 是否存在未登记的 ATI 容器
5. 是否存在同一个 environment_id 被复制到另一台机器
```

如果发现越权：

```text
轻度：前端提示 + audit log
中度：停止未授权高级服务
重度：本地进入 license_error 状态
```

注意：要避免因网络短暂故障直接杀掉交易服务。建议策略是：

```text
token 未过期：继续运行
token 过期但仍在 grace window：禁止新部署，允许已有核心服务继续运行
grace window 结束：高级服务停止，基础只保留 license 页面和安全退出能力
```

---

## 6. 订阅等级与授权额度模型

不要直接把“月付/年付”写死进本地逻辑。月付/年付只是 billing interval，真正控制本地的是 plan entitlement。

示例：

| Plan            | 月付/年付 | 绑定环境数 | 允许服务                                 | 授权容器/服务实例数 |
| --------------- | ----: | ----: | ------------------------------------ | ---------: |
| Basic           |    支持 |     1 | frontend + 6 基础后端 + watchdog         |          8 |
| Pro             |    支持 |     1 | Basic + strategy-studio + audit/高级分析 |         10 |
| Advanced        |    支持 |     1 | Pro + 4 高级服务                         |         12 |
| Developer / Lab |    支持 |     2 | 全部服务                                 |         24 |

你现在的需求里强调：

```text
云平台就一个账号订阅不同等级产品
不要组织
不要多用户
默认一个账号只能绑定一个运行环境
```

所以 MVP 可以先实现：

```json
{
  "max_environments": 1,
  "allowed_services": [],
  "max_service_instances": 12
}
```

后续如果确实要卖多环境版本，只需要把 plan 里的 `max_environments` 从 1 改成 2 或更多，不需要引入组织、多用户、团队席位。

---

## 7. 解绑与换机器机制

云端账号默认只能绑定一个环境。

用户要换机器时：

```text
1. 登录云端 Dashboard
2. 进入 License / Environment
3. 点击 Unbind current machine
4. 云端将旧 environment 标记为 revoked
5. token_version + 1
6. 旧机器本地 token 最迟 24h 后失效
7. 新机器重新授权
```

为了防止账号共享，建议增加：

```text
1. 每 24 小时最多解绑 1 次
2. 每 30 天最多解绑 3 次
3. 管理员可手动重置
4. 异常频繁解绑进入 review 状态
```

不建议让用户无限自助解绑，否则订阅账号很容易被多人轮流使用。

---

## 8. 本地安全边界与现实限制

必须明确一点：

> 只要软件完整运行在用户本地，并且用户拥有机器管理员权限，就无法做到绝对防破解。

所以本方案的目标不是“数学上不可破解”，而是：

```text
1. 正常用户体验顺滑
2. 付费订阅与服务权限强绑定
3. 复制部署、共享账号、越权运行成本显著提高
4. 云端可撤销、可审计、可限额
5. 本地短期离线仍可运行，避免影响交易稳定性
```

高价值服务可以进一步加固：

```text
1. 高级服务镜像私有化，需登录 GHCR 或你的 registry 拉取
2. 高级策略 SPEC / Preset 从云端签名下载
3. 高级服务启动时必须验证云端签名 token
4. 镜像加入 image digest 白名单
5. 发布包使用签名 manifest
6. 本地服务间通信要求 license-agent 下发短期 service session
```

---

# 三、云端平台前后端设计方案

## 1. 云端技术选型

基于你的约束，推荐：

```text
Cloudflare Workers：API + SSR/路由
Workers Static Assets 或 Pages：Landing / Dashboard 前端
Cloudflare D1：关系型数据
Durable Objects：机器绑定与授权并发控制
KV：低频配置缓存
R2：导出文件、日志归档、视频缩略图/资源
Stripe：订阅、支付、Customer Portal
Turnstile：登录、waiting list、防刷
```

Cloudflare Workers 现在可以把静态资源和 Worker 逻辑作为一个整体部署，适合同时承载 landing page、SPA dashboard 和 API。([Cloudflare Docs][3])
D1 是 Cloudflare 的托管 serverless SQL 数据库，支持 SQLite 语义、灾难恢复、Worker/HTTP API 访问，适合存储用户、订阅、机器绑定、waiting list、audit log 等关系数据。([Cloudflare Docs][4])
Durable Objects 适合处理“一个账号只能绑定一个机器环境”这种需要强一致串行化的状态，因为每个 Durable Object 有全局唯一名称和强一致存储。([Cloudflare Docs][5])
R2 适合存储导出文件、日志归档、产品资源等对象数据。([Cloudflare Docs][6])
Turnstile 可用于保护 login、signup、waiting list 等表单，并在服务端验证 token。([Cloudflare Docs][7])

---

## 2. 云端页面结构

建议云端站点分为四块：

```text
/
  Landing page

/waitlist
  发布前 waiting list

/app
  用户 Dashboard

/admin
  管理员后台
```

### 2.1 Landing Page

首页内容：

```text
1. 产品定位
   - Algo Trader for IB
   - Local-first trading system
   - Cloud-authorized subscription

2. 核心卖点
   - 本地运行，数据和交易环境在用户机器
   - 云端只做订阅和授权
   - 支持 IBKR
   - 支持 Strategy Studio / SPEC / Preset
   - 支持不同订阅等级解锁不同服务

3. 安装教程
   - Docker 安装
   - IB Gateway 配置
   - ATI 启动
   - 云端授权
   - YouTube 视频教程

4. Pricing
   - Basic / Pro / Advanced
   - Monthly / Yearly

5. CTA
   - Join Waiting List
   - Subscribe
   - Login
```

YouTube 视频只需要保存：

```json
{
  "title": "Install ATI on Mac",
  "youtube_id": "xxxx",
  "sort_order": 1,
  "status": "published"
}
```

不需要自己托管视频。

---

### 2.2 Waiting List 页面

发布前主 CTA 应该是 waiting list，而不是直接购买。

字段：

```json
{
  "email": "user@example.com",
  "name": "optional",
  "use_case": "futures|stocks|options|research|other",
  "platform": "mac|windows|linux|vps",
  "ibkr_account_type": "paper|live|none",
  "expected_plan": "basic|pro|advanced|unknown",
  "source": "youtube|x|medium|direct|other"
}
```

安全措施：

```text
1. Turnstile
2. IP hash
3. User-Agent hash
4. email lowercase + unique index
5. 每 IP 每小时限制提交次数
```

---

### 2.3 用户 Dashboard

用户登录后看到：

```text
Account
Subscription
Environment
License Status
Billing Portal
Downloads / Installation
Tutorials
```

核心页面：

```text
/app/subscription
/app/license
/app/downloads
/app/tutorials
/app/billing
```

`/app/license` 显示：

```text
当前订阅：Pro Monthly
状态：active
当前绑定环境：MacBook-Pro.local
environment_id：env_xxx
最后心跳：2026-05-07 19:30
Token 到期：2026-05-08 19:30
允许服务：xxx
允许环境数：1
解绑按钮
```

---

### 2.4 管理员后台

管理员页面：

```text
/admin/users
/admin/subscriptions
/admin/environments
/admin/machines
/admin/payments
/admin/waitlist
/admin/audit-logs
/admin/settings
```

管理员能力：

```text
1. 查看用户
2. 查看订阅状态
3. 查看 Stripe customer/subscription id
4. 查看机器绑定
5. 手动解绑机器
6. 手动冻结账号
7. 查看 waiting list
8. 导出 CSV
9. 查看授权失败日志
10. 查看异常频繁换机账号
```

管理员页面建议用 Cloudflare Access 或独立 admin allowlist 保护，不要只靠普通用户 session。

---

## 3. Stripe 订阅设计

Stripe 只负责 billing，不直接决定本地能运行什么。你的系统需要把 Stripe price 映射成 ATI plan。

```text
stripe_price_id -> plan_id -> entitlement
```

示例：

```json
{
  "stripe_price_id": "price_basic_monthly",
  "plan_id": "basic",
  "billing_interval": "month",
  "entitlement": {
    "max_environments": 1,
    "allowed_services": ["frontend", "base-*", "watchdog"],
    "max_service_instances": 8
  }
}
```

Stripe 官方建议订阅集成至少监听：

```text
checkout.session.completed
invoice.paid
invoice.payment_failed
```

并可通过 Customer Portal 让用户管理订阅和支付方式。([Stripe 文档][8])
订阅状态变化、付款失败、取消等应该通过 webhook 更新你自己的数据库；Stripe 文档也强调订阅应用需要正确处理 payment failure、status change、subscription deleted 等事件，并验证 webhook 来源。([Stripe 文档][9])
Customer Portal 是 Stripe 托管的订阅和账单管理页面，Portal session 是短期有效的，应在用户需要管理订阅时即时创建。([Stripe 文档][10])

---

## 4. 云端核心数据模型

### 4.1 users

```sql
CREATE TABLE users (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  name TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  stripe_customer_id TEXT UNIQUE,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_login_at TEXT
);
```

### 4.2 plans

```sql
CREATE TABLE plans (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  status TEXT NOT NULL,
  description TEXT,
  max_environments INTEGER NOT NULL DEFAULT 1,
  max_service_instances INTEGER NOT NULL,
  allowed_services_json TEXT NOT NULL,
  features_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

### 4.3 stripe_prices

```sql
CREATE TABLE stripe_prices (
  id TEXT PRIMARY KEY,
  stripe_price_id TEXT NOT NULL UNIQUE,
  stripe_product_id TEXT NOT NULL,
  plan_id TEXT NOT NULL,
  billing_interval TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

### 4.4 subscriptions

```sql
CREATE TABLE subscriptions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  plan_id TEXT NOT NULL,
  stripe_subscription_id TEXT UNIQUE,
  stripe_customer_id TEXT NOT NULL,
  status TEXT NOT NULL,
  current_period_start TEXT,
  current_period_end TEXT,
  cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

### 4.5 environments

```sql
CREATE TABLE environments (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  subscription_id TEXT,
  name TEXT,
  machine_fingerprint_hash TEXT NOT NULL,
  device_public_key TEXT NOT NULL,
  platform TEXT,
  hostname_hash TEXT,
  status TEXT NOT NULL,
  token_version INTEGER NOT NULL DEFAULT 1,
  first_activated_at TEXT NOT NULL,
  last_seen_at TEXT,
  revoked_at TEXT,
  revoke_reason TEXT
);
```

约束：

```sql
CREATE UNIQUE INDEX idx_one_active_env_per_user
ON environments(user_id)
WHERE status = 'active';
```

如果 D1 的部分 SQLite 特性在 Worker 环境下存在兼容差异，可以改为应用层 + Durable Object 强一致控制。D1 支持 SQL 数据模型，但“一个账号只能绑定一个环境”这类强并发写入建议交给 Durable Object 串行处理。Cloudflare 文档明确推荐 Durable Objects 用于 per-user/per-customer SQL state 和需要全局有序请求/存储操作的分布式协调场景。([Cloudflare Docs][11])

### 4.6 license_tokens

```sql
CREATE TABLE license_tokens (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  environment_id TEXT NOT NULL,
  jti TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  issued_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  ip_hash TEXT,
  user_agent_hash TEXT
);
```

### 4.7 waitlist

```sql
CREATE TABLE waitlist (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  name TEXT,
  use_case TEXT,
  platform TEXT,
  ibkr_account_type TEXT,
  expected_plan TEXT,
  source TEXT,
  ip_hash TEXT,
  user_agent_hash TEXT,
  created_at TEXT NOT NULL
);
```

### 4.8 audit_logs

```sql
CREATE TABLE audit_logs (
  id TEXT PRIMARY KEY,
  actor_type TEXT NOT NULL,
  actor_id TEXT,
  event_type TEXT NOT NULL,
  target_type TEXT,
  target_id TEXT,
  metadata_json TEXT,
  ip_hash TEXT,
  user_agent_hash TEXT,
  created_at TEXT NOT NULL
);
```

### 4.9 stripe_events

```sql
CREATE TABLE stripe_events (
  id TEXT PRIMARY KEY,
  stripe_event_id TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL,
  processed INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  processed_at TEXT
);
```

这个表非常重要，用于 webhook 幂等处理，避免 Stripe 重试导致重复开通或重复降级。

---

## 5. 云端 API 设计

### 5.1 Public API

```http
GET  /
GET  /pricing
GET  /tutorials
POST /api/waitlist
```

### 5.2 Auth API

```http
POST /api/auth/start
POST /api/auth/verify
POST /api/auth/logout
GET  /api/me
```

MVP 可以使用 magic link：

```text
用户输入 email
云端发送一次性登录链接
用户点击后建立 session
```

如果想减少邮件服务依赖，也可以先支持：

```text
email + password + Turnstile
```

### 5.3 Stripe API

```http
POST /api/billing/checkout
POST /api/billing/portal
POST /api/stripe/webhook
GET  /api/billing/subscription
```

`/api/billing/checkout`：

```json
{
  "price_id": "price_basic_monthly"
}
```

返回：

```json
{
  "checkout_url": "https://checkout.stripe.com/..."
}
```

`/api/billing/portal` 返回 Stripe Customer Portal URL。

### 5.4 License API

```http
POST /api/license/activation/start
POST /api/license/activation/confirm
POST /api/license/token/renew
POST /api/license/heartbeat
POST /api/license/unbind
GET  /api/license/status
```

本地 license-agent 调用：

```http
POST /api/license/token/renew
```

请求：

```json
{
  "environment_id": "env_xxx",
  "machine_fingerprint_hash": "sha256:xxx",
  "device_signature": "base64...",
  "nonce": "xxx",
  "timestamp": "2026-05-07T12:00:00Z"
}
```

云端检查：

```text
1. environment 是否 active
2. machine_fingerprint_hash 是否匹配
3. device_signature 是否由已绑定 device_public_key 签名
4. subscription 是否 active / trialing
5. plan entitlement 是否有效
6. token_version 是否一致
```

返回：

```json
{
  "license_token": "eyJ...",
  "expires_at": "2026-05-08T12:00:00Z",
  "entitlements": {
    "allowed_services": [],
    "max_service_instances": 12
  }
}
```

### 5.5 Admin API

```http
GET  /api/admin/users
GET  /api/admin/subscriptions
GET  /api/admin/environments
GET  /api/admin/waitlist
GET  /api/admin/audit-logs
POST /api/admin/environments/:id/revoke
POST /api/admin/users/:id/freeze
POST /api/admin/waitlist/export
```

---

## 6. Durable Object 设计

建议按用户账号创建 Durable Object：

```text
EntitlementObject:user_id
```

它负责串行化这些操作：

```text
1. 激活机器
2. 解绑机器
3. 续发 token
4. 处理订阅 plan 变化
5. 防止并发绑定两台机器
```

为什么不用普通 D1 直接做？

因为用户可能出现这种并发场景：

```text
机器 A 请求绑定
机器 B 同时请求绑定
Stripe webhook 正在更新订阅
用户后台正在解绑旧机器
```

这类状态更新要保证同一个用户维度串行处理。Durable Objects 的全局唯一实例和强一致存储适合这种 per-customer 授权状态机。([Cloudflare Docs][5])

状态机：

```text
NO_SUBSCRIPTION
SUBSCRIBED_NO_MACHINE
ACTIVE_MACHINE_BOUND
TOKEN_ISSUED
PAST_DUE_GRACE
REVOKED
FROZEN
```

---

# 四、完整授权流程

## 1. 新用户加入 waiting list

```text
1. 用户访问 /
2. 点击 Join Waiting List
3. 提交 email + use case
4. Turnstile 校验
5. 写入 D1 waitlist
6. 管理员后台可查看
```

---

## 2. 用户购买订阅

```text
1. 用户登录云端
2. 选择 Basic / Pro / Advanced
3. 点击 Subscribe
4. Worker 创建 Stripe Checkout Session
5. 用户在 Stripe Checkout 支付
6. Stripe webhook 回调 checkout.session.completed
7. Worker 写入 subscriptions
8. invoice.paid 后确认 active
9. 用户 Dashboard 显示可授权
```

---

## 3. 用户本地首次授权

```text
1. 本地 license-agent 生成 machine_fingerprint + device key pair
2. 用户打开本地 frontend
3. 点击“云端授权”
4. 浏览器跳转云端 authorize 页面
5. 用户登录云端
6. 云端 Durable Object 检查当前账号是否已有 active environment
7. 没有则绑定
8. 签发 license token
9. 本地 license-agent 保存 token
10. 本地服务按 entitlement 启动
```

---

## 4. 日常续约

```text
1. license-agent 每 4-6 小时自动请求续约
2. 请求使用 device private key 签名
3. 云端确认 subscription active
4. 云端签发新的 24h token
5. 本地替换旧 token
```

用户不需要每天手动登录。

---

## 5. 订阅降级

例如用户从 Advanced 降到 Basic：

```text
1. Stripe webhook 收到 subscription.updated
2. 云端更新 plan_id
3. token_version + 1
4. 新 token 只包含 Basic allowed_services
5. 本地 license-agent 下次续约后发现高级服务不再允许
6. watchdog 停止高级服务
7. frontend 显示“当前订阅不包含该服务”
```

---

## 6. 订阅失败 / 取消

```text
invoice.payment_failed:
  进入 past_due
  保留 grace period
  Dashboard 提示更新支付方式

customer.subscription.deleted:
  标记 canceled
  token_version + 1
  不再签发新 token

本地：
  当前 token 有效期内继续运行
  到期后进入 restricted mode
```

restricted mode 建议：

```text
允许：
- frontend
- license-agent
- watchdog
- 安全退出/导出配置

禁止：
- strategy-studio
- live trading
- advanced services
- 新增部署
```

---

# 五、安全设计重点

## 1. 云端私钥不可下发

云端签发 license token 的私钥必须只存在：

```text
Cloudflare Worker secrets
```

本地只内置：

```text
public key / JWKS
```

并支持 `kid` 轮换。

---

## 2. 不把 Stripe 权限暴露给本地

本地 ATI 永远不直接访问 Stripe。

本地只知道：

```text
我有没有有效 license token
我允许运行哪些服务
```

Stripe customer、subscription、invoice 等信息只存在云端。

---

## 3. 不把 admin/product token 放进客户端

Keygen 的授权文档也明确指出，不应把 admin、environment、product token 嵌入客户端软件。([Keygen][1])

因此 ATI 本地软件只持有：

```text
device private key
短期 license token
云端 public key
```

---

## 4. 请求签名与防重放

本地续约请求必须包含：

```json
{
  "nonce": "random",
  "timestamp": "...",
  "environment_id": "...",
  "signature": "..."
}
```

云端检查：

```text
timestamp 是否在 5 分钟窗口内
nonce 是否已使用
signature 是否匹配 device_public_key
environment 是否 active
```

---

## 5. Stripe webhook 必须幂等

Stripe webhook 可能重试，因此必须：

```text
1. 先检查 stripe_event_id 是否处理过
2. 未处理才执行业务更新
3. 处理成功后标记 processed
```

并且必须验证 webhook 事件确实来自 Stripe。Stripe 文档明确要求 webhook 集成验证事件来源。([Stripe 文档][9])

---

## 6. 管理员后台保护

管理员后台建议：

```text
1. Cloudflare Access 保护 /admin
2. admin_users 表二次校验
3. 所有 admin 操作写 audit_logs
4. 危险操作需要二次确认
5. 导出文件写入 R2，短期签名下载
```

---

# 六、推荐开发顺序

## Phase 1：云端基础平台

目标：先能展示产品、收集用户、登录、支付。

```text
1. Landing page
2. Waiting list
3. 用户登录
4. Pricing 页面
5. Stripe Checkout
6. Stripe webhook
7. 用户 Dashboard
8. 管理员查看 users / waitlist / subscriptions
```

此阶段不碰本地容器授权。

---

## Phase 2：机器绑定与 license token

目标：打通云端授权闭环。

```text
1. D1 表结构
2. Durable Object entitlement state
3. activation/start
4. activation/confirm
5. token/renew
6. license/status
7. unbind
8. token 签名和本地验签 demo
```

---

## Phase 3：本地 license-agent / watchdog

目标：本地能拿 token、缓存 token、展示状态。

```text
1. license-agent 容器
2. machine_fingerprint 生成
3. device key pair 生成
4. 打开云端授权 URL
5. 保存 token
6. 自动续约
7. 本地 /license/status API
```

---

## Phase 4：服务级授权接入

目标：真正控制服务运行。

```text
1. 每个后端服务启动时调用 license-agent
2. frontend 根据 license status 显示功能入口
3. docker compose profiles 根据 entitlement 生成
4. watchdog 检查运行中服务
5. unauthorized service 自动停止或 degraded
```

---

## Phase 5：安全加固与商业化

```text
1. token key rotation
2. machine rebind 限流
3. 异常账号风控
4. 镜像签名 / digest 校验
5. 管理员审计
6. R2 导出
7. Stripe Customer Portal
8. 年付/月付升级降级处理
```

---

# 七、最终推荐架构图

```text
                    ┌──────────────────────────────┐
                    │        Cloudflare Worker       │
                    │  API / Auth / License / Admin │
                    └───────────────┬──────────────┘
                                    │
        ┌───────────────────────────┼───────────────────────────┐
        │                           │                           │
┌───────▼────────┐        ┌─────────▼─────────┐        ┌────────▼────────┐
│ Cloudflare D1  │        │ Durable Objects   │        │ Cloudflare R2   │
│ users/subs/etc │        │ per-user locking  │        │ exports/logs    │
└────────────────┘        └───────────────────┘        └─────────────────┘
        │
        │ Stripe Webhook
        ▼
┌────────────────┐
│     Stripe     │
│ Checkout/Portal│
└────────────────┘


用户本地机器：

┌──────────────────────────────────────────────────────┐
│                    ATI Local Runtime                  │
│                                                      │
│  ┌──────────────┐     ┌───────────────────────────┐  │
│  │   frontend   │────▶│ license-agent / watchdog  │  │
│  └──────────────┘     │ - token cache             │  │
│                       │ - service authorization   │  │
│  ┌──────────────┐     │ - renew                   │  │
│  │ base service │────▶│ - local status API        │  │
│  └──────────────┘     └───────────────┬───────────┘  │
│                                       │              │
│  ┌──────────────┐                     │              │
│  │ adv service  │─────────────────────┘              │
│  └──────────────┘                                    │
└──────────────────────────────────────────────────────┘
```

---

# 八、最关键的设计取舍

我建议你不要把授权设计成“用户拿一个永久授权码输入本地”。那种方式简单，但不适合订阅制，也很难处理降级、取消、换机器、越权运行。

更适合 ATI 的方案是：

```text
首次人工授权
之后自动续约
短 token 本地运行
云端订阅控制 entitlement
本地 license-agent 控制服务启动
Durable Object 保证一个账号只绑定一个环境
Stripe 只负责 billing，不直接参与本地运行
```

这样既保留了 ATI 的 **local-first** 特性，也能让云端稳定控制商业授权。

[1]: https://keygen.sh/docs/activating-machines/ "Activating Machines - Documentation - Keygen"
[2]: https://developers.cloudflare.com/workers/runtime-apis/web-crypto/ "Web Crypto · Cloudflare Workers docs"
[3]: https://developers.cloudflare.com/workers/static-assets/ "Static Assets · Cloudflare Workers docs"
[4]: https://developers.cloudflare.com/d1/?utm_source=chatgpt.com "Overview · Cloudflare D1 docs"
[5]: https://developers.cloudflare.com/durable-objects/ "Overview · Cloudflare Durable Objects docs"
[6]: https://developers.cloudflare.com/r2/ "Overview · Cloudflare R2 docs"
[7]: https://developers.cloudflare.com/turnstile/tutorials/login-pages/ "Protect your forms · Cloudflare Turnstile docs"
[8]: https://docs.stripe.com/payments/checkout/build-subscriptions "Checkout"
[9]: https://docs.stripe.com/billing/subscriptions/webhooks "docs.stripe.com"
[10]: https://docs.stripe.com/api/customer_portal/sessions?api-version=2026-04-22.preview "docs.stripe.com"
[11]: https://developers.cloudflare.com/workers/platform/storage-options/ "Choosing a data or storage product. · Cloudflare Workers docs"
下面是一套适合 **ATI / Algo Trader for IB 本地部署 + 云端订阅授权** 的完整方案。核心原则是：**云端只负责账号、订阅、机器绑定、授权额度；本地系统只负责运行与本地业务登录，两者彻底解耦。**

---

# 一、总体设计结论

推荐采用：

> **Cloudflare 授权平台 + Stripe 订阅 + 本地 License Agent / Watchdog 授权门禁 + 短期签名运行凭证**

不要把云端账号密码直接写进本地系统，也不要让每个业务容器直接调用 Stripe。正确边界应是：

```text
云端账号 / Stripe 订阅
        ↓
云端 Entitlement 授权额度
        ↓
机器绑定 / 环境绑定
        ↓
签发 24h 左右的本地运行 Token
        ↓
本地 License Agent 校验并控制容器/服务启动
        ↓
ATI 本地服务运行
```

参考类似产品的做法，Keygen 这类软件授权平台通常使用 **license + machine activation + fingerprint + heartbeat / checkout** 的模式：激活机器至少需要 license 和设备 fingerprint，fingerprint 可以是机器 GUID 的 SHA-256/HMAC 摘要，而不是直接上传硬件原始信息；同时它也明确提醒不要把高权限 token 嵌入客户端软件中。([Keygen][1])

这正好适合 ATI：用户本地部署的是容器系统，但真正需要控制的是 **账号订阅是否有效、绑定了几台运行环境、允许启动哪些服务、允许多少服务实例/容器实例**。

---

# 二、本地系统授权与验证方案

## 1. 本地组件设计

建议在 ATI 本地部署中增加一个明确的授权边界：

```text
ati-license-agent / watchdog
```

可以有两种实现：

| 方案                           | 说明                           | 推荐程度        |
| ---------------------------- | ---------------------------- | ----------- |
| A. 独立 `ati-license-agent` 容器 | 专门负责授权、token 缓存、服务白名单、容器数量检查 | 最推荐         |
| B. 合并进现有 watchdog 容器         | 复用现有看门狗，增加 license 模块        | 可行，MVP 可用   |
| C. 每个服务独立连云端校验               | 每个容器都调用云端授权                  | 不推荐，复杂且故障面大 |

**建议：MVP 阶段把 license 模块合入 watchdog；正式版拆成 `ati-license-agent`。**

本地容器结构可以变成：

```text
frontend
base-service-1
base-service-2
base-service-3
base-service-4
base-service-5
base-service-6
advanced-service-1
advanced-service-2
advanced-service-3
advanced-service-4
watchdog / license-agent
```

其中：

```text
license-agent 是本地唯一授权裁判
业务服务启动时必须向 license-agent 请求运行许可
frontend 只显示授权状态，不直接做授权判断
watchdog 负责发现异常容器、过期 token、服务越权运行
```

---

## 2. 机器唯一 ID 与授权码设计

用户要求“根据机器环境生成唯一 ID 和授权码”。这里要避免一个常见错误：**不要直接把 CPU 序列号、MAC、磁盘号等原始硬件信息上传到云端。**

推荐生成三层 ID：

```text
1. machine_fingerprint
2. environment_id
3. activation_code / authorization_code
```

### 2.1 machine_fingerprint

本地 license-agent 第一次启动时收集以下信息：

```json
{
  "os": "linux|macos|windows|wsl",
  "machine_guid": "...",
  "docker_host_id": "...",
  "disk_serial_hash": "...",
  "mac_hashes": ["..."],
  "cpu_arch": "x86_64|arm64",
  "hostname_hash": "...",
  "install_secret_id": "..."
}
```

然后本地生成：

```text
machine_fingerprint = HMAC-SHA256(local_install_secret, normalized_machine_profile)
```

注意：

```text
上传云端的永远是 machine_fingerprint_hash
不上传原始硬件信息
```

类似 Keygen 的建议是可以用机器 GUID 的 SHA-256 作为 fingerprint，HMAC 会更适合隐私保护；同时虚拟化/云环境需要考虑 fingerprint 容错。([Keygen][1])

### 2.2 environment_id

`environment_id` 由云端签发，不由本地生成。

示例：

```text
env_01HX_ATI_7F3K9Q2M
```

它代表：

```text
某个云端账号绑定的一套 ATI 本地运行环境
```

不是本地用户，也不是本地登录账号。

### 2.3 activation_code

第一次授权时，本地生成一次性授权码：

```text
ATI-ACT-7K4D-M9Q2-P6RW
```

它由以下内容生成：

```text
activation_code = Base32(HMAC-SHA256(device_private_key, machine_fingerprint + nonce + timestamp))
```

用途：

```text
1. 展示给用户
2. 嵌入打开的云端授权 URL
3. 让云端知道这次授权请求来自某台具体机器
4. 防止复制旧授权链接重复激活
```

---

## 3. 首次授权流程

首次部署本地 ATI 后，用户访问本地前端时，如果未授权，显示：

```text
当前 ATI 环境尚未授权
[前往云端授权]
```

流程如下：

```text
1. 用户本地运行 docker compose up
2. license-agent 启动，生成 machine_fingerprint 和 device key pair
3. 本地 frontend 调用 license-agent，发现无有效 token
4. frontend 显示“授权此机器”
5. 点击后打开云端 URL：

   https://ati.example.com/authorize?
     activation_code=ATI-ACT-xxxx
     machine_challenge=...
     device_pubkey=...
     return_url=http://localhost:xxxx/license/callback

6. 用户在云端登录账号
7. 云端检查：
   - 账号是否存在
   - Stripe 订阅是否 active / trialing
   - 当前 plan 允许几个 environment
   - 是否已有绑定机器
   - 是否超过服务/容器额度

8. 如果允许，云端展示：

   是否授权这台机器运行你的 ATI 订阅？
   机器名：MacBook-Pro.local
   系统：macOS arm64
   首次请求时间：xxxx
   当前订阅：Pro Monthly
   可运行服务：base + strategy-studio + simulation 等

9. 用户点击确认
10. 云端绑定 environment
11. 云端签发短期 license token
12. 本地 license-agent 保存 token
13. 本地 ATI 服务进入可运行状态
```

这里的云端用户登录和本地 ATI 登录完全无关。本地 ATI 可以有自己的用户名/密码，也可以关闭本地登录；这不会影响云端授权。

---

## 4. 本地运行 Token 设计

不要使用永久 license key。推荐使用：

```text
短期签名 entitlement token
```

格式可以是 JWT/JWS，也可以是自定义 signed JSON。推荐 JWS / JWT，云端用私钥签名，本地用公钥验证。

Token TTL：

```text
默认 24 小时
本地每 4-6 小时自动续约
网络异常允许 48-72 小时 grace window
```

这样比“每天手动授权一次”更可靠，尤其 ATI 涉及交易系统，不能因为短时网络问题导致本地服务突然停掉。

示例 payload：

```json
{
  "iss": "ati-cloud",
  "aud": "ati-local-runtime",
  "schema_version": "1.0",
  "account_id": "acct_xxx",
  "subscription_id": "sub_xxx",
  "environment_id": "env_xxx",
  "machine_fingerprint_hash": "sha256:xxx",
  "plan_id": "pro_monthly",
  "billing_status": "active",
  "entitlements": {
    "max_environments": 1,
    "max_service_instances": 12,
    "allowed_services": [
      "frontend",
      "market-data-service",
      "strategy-service",
      "orders-service",
      "risk-service",
      "audit-service",
      "strategy-studio",
      "watchdog"
    ],
    "advanced_services": [
      "strategy-studio",
      "simulation"
    ],
    "features": [
      "paper-trading",
      "backtest",
      "workflow-preset-import"
    ]
  },
  "iat": 1778140800,
  "exp": 1778227200,
  "jti": "tok_xxx",
  "kid": "ati-signing-key-2026-05"
}
```

云端 Worker 可以使用 Web Crypto 做签名/验签相关工作；Cloudflare Workers runtime 支持 Web Crypto API，并通过 `crypto.subtle` 提供常见加密能力。([Cloudflare Docs][2])

---

## 5. 本地如何控制容器和服务

这里要区分两个概念：

```text
容器数量控制 ≠ 真正的授权安全
服务授权控制才是核心
```

因为用户拥有本地机器 root 权限，单纯数 Docker 容器很容易被绕过。更可靠的做法是：

```text
1. 用订阅等级控制 allowed_services
2. 用 license-agent 控制服务启动
3. 用 watchdog 检查实际运行容器是否越权
4. 用每个服务内部 license SDK 做二次校验
```

### 5.1 启动前校验

推荐提供统一启动命令：

```bash
ati up
ati down
ati license status
ati license activate
ati license unbind
```

`ati up` 做以下事情：

```text
1. 检查本地 token 是否有效
2. 如果无效，调用云端续约
3. 读取 allowed_services
4. 生成 docker compose profiles
5. 只启动当前订阅允许的服务
```

示例：

```bash
ati up --profile base
ati up --profile pro
ati up --service strategy-studio
```

但用户也可能绕过 CLI，直接 `docker compose up`。所以还需要服务内部校验。

### 5.2 服务启动时校验

每个后端服务启动时调用：

```http
POST http://license-agent:8170/v1/local/authorize-service
```

请求：

```json
{
  "service_name": "strategy-studio",
  "service_version": "2.1.0",
  "image_digest": "sha256:xxx",
  "container_id": "xxx",
  "project_id": "ati-default"
}
```

返回：

```json
{
  "allowed": true,
  "reason": "licensed",
  "environment_id": "env_xxx",
  "expires_at": "2026-05-08T12:00:00Z"
}
```

如果不允许：

```json
{
  "allowed": false,
  "reason": "service_not_in_plan",
  "required_plan": "pro"
}
```

服务必须拒绝启动或进入 degraded mode。

### 5.3 Watchdog 运行中检查

watchdog / license-agent 周期性检查：

```text
1. 当前 token 是否过期
2. 当前运行服务是否超过 allowed_services
3. 当前容器实例数量是否超过 max_service_instances
4. 是否存在未登记的 ATI 容器
5. 是否存在同一个 environment_id 被复制到另一台机器
```

如果发现越权：

```text
轻度：前端提示 + audit log
中度：停止未授权高级服务
重度：本地进入 license_error 状态
```

注意：要避免因网络短暂故障直接杀掉交易服务。建议策略是：

```text
token 未过期：继续运行
token 过期但仍在 grace window：禁止新部署，允许已有核心服务继续运行
grace window 结束：高级服务停止，基础只保留 license 页面和安全退出能力
```

---

## 6. 订阅等级与授权额度模型

不要直接把“月付/年付”写死进本地逻辑。月付/年付只是 billing interval，真正控制本地的是 plan entitlement。

示例：

| Plan            | 月付/年付 | 绑定环境数 | 允许服务                                 | 授权容器/服务实例数 |
| --------------- | ----: | ----: | ------------------------------------ | ---------: |
| Basic           |    支持 |     1 | frontend + 6 基础后端 + watchdog         |          8 |
| Pro             |    支持 |     1 | Basic + strategy-studio + audit/高级分析 |         10 |
| Advanced        |    支持 |     1 | Pro + 4 高级服务                         |         12 |
| Developer / Lab |    支持 |     2 | 全部服务                                 |         24 |

你现在的需求里强调：

```text
云平台就一个账号订阅不同等级产品
不要组织
不要多用户
默认一个账号只能绑定一个运行环境
```

所以 MVP 可以先实现：

```json
{
  "max_environments": 1,
  "allowed_services": [],
  "max_service_instances": 12
}
```

后续如果确实要卖多环境版本，只需要把 plan 里的 `max_environments` 从 1 改成 2 或更多，不需要引入组织、多用户、团队席位。

---

## 7. 解绑与换机器机制

云端账号默认只能绑定一个环境。

用户要换机器时：

```text
1. 登录云端 Dashboard
2. 进入 License / Environment
3. 点击 Unbind current machine
4. 云端将旧 environment 标记为 revoked
5. token_version + 1
6. 旧机器本地 token 最迟 24h 后失效
7. 新机器重新授权
```

为了防止账号共享，建议增加：

```text
1. 每 24 小时最多解绑 1 次
2. 每 30 天最多解绑 3 次
3. 管理员可手动重置
4. 异常频繁解绑进入 review 状态
```

不建议让用户无限自助解绑，否则订阅账号很容易被多人轮流使用。

---

## 8. 本地安全边界与现实限制

必须明确一点：

> 只要软件完整运行在用户本地，并且用户拥有机器管理员权限，就无法做到绝对防破解。

所以本方案的目标不是“数学上不可破解”，而是：

```text
1. 正常用户体验顺滑
2. 付费订阅与服务权限强绑定
3. 复制部署、共享账号、越权运行成本显著提高
4. 云端可撤销、可审计、可限额
5. 本地短期离线仍可运行，避免影响交易稳定性
```

高价值服务可以进一步加固：

```text
1. 高级服务镜像私有化，需登录 GHCR 或你的 registry 拉取
2. 高级策略 SPEC / Preset 从云端签名下载
3. 高级服务启动时必须验证云端签名 token
4. 镜像加入 image digest 白名单
5. 发布包使用签名 manifest
6. 本地服务间通信要求 license-agent 下发短期 service session
```

---

# 三、云端平台前后端设计方案

## 1. 云端技术选型

基于你的约束，推荐：

```text
Cloudflare Workers：API + SSR/路由
Workers Static Assets 或 Pages：Landing / Dashboard 前端
Cloudflare D1：关系型数据
Durable Objects：机器绑定与授权并发控制
KV：低频配置缓存
R2：导出文件、日志归档、视频缩略图/资源
Stripe：订阅、支付、Customer Portal
Turnstile：登录、waiting list、防刷
```

Cloudflare Workers 现在可以把静态资源和 Worker 逻辑作为一个整体部署，适合同时承载 landing page、SPA dashboard 和 API。([Cloudflare Docs][3])
D1 是 Cloudflare 的托管 serverless SQL 数据库，支持 SQLite 语义、灾难恢复、Worker/HTTP API 访问，适合存储用户、订阅、机器绑定、waiting list、audit log 等关系数据。([Cloudflare Docs][4])
Durable Objects 适合处理“一个账号只能绑定一个机器环境”这种需要强一致串行化的状态，因为每个 Durable Object 有全局唯一名称和强一致存储。([Cloudflare Docs][5])
R2 适合存储导出文件、日志归档、产品资源等对象数据。([Cloudflare Docs][6])
Turnstile 可用于保护 login、signup、waiting list 等表单，并在服务端验证 token。([Cloudflare Docs][7])

---

## 2. 云端页面结构

建议云端站点分为四块：

```text
/
  Landing page

/waitlist
  发布前 waiting list

/app
  用户 Dashboard

/admin
  管理员后台
```

### 2.1 Landing Page

首页内容：

```text
1. 产品定位
   - Algo Trader for IB
   - Local-first trading system
   - Cloud-authorized subscription

2. 核心卖点
   - 本地运行，数据和交易环境在用户机器
   - 云端只做订阅和授权
   - 支持 IBKR
   - 支持 Strategy Studio / SPEC / Preset
   - 支持不同订阅等级解锁不同服务

3. 安装教程
   - Docker 安装
   - IB Gateway 配置
   - ATI 启动
   - 云端授权
   - YouTube 视频教程

4. Pricing
   - Basic / Pro / Advanced
   - Monthly / Yearly

5. CTA
   - Join Waiting List
   - Subscribe
   - Login
```

YouTube 视频只需要保存：

```json
{
  "title": "Install ATI on Mac",
  "youtube_id": "xxxx",
  "sort_order": 1,
  "status": "published"
}
```

不需要自己托管视频。

---

### 2.2 Waiting List 页面

发布前主 CTA 应该是 waiting list，而不是直接购买。

字段：

```json
{
  "email": "user@example.com",
  "name": "optional",
  "use_case": "futures|stocks|options|research|other",
  "platform": "mac|windows|linux|vps",
  "ibkr_account_type": "paper|live|none",
  "expected_plan": "basic|pro|advanced|unknown",
  "source": "youtube|x|medium|direct|other"
}
```

安全措施：

```text
1. Turnstile
2. IP hash
3. User-Agent hash
4. email lowercase + unique index
5. 每 IP 每小时限制提交次数
```

---

### 2.3 用户 Dashboard

用户登录后看到：

```text
Account
Subscription
Environment
License Status
Billing Portal
Downloads / Installation
Tutorials
```

核心页面：

```text
/app/subscription
/app/license
/app/downloads
/app/tutorials
/app/billing
```

`/app/license` 显示：

```text
当前订阅：Pro Monthly
状态：active
当前绑定环境：MacBook-Pro.local
environment_id：env_xxx
最后心跳：2026-05-07 19:30
Token 到期：2026-05-08 19:30
允许服务：xxx
允许环境数：1
解绑按钮
```

---

### 2.4 管理员后台

管理员页面：

```text
/admin/users
/admin/subscriptions
/admin/environments
/admin/machines
/admin/payments
/admin/waitlist
/admin/audit-logs
/admin/settings
```

管理员能力：

```text
1. 查看用户
2. 查看订阅状态
3. 查看 Stripe customer/subscription id
4. 查看机器绑定
5. 手动解绑机器
6. 手动冻结账号
7. 查看 waiting list
8. 导出 CSV
9. 查看授权失败日志
10. 查看异常频繁换机账号
```

管理员页面建议用 Cloudflare Access 或独立 admin allowlist 保护，不要只靠普通用户 session。

---

## 3. Stripe 订阅设计

Stripe 只负责 billing，不直接决定本地能运行什么。你的系统需要把 Stripe price 映射成 ATI plan。

```text
stripe_price_id -> plan_id -> entitlement
```

示例：

```json
{
  "stripe_price_id": "price_basic_monthly",
  "plan_id": "basic",
  "billing_interval": "month",
  "entitlement": {
    "max_environments": 1,
    "allowed_services": ["frontend", "base-*", "watchdog"],
    "max_service_instances": 8
  }
}
```

Stripe 官方建议订阅集成至少监听：

```text
checkout.session.completed
invoice.paid
invoice.payment_failed
```

并可通过 Customer Portal 让用户管理订阅和支付方式。([Stripe 文档][8])
订阅状态变化、付款失败、取消等应该通过 webhook 更新你自己的数据库；Stripe 文档也强调订阅应用需要正确处理 payment failure、status change、subscription deleted 等事件，并验证 webhook 来源。([Stripe 文档][9])
Customer Portal 是 Stripe 托管的订阅和账单管理页面，Portal session 是短期有效的，应在用户需要管理订阅时即时创建。([Stripe 文档][10])

---

## 4. 云端核心数据模型

### 4.1 users

```sql
CREATE TABLE users (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  name TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  stripe_customer_id TEXT UNIQUE,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_login_at TEXT
);
```

### 4.2 plans

```sql
CREATE TABLE plans (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  status TEXT NOT NULL,
  description TEXT,
  max_environments INTEGER NOT NULL DEFAULT 1,
  max_service_instances INTEGER NOT NULL,
  allowed_services_json TEXT NOT NULL,
  features_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

### 4.3 stripe_prices

```sql
CREATE TABLE stripe_prices (
  id TEXT PRIMARY KEY,
  stripe_price_id TEXT NOT NULL UNIQUE,
  stripe_product_id TEXT NOT NULL,
  plan_id TEXT NOT NULL,
  billing_interval TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

### 4.4 subscriptions

```sql
CREATE TABLE subscriptions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  plan_id TEXT NOT NULL,
  stripe_subscription_id TEXT UNIQUE,
  stripe_customer_id TEXT NOT NULL,
  status TEXT NOT NULL,
  current_period_start TEXT,
  current_period_end TEXT,
  cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

### 4.5 environments

```sql
CREATE TABLE environments (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  subscription_id TEXT,
  name TEXT,
  machine_fingerprint_hash TEXT NOT NULL,
  device_public_key TEXT NOT NULL,
  platform TEXT,
  hostname_hash TEXT,
  status TEXT NOT NULL,
  token_version INTEGER NOT NULL DEFAULT 1,
  first_activated_at TEXT NOT NULL,
  last_seen_at TEXT,
  revoked_at TEXT,
  revoke_reason TEXT
);
```

约束：

```sql
CREATE UNIQUE INDEX idx_one_active_env_per_user
ON environments(user_id)
WHERE status = 'active';
```

如果 D1 的部分 SQLite 特性在 Worker 环境下存在兼容差异，可以改为应用层 + Durable Object 强一致控制。D1 支持 SQL 数据模型，但“一个账号只能绑定一个环境”这类强并发写入建议交给 Durable Object 串行处理。Cloudflare 文档明确推荐 Durable Objects 用于 per-user/per-customer SQL state 和需要全局有序请求/存储操作的分布式协调场景。([Cloudflare Docs][11])

### 4.6 license_tokens

```sql
CREATE TABLE license_tokens (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  environment_id TEXT NOT NULL,
  jti TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  issued_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  ip_hash TEXT,
  user_agent_hash TEXT
);
```

### 4.7 waitlist

```sql
CREATE TABLE waitlist (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  name TEXT,
  use_case TEXT,
  platform TEXT,
  ibkr_account_type TEXT,
  expected_plan TEXT,
  source TEXT,
  ip_hash TEXT,
  user_agent_hash TEXT,
  created_at TEXT NOT NULL
);
```

### 4.8 audit_logs

```sql
CREATE TABLE audit_logs (
  id TEXT PRIMARY KEY,
  actor_type TEXT NOT NULL,
  actor_id TEXT,
  event_type TEXT NOT NULL,
  target_type TEXT,
  target_id TEXT,
  metadata_json TEXT,
  ip_hash TEXT,
  user_agent_hash TEXT,
  created_at TEXT NOT NULL
);
```

### 4.9 stripe_events

```sql
CREATE TABLE stripe_events (
  id TEXT PRIMARY KEY,
  stripe_event_id TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL,
  processed INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  processed_at TEXT
);
```

这个表非常重要，用于 webhook 幂等处理，避免 Stripe 重试导致重复开通或重复降级。

---

## 5. 云端 API 设计

### 5.1 Public API

```http
GET  /
GET  /pricing
GET  /tutorials
POST /api/waitlist
```

### 5.2 Auth API

```http
POST /api/auth/start
POST /api/auth/verify
POST /api/auth/logout
GET  /api/me
```

MVP 可以使用 magic link：

```text
用户输入 email
云端发送一次性登录链接
用户点击后建立 session
```

如果想减少邮件服务依赖，也可以先支持：

```text
email + password + Turnstile
```

### 5.3 Stripe API

```http
POST /api/billing/checkout
POST /api/billing/portal
POST /api/stripe/webhook
GET  /api/billing/subscription
```

`/api/billing/checkout`：

```json
{
  "price_id": "price_basic_monthly"
}
```

返回：

```json
{
  "checkout_url": "https://checkout.stripe.com/..."
}
```

`/api/billing/portal` 返回 Stripe Customer Portal URL。

### 5.4 License API

```http
POST /api/license/activation/start
POST /api/license/activation/confirm
POST /api/license/token/renew
POST /api/license/heartbeat
POST /api/license/unbind
GET  /api/license/status
```

本地 license-agent 调用：

```http
POST /api/license/token/renew
```

请求：

```json
{
  "environment_id": "env_xxx",
  "machine_fingerprint_hash": "sha256:xxx",
  "device_signature": "base64...",
  "nonce": "xxx",
  "timestamp": "2026-05-07T12:00:00Z"
}
```

云端检查：

```text
1. environment 是否 active
2. machine_fingerprint_hash 是否匹配
3. device_signature 是否由已绑定 device_public_key 签名
4. subscription 是否 active / trialing
5. plan entitlement 是否有效
6. token_version 是否一致
```

返回：

```json
{
  "license_token": "eyJ...",
  "expires_at": "2026-05-08T12:00:00Z",
  "entitlements": {
    "allowed_services": [],
    "max_service_instances": 12
  }
}
```

### 5.5 Admin API

```http
GET  /api/admin/users
GET  /api/admin/subscriptions
GET  /api/admin/environments
GET  /api/admin/waitlist
GET  /api/admin/audit-logs
POST /api/admin/environments/:id/revoke
POST /api/admin/users/:id/freeze
POST /api/admin/waitlist/export
```

---

## 6. Durable Object 设计

建议按用户账号创建 Durable Object：

```text
EntitlementObject:user_id
```

它负责串行化这些操作：

```text
1. 激活机器
2. 解绑机器
3. 续发 token
4. 处理订阅 plan 变化
5. 防止并发绑定两台机器
```

为什么不用普通 D1 直接做？

因为用户可能出现这种并发场景：

```text
机器 A 请求绑定
机器 B 同时请求绑定
Stripe webhook 正在更新订阅
用户后台正在解绑旧机器
```

这类状态更新要保证同一个用户维度串行处理。Durable Objects 的全局唯一实例和强一致存储适合这种 per-customer 授权状态机。([Cloudflare Docs][5])

状态机：

```text
NO_SUBSCRIPTION
SUBSCRIBED_NO_MACHINE
ACTIVE_MACHINE_BOUND
TOKEN_ISSUED
PAST_DUE_GRACE
REVOKED
FROZEN
```

---

# 四、完整授权流程

## 1. 新用户加入 waiting list

```text
1. 用户访问 /
2. 点击 Join Waiting List
3. 提交 email + use case
4. Turnstile 校验
5. 写入 D1 waitlist
6. 管理员后台可查看
```

---

## 2. 用户购买订阅

```text
1. 用户登录云端
2. 选择 Basic / Pro / Advanced
3. 点击 Subscribe
4. Worker 创建 Stripe Checkout Session
5. 用户在 Stripe Checkout 支付
6. Stripe webhook 回调 checkout.session.completed
7. Worker 写入 subscriptions
8. invoice.paid 后确认 active
9. 用户 Dashboard 显示可授权
```

---

## 3. 用户本地首次授权

```text
1. 本地 license-agent 生成 machine_fingerprint + device key pair
2. 用户打开本地 frontend
3. 点击“云端授权”
4. 浏览器跳转云端 authorize 页面
5. 用户登录云端
6. 云端 Durable Object 检查当前账号是否已有 active environment
7. 没有则绑定
8. 签发 license token
9. 本地 license-agent 保存 token
10. 本地服务按 entitlement 启动
```

---

## 4. 日常续约

```text
1. license-agent 每 4-6 小时自动请求续约
2. 请求使用 device private key 签名
3. 云端确认 subscription active
4. 云端签发新的 24h token
5. 本地替换旧 token
```

用户不需要每天手动登录。

---

## 5. 订阅降级

例如用户从 Advanced 降到 Basic：

```text
1. Stripe webhook 收到 subscription.updated
2. 云端更新 plan_id
3. token_version + 1
4. 新 token 只包含 Basic allowed_services
5. 本地 license-agent 下次续约后发现高级服务不再允许
6. watchdog 停止高级服务
7. frontend 显示“当前订阅不包含该服务”
```

---

## 6. 订阅失败 / 取消

```text
invoice.payment_failed:
  进入 past_due
  保留 grace period
  Dashboard 提示更新支付方式

customer.subscription.deleted:
  标记 canceled
  token_version + 1
  不再签发新 token

本地：
  当前 token 有效期内继续运行
  到期后进入 restricted mode
```

restricted mode 建议：

```text
允许：
- frontend
- license-agent
- watchdog
- 安全退出/导出配置

禁止：
- strategy-studio
- live trading
- advanced services
- 新增部署
```

---

# 五、安全设计重点

## 1. 云端私钥不可下发

云端签发 license token 的私钥必须只存在：

```text
Cloudflare Worker secrets
```

本地只内置：

```text
public key / JWKS
```

并支持 `kid` 轮换。

---

## 2. 不把 Stripe 权限暴露给本地

本地 ATI 永远不直接访问 Stripe。

本地只知道：

```text
我有没有有效 license token
我允许运行哪些服务
```

Stripe customer、subscription、invoice 等信息只存在云端。

---

## 3. 不把 admin/product token 放进客户端

Keygen 的授权文档也明确指出，不应把 admin、environment、product token 嵌入客户端软件。([Keygen][1])

因此 ATI 本地软件只持有：

```text
device private key
短期 license token
云端 public key
```

---

## 4. 请求签名与防重放

本地续约请求必须包含：

```json
{
  "nonce": "random",
  "timestamp": "...",
  "environment_id": "...",
  "signature": "..."
}
```

云端检查：

```text
timestamp 是否在 5 分钟窗口内
nonce 是否已使用
signature 是否匹配 device_public_key
environment 是否 active
```

---

## 5. Stripe webhook 必须幂等

Stripe webhook 可能重试，因此必须：

```text
1. 先检查 stripe_event_id 是否处理过
2. 未处理才执行业务更新
3. 处理成功后标记 processed
```

并且必须验证 webhook 事件确实来自 Stripe。Stripe 文档明确要求 webhook 集成验证事件来源。([Stripe 文档][9])

---

## 6. 管理员后台保护

管理员后台建议：

```text
1. Cloudflare Access 保护 /admin
2. admin_users 表二次校验
3. 所有 admin 操作写 audit_logs
4. 危险操作需要二次确认
5. 导出文件写入 R2，短期签名下载
```

---

# 六、推荐开发顺序

## Phase 1：云端基础平台

目标：先能展示产品、收集用户、登录、支付。

```text
1. Landing page
2. Waiting list
3. 用户登录
4. Pricing 页面
5. Stripe Checkout
6. Stripe webhook
7. 用户 Dashboard
8. 管理员查看 users / waitlist / subscriptions
```

此阶段不碰本地容器授权。

---

## Phase 2：机器绑定与 license token

目标：打通云端授权闭环。

```text
1. D1 表结构
2. Durable Object entitlement state
3. activation/start
4. activation/confirm
5. token/renew
6. license/status
7. unbind
8. token 签名和本地验签 demo
```

---

## Phase 3：本地 license-agent / watchdog

目标：本地能拿 token、缓存 token、展示状态。

```text
1. license-agent 容器
2. machine_fingerprint 生成
3. device key pair 生成
4. 打开云端授权 URL
5. 保存 token
6. 自动续约
7. 本地 /license/status API
```

---

## Phase 4：服务级授权接入

目标：真正控制服务运行。

```text
1. 每个后端服务启动时调用 license-agent
2. frontend 根据 license status 显示功能入口
3. docker compose profiles 根据 entitlement 生成
4. watchdog 检查运行中服务
5. unauthorized service 自动停止或 degraded
```

---

## Phase 5：安全加固与商业化

```text
1. token key rotation
2. machine rebind 限流
3. 异常账号风控
4. 镜像签名 / digest 校验
5. 管理员审计
6. R2 导出
7. Stripe Customer Portal
8. 年付/月付升级降级处理
```

---

# 七、最终推荐架构图

```text
                    ┌──────────────────────────────┐
                    │        Cloudflare Worker       │
                    │  API / Auth / License / Admin │
                    └───────────────┬──────────────┘
                                    │
        ┌───────────────────────────┼───────────────────────────┐
        │                           │                           │
┌───────▼────────┐        ┌─────────▼─────────┐        ┌────────▼────────┐
│ Cloudflare D1  │        │ Durable Objects   │        │ Cloudflare R2   │
│ users/subs/etc │        │ per-user locking  │        │ exports/logs    │
└────────────────┘        └───────────────────┘        └─────────────────┘
        │
        │ Stripe Webhook
        ▼
┌────────────────┐
│     Stripe     │
│ Checkout/Portal│
└────────────────┘


用户本地机器：

┌──────────────────────────────────────────────────────┐
│                    ATI Local Runtime                  │
│                                                      │
│  ┌──────────────┐     ┌───────────────────────────┐  │
│  │   frontend   │────▶│ license-agent / watchdog  │  │
│  └──────────────┘     │ - token cache             │  │
│                       │ - service authorization   │  │
│  ┌──────────────┐     │ - renew                   │  │
│  │ base service │────▶│ - local status API        │  │
│  └──────────────┘     └───────────────┬───────────┘  │
│                                       │              │
│  ┌──────────────┐                     │              │
│  │ adv service  │─────────────────────┘              │
│  └──────────────┘                                    │
└──────────────────────────────────────────────────────┘
```

---

# 八、最关键的设计取舍

我建议你不要把授权设计成“用户拿一个永久授权码输入本地”。那种方式简单，但不适合订阅制，也很难处理降级、取消、换机器、越权运行。

更适合 ATI 的方案是：

```text
首次人工授权
之后自动续约
短 token 本地运行
云端订阅控制 entitlement
本地 license-agent 控制服务启动
Durable Object 保证一个账号只绑定一个环境
Stripe 只负责 billing，不直接参与本地运行
```

这样既保留了 ATI 的 **local-first** 特性，也能让云端稳定控制商业授权。
