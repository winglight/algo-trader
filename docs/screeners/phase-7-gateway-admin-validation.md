# Phase 7 — Gateway、会员与管理员权限验证

状态：**COMPLETED / LOCAL GATEWAY + CLOUD ADMIN LEASE VERIFIED**
更新时间：2026-08-11

## 1. 本地 Gateway

- 新增 discovery-only `ScreenersServiceClient`；每次调用通过 `ServiceConfigResolver`
  解析注册名 `screeners`，没有静态 service URL fallback；
- 新增 `/screeners` 与兼容 `/api/screeners` Gateway 路由，保留上游状态码、JSON
  error envelope、`If-Match` 与 request ID；客户端提供的 actor header 会被丢弃，
  actor 固定来自 cloud runtime lease；
- REST 与 WebSocket 共用四项 fail-closed 条件：部署开关、cloud lease `isAdmin=true`、
  `screeners` allowed service、`local_trading.screeners.enabled=true`；本地 JWT 的
  `admin` role 不能替代 cloud admin lease；
- feature flag 关闭时 REST 返回 404；普通用户、缺少 service 或 entitlement 时返回
  403；页面可直接使用 system/license 的 `features.screeners.visible` 投影；
- Redis `screeners:runtime:summaries` 与 `screeners:runtime:*:events` 分别映射到既有
  WebSocket 的 `screener.runtime.summary` 与 `screener.runtime.event`；没有轮询；
- 显式订阅或 WebSocket 重连时，Gateway 从 Screeners 读取 Definition/runtime，发送
  `screener.gateway-snapshot.v1` snapshot；
- lease 撤销或 hard-expire 后，已存在订阅也会在 Redis forward hook 被阻断，不再收到
  Screeners event；
- private admin preview 开启后，Screeners `/screeners/*` 端点要求
  `X-Screeners-Gateway-Secret`；直接访问 8116 不能绕过 Gateway。health/docs 保持独立
  服务的可观测约定；
- Screeners 服务注册 metadata 公开 runtime summary channel 与 per-definition event
  pattern，供统一发现和调试使用。

## 2. Cloud 管理员会员能力

Cloud 改动位于非 `main` 分支 `feature/screeners-v1-phase7`，提交：
`3c62ec1 feat(screeners): add admin-only cloud entitlement`。未合并、未部署。

- 平台管理员合成计划新增 service `screeners` 与 entitlement
  `local_trading.screeners.enabled=true`；
- `/auth/me`、runtime lease issue、heartbeat 与 renew 都保留两项能力；
- 普通预置计划不包含 Screeners，普通用户 runtime lease 始终过滤该 service 和
  entitlement；
- 会员计划 create/update 若尝试保存 Screeners，后端拒绝
  `screeners_admin_preview_only`；tenant entitlement override 同样不能注入；
- 初始化会清理旧 member plan、revision、non-admin lease 中可能遗留的 Screeners
  权限；principal 与 lease 生成处另有 defense-in-depth 过滤；
- Membership Plan Editor 显示禁用的 `Screeners service` 项及
  `Platform-admin preview only` Hint；不能勾选；
- Screeners 没有加入 Free/Research/Pro 的 summary、presentation 或 Marketing benefit。

## 3. 权限矩阵

| Deployment flag | Lease admin | Service | Entitlement | 结果 |
|---:|---:|---:|---:|---|
| 0 | 1 | 1 | 1 | 404，feature projection false |
| 1 | 0 | 1 | 1 | 403，伪造本地 admin role 无效 |
| 1 | 1 | 0 | 1 | 403 |
| 1 | 1 | 1 | 0 | 403 |
| 1 | 1 | 1 | 1 | REST/WS authorized |

另已覆盖 missing registry、direct service port、lease revoke、hard expiry、普通用户
issue/heartbeat/renew 不出现 Screeners，以及管理员 issue/heartbeat/renew 持续保留。

## 4. 验证结果

| 范围 | 结果 |
|---|---:|
| Local Gateway/Screeners/system/license targeted regression | 70 passed |
| Local Phase 7 focused permission + WebSocket suite | 11 passed |
| Local changed-file Ruff | passed |
| Local Python compile + `git diff --check` | passed |
| Cloud Phase 7 targeted membership/lease tests | 4 passed |
| Cloud Platform frontend production build | passed |
| Cloud Python compile + `git diff --check` | passed |

Cloud `tests/test_platform_app.py` 全文件审计结果为 `126 passed, 12 skipped, 7 failed`。
7 个失败位于既有 credit、analytics cache、development Waffo write、waitlist notification
与 Studio run-constraint 行为，与本阶段 Screeners 修改路径和新增断言无关；Phase 7 的
四个 entitlement/lease 用例全部通过。此结果保留为基线证据，不通过隐藏或修改既有
断言处理。

## 5. Exit Gate

- 普通用户既看不到 feature projection，也不能调用 REST、订阅 WS 或通过会员计划/
  tenant override 获得权限；
- 平台管理员必须同时持有部署开关、有效 cloud admin lease、service grant 与 entitlement；
- Gateway 不直接使用静态地址，missing registry 返回 503；
- private service port 在 preview 开启时只接受 Gateway shared secret；
- 实时状态只使用 Redis 到现有 WebSocket，重连 snapshot 不依赖 polling。
