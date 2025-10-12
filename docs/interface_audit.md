# 主程序 FastAPI 接口索引

下表逐项罗列主程序（运行在 `http://localhost:8000`）当前暴露的全部 FastAPI 接口，包括 HTTP 与 WebSocket 入口，并给出精确的代码文件及行号，便于排查 404 等转发问题。若接口在 `/api/...` 下另有兼容别名，则与同一处理函数共享实现，故未重复列出。

## HTTP / WebSocket 接口总览

| 模块 | 方法 | 服务 URL | 代码位置 |
| --- | --- | --- | --- |
| 认证 | POST | http://localhost:8000/login | `src/server/routes/auth.py` L25-L42【F:src/server/routes/auth.py†L25-L42】 |
| 认证 | GET | http://localhost:8000/auth/me | `src/server/routes/auth.py` L45-L51【F:src/server/routes/auth.py†L45-L51】 |
| 账户 | GET | http://localhost:8000/account/summary | `src/server/routes/account.py` L202-L218【F:src/server/routes/account.py†L202-L299】 |
| 账户 | GET | http://localhost:8000/account/positions | `src/server/routes/account.py` L249-L265【F:src/server/routes/account.py†L221-L299】 |
| 账户 | POST | http://localhost:8000/account/subscribe | `src/server/routes/account.py` L268-L280【F:src/server/routes/account.py†L268-L299】 |
| 账户 | POST | http://localhost:8000/account/unsubscribe | `src/server/routes/account.py` L285-L299【F:src/server/routes/account.py†L285-L299】 |
| 通知 | GET | http://localhost:8000/notifications | `src/server/routes/notifications.py` L37-L50【F:src/server/routes/notifications.py†L37-L108】 |
| 通知 | POST | http://localhost:8000/notifications | `src/server/routes/notifications.py` L53-L71【F:src/server/routes/notifications.py†L53-L71】 |
| 通知 | POST | http://localhost:8000/notifications/{notification_id}/ack | `src/server/routes/notifications.py` L73-L82【F:src/server/routes/notifications.py†L73-L96】 |
| 通知 | POST | http://localhost:8000/notifications/ack | `src/server/routes/notifications.py` L85-L89【F:src/server/routes/notifications.py†L85-L96】 |
| 通知 | POST | http://localhost:8000/notifications/ack-all | `src/server/routes/notifications.py` L92-L96【F:src/server/routes/notifications.py†L92-L96】 |
| 通知 | DELETE | http://localhost:8000/notifications/{notification_id} | `src/server/routes/notifications.py` L99-L108【F:src/server/routes/notifications.py†L99-L108】 |
| 订单 | GET | http://localhost:8000/orders | `src/server/routes/orders.py` L82-L132【F:src/server/routes/orders.py†L82-L229】 |
| 订单 | POST | http://localhost:8000/orders | `src/server/routes/orders.py` L133-L160【F:src/server/routes/orders.py†L133-L160】 |
| 订单 | POST | http://localhost:8000/orders/submit | `src/server/routes/orders.py` L139-L160【F:src/server/routes/orders.py†L133-L160】 |
| 订单 | DELETE | http://localhost:8000/orders/{order_id} | `src/server/routes/orders.py` L163-L185【F:src/server/routes/orders.py†L163-L185】 |
| 订单 | POST | http://localhost:8000/orders/cancel | `src/server/routes/orders.py` L187-L202【F:src/server/routes/orders.py†L187-L202】 |
| 订单 | POST | http://localhost:8000/orders/cancel_all | `src/server/routes/orders.py` L205-L228【F:src/server/routes/orders.py†L205-L228】 |
| 订单 | POST | http://localhost:8000/orders/bulk | `src/server/routes/orders.py` L209-L228【F:src/server/routes/orders.py†L205-L228】 |
| 行情 | GET | http://localhost:8000/market/historical | `src/server/routes/market.py` L42-L101【F:src/server/routes/market.py†L42-L135】 |
| 行情 | GET | http://localhost:8000/market/kline | `src/server/routes/market.py` L72-L102【F:src/server/routes/market.py†L72-L135】 |
| 行情 | GET | http://localhost:8000/market/availability | `src/server/routes/market.py` L104-L133【F:src/server/routes/market.py†L104-L133】 |
| 行情目录 | GET | http://localhost:8000/data/market/ranges | `src/server/routes/data.py` L47-L67【F:src/server/routes/data.py†L47-L67】 |
| 行情目录 | POST | http://localhost:8000/data/market/catalog/refresh | `src/server/routes/data.py` L70-L85【F:src/server/routes/data.py†L70-L85】 |
| 行情目录 | POST | http://localhost:8000/data/market/backfill | `src/server/routes/data.py` L87-L105【F:src/server/routes/data.py†L87-L105】 |
| 行情目录 | GET | http://localhost:8000/data/market/backfill | `src/server/routes/data.py` L108-L116【F:src/server/routes/data.py†L108-L149】 |
| 行情目录 | GET | http://localhost:8000/data/market/backfill/{job_id} | `src/server/routes/data.py` L118-L132【F:src/server/routes/data.py†L118-L149】 |
| 行情目录 | POST | http://localhost:8000/data/market/backfill/{job_id}/run | `src/server/routes/data.py` L135-L149【F:src/server/routes/data.py†L135-L149】 |
| 风控 | GET | http://localhost:8000/risk/rules | `src/server/routes/risk.py` L46-L60【F:src/server/routes/risk.py†L46-L158】 |
| 风控 | GET | http://localhost:8000/risk/rules/{rule_id} | `src/server/routes/risk.py` L63-L84【F:src/server/routes/risk.py†L63-L158】 |
| 风控 | POST | http://localhost:8000/risk/rules | `src/server/routes/risk.py` L85-L107【F:src/server/routes/risk.py†L85-L158】 |
| 风控 | PUT | http://localhost:8000/risk/rules/{rule_id} | `src/server/routes/risk.py` L108-L135【F:src/server/routes/risk.py†L108-L158】 |
| 风控 | DELETE | http://localhost:8000/risk/rules/{rule_id} | `src/server/routes/risk.py` L136-L158【F:src/server/routes/risk.py†L136-L158】 |
| 风控 | POST | http://localhost:8000/risk/evaluate/order | `src/server/routes/risk.py` L159-L178【F:src/server/routes/risk.py†L159-L231】 |
| 风控 | POST | http://localhost:8000/risk/evaluate/position | `src/server/routes/risk.py` L181-L201【F:src/server/routes/risk.py†L181-L231】 |
| 风控 | GET | http://localhost:8000/risk/events | `src/server/routes/risk.py` L203-L227【F:src/server/routes/risk.py†L203-L231】 |
| 风控 | GET | http://localhost:8000/risk/metrics | `src/server/routes/risk.py` L230-L248【F:src/server/routes/risk.py†L230-L248】 |
| 策略 | GET | http://localhost:8000/strategy/templates | `src/server/routes/strategy.py` L121-L140【F:src/server/routes/strategy.py†L121-L160】 |
| 策略 | GET | http://localhost:8000/strategy | `src/server/routes/strategy.py` L142-L160【F:src/server/routes/strategy.py†L142-L160】 |
| 策略 | POST | http://localhost:8000/strategy | `src/server/routes/strategy.py` L163-L185【F:src/server/routes/strategy.py†L163-L185】 |
| 策略 | POST | http://localhost:8000/strategy/{strategy_id}/start | `src/server/routes/strategy.py` L187-L214【F:src/server/routes/strategy.py†L187-L236】 |
| 策略 | POST | http://localhost:8000/strategy/{strategy_id}/stop | `src/server/routes/strategy.py` L216-L236【F:src/server/routes/strategy.py†L216-L236】 |
| 策略 | DELETE | http://localhost:8000/strategy/{strategy_id} | `src/server/routes/strategy.py` L239-L262【F:src/server/routes/strategy.py†L239-L262】 |
| 策略 | POST | http://localhost:8000/strategy/{strategy_id}/parameters | `src/server/routes/strategy.py` L264-L285【F:src/server/routes/strategy.py†L264-L285】 |
| 策略 | POST | http://localhost:8000/strategy/{strategy_id}/schedule | `src/server/routes/strategy.py` L287-L309【F:src/server/routes/strategy.py†L287-L309】 |
| 策略 | GET | http://localhost:8000/strategy/{strategy_id}/performance | `src/server/routes/strategy.py` L312-L339【F:src/server/routes/strategy.py†L312-L339】 |
| 策略 | GET | http://localhost:8000/strategy/{strategy_id}/metrics | `src/server/routes/strategy.py` L342-L359【F:src/server/routes/strategy.py†L342-L359】 |
| 优化器 | POST | http://localhost:8000/optimizer/tasks | `src/server/routes/optimizer.py` L77-L99【F:src/server/routes/optimizer.py†L77-L159】 |
| 优化器 | GET | http://localhost:8000/optimizer/tasks | `src/server/routes/optimizer.py` L101-L120【F:src/server/routes/optimizer.py†L101-L159】 |
| 优化器 | GET | http://localhost:8000/optimizer/tasks/{job_id} | `src/server/routes/optimizer.py` L122-L143【F:src/server/routes/optimizer.py†L122-L159】 |
| 优化器 | GET | http://localhost:8000/optimizer/tasks/{job_id}/result | `src/server/routes/optimizer.py` L145-L159【F:src/server/routes/optimizer.py†L145-L159】 |
| 系统 | GET | http://localhost:8000/system/info | `src/server/routes/system.py` L16-L28【F:src/server/routes/system.py†L16-L45】 |
| 系统 | GET | http://localhost:8000/system/services | `src/server/routes/system.py` L31-L45【F:src/server/routes/system.py†L31-L45】 |
| 系统 | GET | http://localhost:8000/system/logs | `src/server/routes/system.py` L48-L107【F:src/server/routes/system.py†L48-L107】 |
| 系统 | GET | http://localhost:8000/system/logs/stream | `src/server/routes/system.py` L109-L167【F:src/server/routes/system.py†L109-L167】 |
| 文档聚合 | GET | http://localhost:8000/system/docs/aggregate | `src/server/routes/docs.py` L74-L112【F:src/server/routes/docs.py†L74-L112】 |
| 服务管理 | GET | http://localhost:8000/services | `src/server/routes/services.py` L38-L42【F:src/server/routes/services.py†L38-L82】 |
| 服务管理 | POST | http://localhost:8000/services/{service_name}/restart | `src/server/routes/services.py` L51-L72【F:src/server/routes/services.py†L51-L72】 |
| 服务管理 | POST | http://localhost:8000/services/restart-all | `src/server/routes/services.py` L75-L82【F:src/server/routes/services.py†L75-L82】 |
| 健康检查 | GET | http://localhost:8000/health/live | `src/server/routes/health.py` L12-L16【F:src/server/routes/health.py†L12-L18】 |
| 健康检查 | GET | http://localhost:8000/health/ready | `src/server/routes/health.py` L19-L23【F:src/server/routes/health.py†L19-L23】 |
| 实时通道 | WEBSOCKET | ws://localhost:8000/ws/events | `src/server/routes/websocket.py` L15-L69【F:src/server/routes/websocket.py†L15-L69】 |

## 说明

* `/api/...` 开头的兼容路由由 `compat_router`/`public_router` 复用以上处理函数提供，路径不同但不会影响主程序对外的标准入口。【F:src/server/routes/__init__.py†L25-L44】
* 若仍然返回 404，请确认主程序确实加载了 `src/server/routes/include_routes` 并运行在 8000 端口，同时确保请求路径与表格完全一致（区分大小写）。【F:src/server/routes/__init__.py†L25-L44】

## Account 服务 404 排查步骤

1. **查看主程序日志：** 已在 Account 转发逻辑中增加详细日志，一旦下游返回 4xx/5xx 或网络失败，`src/server/account.py` 会打印请求方法、路径、完整 URL 以及 Account 服务的错误明细，便于确认是否因为 Base URL 配置错误而访问到了 `/summary`、`/positions` 等不存在的路径。【F:src/server/account.py†L118-L165】
2. **关注路由层告警：** 当主程序回退到本地兜底数据时，会输出清晰的 warning/error 日志，标记是“客户端未配置”、“服务发现缺失”还是下游报错，可在日志中直接定位具体原因。【F:src/server/routes/account.py†L41-L305】
3. **验证环境变量：** 若日志提示 `account_service.warning` 或 `account_service.url` 异常，请检查 `ACCOUNT_SERVICE_URL` 是否指向 Account 微服务的根地址（例如 `http://localhost:9001/account`），必要时调整为服务的基础域名（如 `http://localhost:9001`）。
4. **重试并比对：** 修正配置后再次访问 `/account/summary` 等接口，若仍返回 404，可结合日志中的 `account_service.url` 与下游服务路由列表逐项核对，确认路径前缀是否匹配。
