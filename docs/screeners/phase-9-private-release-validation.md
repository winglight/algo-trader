# Phase 9 — Private 发布、Public 排除与回滚

状态：**COMPLETED / RELEASE-READY, NOT DEPLOYED**
更新时间：2026-08-12

## 1. Private 打包边界

Private 本地运行包含以下接线：

- `docker/Dockerfile.screeners`：只安装共享 SDK、Broker SDK、`src/screeners` 及服务所需
  的共享 server 支撑代码，入口为 `docker/start_screeners_service.sh`，端口 8116；
- `docker/docker-compose.yml`：`screeners-service` 使用独立容器
  `algo-trader-screeners`，连接 Broker Runner 与 Strategy SPEC，挂载现有数据/日志配置，
  对 Broker Runner 使用 healthy dependency，对服务自身提供 healthcheck；
- 主 Backend 的 managed services 与 optional discovery 包含 `screeners`；Service Watchdog
  使用独立 Screeners target/container；Frontend 只依赖 service started，不直接访问 8116；
- `scripts/run/backend.sh` 支持 start/restart/stop/log path/port/env generator；
- `scripts/env/generate_all_envs.sh` 生成 `config/screeners_service.env`；
- private `scripts/deploy/build_and_push_services.sh` 新增
  `screeners-service|docker/Dockerfile.screeners` image，public image builder 不包含它；
- 服务继续通过 `screeners` 注册名发现，不添加静态 URL fallback。

本阶段没有推送镜像、没有启动生产部署，也没有修改 Cloud 分支的合并状态。

## 2. 安全发布顺序

以下为运维 runbook，不应一次性跳过 gate：

1. 保持 `SCREENERS_ADMIN_PREVIEW_ENABLED=false`；
2. 用密码管理器生成并保存一个至少 32-byte 的随机
   `SCREENERS_GATEWAY_SHARED_SECRET`，Backend 与 Screeners 注入相同值，不提交到 Git；
3. 运行 `scripts/env/generate_all_envs.sh`，审查
   `config/screeners_service.env` 的 Redis/MariaDB/registry/broker-runner 设置；
4. 构建 private `screeners-service` image，部署 Screeners、Backend、Frontend 和 Watchdog；
5. 验证 8116 health、服务注册 metadata、MariaDB `screeners_*` schema 和 7-day retention；
6. 通过带有效 cloud platform-admin lease 的 Gateway 执行 Catalog status/refresh；确认 active
   version、数量比保护与每日 03:15 America/New_York 调度；
7. 确认普通 Free/Research/Pro 与 public runtime 的 feature projection 仍为 false；
8. 只对一个 private 管理员环境设置 `SCREENERS_ADMIN_PREVIEW_ENABLED=true`，重启
   Backend 与 Screeners 使 shared gate 一致；
9. 先运行 Preview，再运行 IB Paper runtime；随后依次开启 browser notification、manual
   Strategy SPEC deployment；
10. AUTO_PAPER 最后单独启用，且 Definition 必须精确绑定 package/version/template，继续
    受 Paper-only、幂等、并发和冷却门禁保护。

`SCREENERS_GATEWAY_SHARED_SECRET` 不得放入命令历史、日志、截图或文档示例。Catalog refresh
必须带唯一 `Idempotency-Key`，不能用定时轮询替代每日任务。

## 3. 回滚

回滚不删除 Definition、Catalog、结果或 7 天 Trace：

1. 先把 `SCREENERS_ADMIN_PREVIEW_ENABLED=false` 同时应用到 Backend 与 Screeners；
2. 重启这两个服务，确认 feature projection false、REST 404、WS subscribe 被拒绝；
3. 停止 `screeners-service`；Backend 将其视为 optional discovery，不影响账户、订单、市场
   数据和 Strategy SPEC；
4. 如需回退 image，恢复上一版本 Backend/Frontend/Screeners image；保留数据库表；
5. 不回滚 Cloud 普通会员数据，因为普通 plan/lease 从未获得 Screeners service 或
   entitlement。

## 4. Public 排除

Public 独立仓库 `algo-trader-ib` 已执行直接删除旧代码边界：

- 删除 `config/strategy_service.env.example` 中旧 `STRATEGY_SCREENER_*` 变量；
- 删除 public `algo_trader.sql` 中旧 Strategy Screener columns、`screener_results` 和
  `screener_result_symbols`；不提供迁移、冻结或兼容读取；
- public compose、middle compose、installer、Watchdog、service env、SQL 中均不存在
  Screeners service、8116 或 Screeners image；
- public repo 新增 stdlib unittest，逐文件阻止上述内容重新进入；
- main repo 的 negative test 同时扫描真实 `public` symlink、public GHCR compose、public
  Watchdog 和 public image builder；
- public 使用同一前端 bundle时，license/system projection 默认 false，因此不动态加载
  Screeners chunk，不请求 `/screeners`，本地 admin role 也不能绕过 cloud lease gate。

## 5. 验证结果

| 范围 | 结果 |
|---|---:|
| Private local Compose config | passed |
| Main GHCR/public Compose config | passed |
| Public root + middle Compose config | passed（仅既有缺省 env warnings） |
| Main private/public wiring + Gateway targeted tests | 19 passed |
| Public standalone exclusion tests | 3 passed |
| Public tree `screener(s)`/8116 scan | no runtime matches |
| Main/Public `git diff --check` | passed |

本阶段遵照用户指示，没有再次健康检查或重启 Strategy SPEC。验证只覆盖静态 Compose、
Screeners 打包/权限测试与 public exclusion。

## 6. Exit Gate

- Private image/build/Compose/env/launcher/Watchdog 形成完整发布闭环；
- flag 默认 false，只有有效 cloud platform-admin lease + service + entitlement 才可见/可调用；
- public installer、compose、database、env、watchdog 和 image list 全部排除新旧 Screeners；
- 回滚先关闭 gate，再停 optional service，不删除业务数据；
- V1 代码完成，但 production enable/push/deploy 仍需人工发布确认。
