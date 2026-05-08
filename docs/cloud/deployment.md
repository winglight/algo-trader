# ATI 云端平台部署与外部系统对接

本文档定义 ATI 独立云端平台的项目结构、部署步骤和外部系统对接方式。

云端项目代码位于：

- [cloud/backend](/Users/chenyu/work/opensource/algo-trader/cloud/backend)
- [cloud/frontend](/Users/chenyu/work/opensource/algo-trader/cloud/frontend)

## 1. 项目拆分

ATI 云端平台必须保持为独立前后端项目，不应继续挂在本地 ATI 主程序里。

推荐结构：

```text
cloud/
  backend/   -> Cloudflare Workers
  frontend/  -> Cloudflare Pages
```

职责边界：

- `cloud/backend`
  - 云端 API
  - Stripe Checkout / Portal / Webhook
  - 环境绑定、runtime lease、EULA、Waiting List
  - 管理员后台 API
  - Queue Consumer
- `cloud/frontend`
  - 注册 / 登录入口
  - EULA 页面
  - Waiting List
  - 订阅页
  - 支付回跳页
  - 管理员后台页面

## 2. Cloudflare 资源

至少创建以下资源：

1. Workers 服务：部署 `cloud/backend`
2. Pages 项目：部署 `cloud/frontend`
3. D1 数据库：`ati-cloud`
4. KV Namespace：配置、公钥、功能开关缓存
5. Queues：`ati-cloud-notifications`
6. Durable Objects：环境绑定串行化
7. Email Service / Email Workers：事务邮件发送

官方文档：

- [Workers](https://developers.cloudflare.com/workers/)
- [Pages](https://developers.cloudflare.com/pages/)
- [D1](https://developers.cloudflare.com/d1/get-started/)
- [Queues](https://developers.cloudflare.com/queues/get-started/)
- [Durable Objects](https://developers.cloudflare.com/durable-objects/)
- [Email Service](https://developers.cloudflare.com/email-service/)
- [Send emails from Workers](https://developers.cloudflare.com/email-routing/email-workers/send-email-workers/)

## 3. Stripe 资源

Stripe 必须按订阅模式配置，不要自己维护 PaymentIntent 续费循环。

必须创建：

1. Product: `ATI Starter`
2. Product: `ATI Pro`
3. Price: `starter_monthly`
4. Price: `starter_yearly`
5. Price: `pro_monthly`
6. Price: `pro_yearly`
7. Customer Portal
8. Webhook Endpoint

官方文档：

- [Design subscriptions integration](https://docs.stripe.com/billing/subscriptions/designing-integration)
- [Checkout for subscriptions](https://docs.stripe.com/payments/checkout/build-subscriptions)
- [Customer Portal](https://docs.stripe.com/customer-management/integrate-customer-portal)
- [Subscriptions webhooks](https://docs.stripe.com/billing/subscriptions/webhooks)
- [Go-live checklist](https://docs.stripe.com/get-started/checklist/go-live)

ATI 推荐：

- 前端支付入口统一使用 Stripe Checkout
- 订阅管理统一使用 Customer Portal
- 月付 / 年付都通过 Price 区分，不再使用旧 `plan` 对象
- 默认试用 7 天，试用结束自动转月付；管理员可在后台覆盖

## 4. Telegram 资源

离线提醒和到期提醒除邮件外，还可以走 Telegram。

建议：

1. 创建 Telegram Bot
2. 获取 `BOT_TOKEN`
3. 获取默认管理员或用户 `CHAT_ID`
4. 在 Cloudflare Worker Secret 中配置：
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`

## 5. Secrets 与环境变量

在 `cloud/backend` 中至少配置以下 Secret：

```bash
wrangler secret put STRIPE_SECRET_KEY
wrangler secret put STRIPE_WEBHOOK_SECRET
wrangler secret put TELEGRAM_BOT_TOKEN
wrangler secret put TELEGRAM_CHAT_ID
```

`wrangler.toml` 中保留非敏感变量，例如：

- `ATI_APP_URL`
- `ATI_LOCAL_BRIDGE_URL`
- `ATI_EULA_VERSION`
- `ATI_STRIPE_MODE`
- `ATI_WAITLIST_EMAIL_FROM`
- `ATI_OFFLINE_GRACE_HOURS`

## 6. 初始化数据库

首次上线：

```bash
cd cloud/backend
npm install
npx wrangler d1 migrations apply ati-cloud --remote
```

当前初始迁移文件：

- [cloud/backend/migrations/0001_initial.sql](/Users/chenyu/work/opensource/algo-trader/cloud/backend/migrations/0001_initial.sql)

## 7. 部署后端

```bash
cd cloud/backend
npm install
npm run deploy
```

部署前检查：

```bash
npx wrangler whoami
```

部署后必须验证：

1. `GET /healthz`
2. `GET /api/public/plans`
3. `GET /api/license/eula/current`
4. `GET /api/admin/stripe/settings`

## 8. 部署前端

```bash
cd cloud/frontend
npm install
npm run build
npm run deploy
```

Pages 项目需要把 API 域名暴露给前端，例如：

- `VITE_CLOUD_API_BASE_URL=https://ati-cloud-backend.example.workers.dev`

## 9. 本地 ATI 对接云端

本地运行时最终不应继续依赖当前仓库中的模拟授权状态，而是通过云端平台对接。

建议新增或切换以下本地配置：

- `ATI_CLOUD_API_BASE_URL`
- `ATI_CLOUD_PUBLIC_KEY`
- `ATI_CLOUD_APP_URL`
- `ATI_CLOUD_ENVIRONMENT_BIND_TIMEOUT`

关键链路：

1. 本地首次安装后进入 onboarding
2. 跳转云端前端登录
3. 云端前端调用云端后端创建 Checkout Session
4. Stripe 回跳云端前端
5. 云端后端签发 runtime lease
6. 本地 `license-agent` 轮询或回调拉取 lease
7. 本地 watchdog / registry / gateway 按 entitlement 生效

## 10. Waiting List 邮件链路

推荐实现：

1. 前端调用 `POST /api/license/waiting-list`
2. Worker 写入 `waiting_list_entries`
3. Worker 将通知任务推入 Queue
4. Queue Consumer 触发 Cloudflare Email Service
5. 发送结果持久化到 `notification_events`
6. 管理员后台可重发或标记已发送

## 11. 上线前核对清单

1. Stripe test / live key 分离
2. Webhook secret 已配置
3. Customer Portal 已开启
4. D1 migration 已执行
5. Queue producer / consumer 绑定已生效
6. Email 域名、发件人、DKIM/SPF 已验证
7. Pages 已配置生产域名
8. 管理员账号已就绪
9. EULA 当前版本号已确认
10. 本地环境的 `ATI_CLOUD_API_BASE_URL` 已切换到生产地址

