# ATI Cloud Platform

`cloud/` 是 ATI 云端授权平台的独立项目目录，不与本地运行时 `src/server` / `frontend` 混在同一个应用内。

目录约定：

- `backend/`: Cloudflare Workers 后端，负责账号、订阅、试用、Waiting List、EULA、环境绑定、runtime lease、Stripe Webhook、管理员 API
- `frontend/`: Cloudflare Pages 前端，负责用户门户、支付入口、管理员后台、Waiting List、EULA 展示与订阅管理

推荐部署拓扑：

```text
cloud/frontend  -> Cloudflare Pages
cloud/backend   -> Cloudflare Workers
storage         -> D1 + KV + Queues + Durable Objects
mail            -> Cloudflare Email Service
billing         -> Stripe
alerts          -> Telegram Bot API
```

本目录只承载云端平台代码和部署配置，不与本地 ATI 主程序共享运行环境。

上线文档：

- [docs/cloud/design.md](/Users/chenyu/work/opensource/algo-trader/docs/cloud/design.md)
- [docs/cloud/deployment.md](/Users/chenyu/work/opensource/algo-trader/docs/cloud/deployment.md)

