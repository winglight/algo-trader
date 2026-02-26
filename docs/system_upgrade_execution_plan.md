# 系统升级四项需求详细开发方案与实施计划（待审核）

基于 `docs/system_upgrade_plan.md` 的重写版。  
本文件用于**开发前评审**，目标是明确具体修改点；通过审核前不进入编码。

## 0. 修订说明（对应你指出的问题）

1. 上一版文档确实偏“概括性计划”。本版改为**可执行的前后端改造方案**（到文件级、接口级、容器级、测试级）。
2. 审计需求明确拆成两块后台能力：
   - `audit-service`（新模块）：统计分析、漏斗聚合、问题识别、AI分析。
   - `service-watchdog`（现有模块增强）：新增数据采集接口（Collector）。
3. 其余服务（`account/orders/market_data/risk/strategy/news`）统一接入 collector，上报事件，形成类似 Google Analytics 的事件流。
4. 其余 3 个需求补齐了具体改动点，避免歧义。

## 1. 全局约束与执行顺序

### 1.1 固定顺序（必须按此执行）

1. 需求1：审计服务 + watchdog collector + 全服务埋点接入。
2. 需求2：PairMnqNvda 双 symbol 订阅可视化与策略诊断闭环。
3. 需求3：News LLM Trade 新闻源管理/诊断/抓取重构。
4. 需求4：回测体系（`backtest-service` + `strategy-backtest` 容器组）。

### 1.2 全局部署约束

1. `audit-service` 为新模块，独立容器单独运行。
2. 回测以独立容器组运行：`backtest-service` + `strategy-backtest`。
3. 回测容器组与主程序共用同一个 Redis/MariaDB 地址。
4. Redis 使用独立 DB（默认建议 `DB=8`，可配置）。
5. MariaDB 使用独立数据库（默认建议 `algo_trader_backtest`，可配置）。
6. 回测数据库复用策略相关表结构（如 `strategies`、`strategy_risk_settings`），并新增回测运行相关表。

### 1.3 每个需求的门禁（完成后才能进入下一项）

1. 代码改动清单 + API契约 + 配置项更新完成。
2. 最少一组后端测试与一组前端检查通过。
3. 给出独立可执行的验收命令和结果。

---

## 2. 需求1：审计服务（Audit）+ Watchdog 采集接口（Collector）

### 2.1 目标拆分

1. 新增 `audit-service`：事件接收、聚合统计、漏斗分析、异常识别、AI报告。
2. 增强 `tools/service_watchdog.py`：提供 collector API，负责接收各服务事件并转发到 `audit-service`。
3. 所有核心服务接入统一上报客户端（`src/common`），上报标准化事件。
4. 主前端新增 Audit 页面入口（`PnL` 右侧）并展示漏斗/问题/AI分析结果。

### 2.2 事件模型（统一契约）

事件字段（watchdog collector 入参）：

1. `event_id`（UUID）
2. `event_name`（如 `orders.submit.succeeded`）
3. `event_time`（UTC ISO8601）
4. `service`（`account|orders|market_data|risk|strategy|news|watchdog`）
5. `stage`（`infra|market_data|strategy|risk|order|news|performance`）
6. `level`（`info|warn|error`）
7. `correlation_id`（串联订阅->信号->订单->成交）
8. `strategy_id`（可选）
9. `symbols`（可选数组）
10. `client_id`（容器名/实例名）
11. `session_id`（进程启动会话）
12. `params`（JSON 扩展字段）

### 2.3 新增/改造 API

### A. Watchdog Collector（在 `service-watchdog`）

1. `POST /watchdog/collect/events`：接收单条或批量事件。
2. `GET /watchdog/collect/healthz`：collector 健康检查。
3. `GET /watchdog/collect/stats`：缓冲队列长度、投递成功率、失败计数。

### B. Audit Service（新模块）

1. `POST /audit/events/ingest`：watchdog 批量投递事件。
2. `GET /audit/funnel`：漏斗统计。
3. `GET /audit/issues`：异常列表。
4. `POST /audit/issues/{id}/resolve`：问题处理。
5. `POST /audit/ai/analyze`：触发 AI 分析。
6. `GET /audit/ai/reports`：查询 AI 报告。

### 2.4 后端改动清单（文件级）

### A. 新增 `audit-service`

1. 新增目录：`src/audit_service/`
2. 新增文件：`application.py`、`main.py`、`config.py`、`api.py`、`schemas.py`、`repository.py`、`analysis.py`、`ai.py`
3. 新增数据初始化脚本（建议）：`public/mariadb_audit_init.sql`

### B. 增强 watchdog（Collector + 转发器）

1. 修改：`tools/service_watchdog.py`
2. 新增：collector HTTP server、内存缓冲、失败重试、批量转发到 `AUDIT_SERVICE_URL`
3. 新增本地持久化队列文件：`logs/service_watchdog.collector.queue.jsonl`

### C. 新增共享埋点客户端（供各服务调用）

1. 新增：`src/common/audit_event.py`
2. 新增：`src/common/audit_client.py`
3. 能力：异步上报、批量、重试退避、失败降级（不阻塞交易主流程）

### D. 各服务接入埋点（最小改动集）

1. `src/account/config.py`、`src/account/application.py`、`src/account/service.py`
2. `src/orders/config.py`、`src/orders/application.py`、`src/orders/service.py`
3. `src/market_data/config.py`、`src/market_data/application.py`、`src/market_data/routes/subscription.py`、`src/market_data/service.py`
4. `src/risk_service/config.py`、`src/risk_service/application.py`、`src/risk_service/service.py`
5. `src/strategy_service/config.py`、`src/strategy_service/application.py`、`src/strategy/resources.py`
6. `src/news_service/config.py`、`src/news_service/application.py`、`src/news_service/background/ingestor.py`

### 2.5 前端改动清单（主前端）

1. 修改：`frontend/src/components/layout/TopBar.tsx`（在 `PnL` 右侧新增 `Audit`）
2. 修改：`frontend/src/components/navigation/SideNavigation.tsx`（新增 Audit 导航）
3. 修改：`frontend/src/router/index.tsx`（新增 `/audit` 路由）
4. 新增：`frontend/src/pages/AuditPage.tsx`
5. 新增：`frontend/src/pages/audit/FunnelPanel.tsx`、`IssuesPanel.tsx`、`AiReportPanel.tsx`
6. 新增：`frontend/src/services/auditService.ts`

### 2.6 容器与脚本改造

1. 新增：`docker/Dockerfile.audit-service`
2. 修改：`docker/docker-compose.yml`（增加 `audit-service`）
3. 修改：`docker/docker-compose.ghcr.yml`（增加 `audit-service`）
4. 修改：`scripts/run/backend.sh`（新增 `audit` 服务映射，建议端口 `8109`）
5. 新增：`config/audit_service.env.example`
6. 新增：`scripts/env/generate_audit_service_env.py`

### 2.7 测试计划

1. 新增：`tests/test_service_watchdog_collector.py`
2. 新增：`tests/audit_service/test_audit_ingest_and_funnel.py`
3. 新增：`tests/audit_service/test_audit_issue_detection.py`
4. 前端新增：`frontend/src/pages/audit/AuditPage.test.tsx`

### 2.8 需求1独立验收

1. `audit-service` 可独立启动并健康：`GET http://127.0.0.1:8109/healthz`
2. watchdog collector 可独立健康：`GET http://127.0.0.1:<collector_port>/watchdog/collect/healthz`
3. 通过 collector 注入测试事件后，`GET /audit/funnel` 可见数据
4. 主前端可打开 `/audit`，看到漏斗、问题列表、AI 报告入口

---

## 3. 需求2：PairMnqNvda 双 symbol 订阅展示与诊断闭环

### 3.1 目标

1. 前端可同时展示 primary/secondary 的订阅状态（MNQ + NVDA）。
2. 策略端可解释“为何无信号/无订单”（不再静默）。
3. 修复 symbol 归一化不一致导致的事件丢弃。

### 3.2 后端改动清单（文件级）

### A. Strategy 微服务（下游）

1. 修改：`src/strategy/routes.py`
2. 新增：`GET /strategies/market-data/snapshot`
3. 新增：`GET /strategies/{strategy_id}/market-data/targets`
4. 修改：`src/strategy/resources.py`
5. 扩展 `targets[]` 与 health 字段输出（`missing_streams`、`last_failure_reason`、时间戳等）

### B. API Gateway（上游）

1. 修改：`src/server/strategy.py`（新增 DTO 和 client 方法）
2. 修改：`src/server/routes/strategy.py`（新增透传路由）

### C. Pair 策略逻辑

1. 修改：`src/strategies/pair_trading.py`
2. 增加结构化诊断事件：
   - `pair.market_event.received`
   - `pair.market_event.ignored`（reason 明确）
   - `pair.market_event.waiting_for_peer`
   - `pair.spread.computed`
   - `pair.signal.generated`
   - `pair.order.submitted` / `pair.order.blocked_by_risk`
3. 新增共享 symbol 规范化工具（建议）：`src/common/symbols.py`
4. 在 `on_market_event` 统一规范化 event symbol，再进行 primary/secondary 匹配

### 3.3 前端改动清单

1. 修改：`frontend/src/features/dashboard/types.ts`（新增 runtime targets 类型）
2. 修改：`frontend/src/services/strategyApi.ts`（解析 targets 与 health，新增 targets 拉取接口）
3. 修改：`frontend/src/features/strategies/components/runtimeMetrics.ts`（支持 targets 维度）
4. 修改：`frontend/src/features/strategies/components/StrategyDetailPanel.tsx`
5. 新增“订阅目标表（targets）”和“Data Pipeline Debug”卡片

### 3.4 测试计划

1. 新增：`tests/test_strategy_routes_market_data_snapshot.py`
2. 新增：`tests/test_pair_trading_symbol_normalization.py`
3. 扩展：`frontend/src/features/strategies/components/StrategyDetailPanel.runtimeTargets.test.tsx`

### 3.5 需求2独立验收

1. `GET /strategies/market-data/snapshot` 返回 `targets[]` 且区分 `primary/secondary`
2. PairMnqNvda 页面可看到两条目标行（MNQ/NVDA）
3. 模拟异常 symbol 时，出现 `pair.market_event.ignored` 且 reason 正确
4. secondary 缺失时，出现 `waiting_for_peer`，可在 UI/日志看到

---

## 4. 需求3：News LLM Trade 新闻源重构（IB + Crawler + 诊断）

### 4.1 目标

1. 新闻源从静态配置升级为可管理、可测试、可诊断。
2. “IB 返回空”可归因（provider/conId/权限/参数/无数据）。
3. 支持 web crawler 两级抓取（list/detail）。

### 4.2 后端改动清单（文件级）

### A. 配置模型升级

1. 修改：`src/news_service/config.py`
2. `SourceSettings` 扩展为：`source_id`、`type`、`enabled`、`schedule`、`params`、`runtime_status`
3. 保留旧字段兼容（旧配置可无缝读取）

### B. 新闻源管理 API

1. 修改：`src/news_service/api.py`
2. 新增：
   - `GET /news/sources`
   - `PUT /news/sources`
   - `POST /news/sources/test`
3. 修改：`src/news_service/schemas.py`（新增 source DTO）

### C. Source 执行层

1. 新增目录：`src/news_service/sources/`
2. 新增文件：`base.py`、`registry.py`、`ib_source.py`、`crawler_source.py`
3. 修改：`src/news_service/background/ingestor.py`（source 运行状态回写）

### D. 外部访问日志与审计联动

1. 新增：`logs/news_fetch_requests.log`（JSONL）
2. 每次抓取记录：source、provider/url、symbol、conId、latency、count、error_class
3. 将 source 健康事件上报 watchdog collector（接入需求1事件链路）

### E. 网关同步

1. 修改：`src/server/news.py`（新增 source DTO/client）
2. 修改：`src/server/routes/news.py`（新增 `/news-service/news/sources*` 透传）

### 4.3 前端改动清单

1. 修改：`frontend-model-ops/src/app/routes/news/NewsDashboard.tsx`
2. 新增：`frontend-model-ops/src/app/routes/news/components/SourcesPanel.tsx`
3. 新增：`frontend-model-ops/src/app/routes/news/components/IbDiagnosticsPanel.tsx`
4. 修改：`frontend-model-ops/src/services/newsService.ts`（sources 管理与 test API）

### 4.4 依赖与容器改造

1. 修改 `news-service` 镜像（Playwright/Chromium 依赖）
2. 增加环境变量：
   - `NEWS_SOURCE_CRAWLER_ENABLED`
   - `NEWS_SOURCE_CRAWLER_HEADLESS`
   - `NEWS_SOURCE_REQUEST_TIMEOUT`
   - `NEWS_SOURCE_MAX_CONCURRENCY`

### 4.5 测试计划

1. 新增：`tests/news_service/test_news_sources_config.py`
2. 新增：`tests/news_service/test_ib_source_diagnostics.py`
3. 新增：`tests/news_service/test_crawler_source_pipeline.py`
4. 新增前端：`frontend-model-ops/.../SourcesPanel.test.tsx`

### 4.6 需求3独立验收

1. `GET /news-service/news/sources` 返回 source 配置和 runtime_status
2. `POST /news-service/news/sources/test` 可执行 IB/crawler 测试并返回样本
3. `logs/news_fetch_requests.log` 可见请求与错误分类
4. NewsDashboard 可配置 source、执行 test、查看结果

---

## 5. 需求4：回测体系重构（Backtest Service + Strategy Backtest 容器组）

### 5.1 目标

1. 新增 `backtest-service`，向策略服务提供 account/orders/market-data 同形接口。
2. `strategy-backtest` 复用现有策略服务代码，仅通过配置切换依赖。
3. 与主系统共用 Redis/MariaDB 地址，但用**独立 Redis DB + 独立 MariaDB 数据库**隔离。
4. 回测数据库复用策略表结构，并新增回测运行表。

### 5.2 容器组设计（独立运行）

1. 新增：`docker/docker-compose.backtest.yml`
2. 服务：
   - `backtest-service`（端口建议 `8108`）
   - `strategy-backtest`（端口建议 `8204`，避免与主 `8104` 冲突）
3. 不启动 Redis/MariaDB 容器，直接连接主中间件地址
4. 关键环境变量：
   - `REDIS_URL=redis://:<pwd>@<host>:<port>/8`
   - `MARIADB_URL=.../algo_trader_backtest`
   - `STRATEGY_SERVICE_DISCOVERY_ENABLED=0`
   - `STRATEGY_MARKET_DATA_BASE_URL=http://backtest-service:8108`
   - `STRATEGY_ORDERS_BASE_URL=http://backtest-service:8108`
   - `STRATEGY_ACCOUNT_BASE_URL=http://backtest-service:8108`

### 5.3 后端改动清单（文件级）

### A. 新增 backtest-service

1. 新增目录：`src/backtest_service/`
2. 新增文件：`application.py`、`main.py`、`config.py`、`api.py`、`schemas.py`、`repository.py`
3. 新增引擎子模块：`engine/replay.py`、`engine/matching.py`

### B. 接口兼容（优先兼容 strategy 现有 client）

1. `GET /healthz`
2. `POST /market/subscription/start`
3. `GET /market/subscription`
4. `POST /market/subscription/resubscribe`
5. `POST /market/subscription/stop`
6. `GET /market/bar/latest`
7. `GET /market/dom/latest`
8. `GET /market/ticker/latest`
9. `POST /orders`
10. `GET /orders`
11. `POST /orders/sync`
12. `GET /positions`、`GET /account/positions`
13. `GET /account/summary`

### C. 数据库与表结构

1. 新建回测数据库：`algo_trader_backtest`
2. 复用策略相关表 DDL（来源 `data/mariadb_init.sql`，发布副本为 `public/mariadb_init.sql`）：
   - `strategies`
   - `strategy_risk_settings`
   - 与策略运行依赖的必要关联表
3. 新增回测表：
   - `backtest_runs`
   - `backtest_run_events`
   - `backtest_orders`
   - `backtest_fills`
   - `backtest_reports`

### D. 运行脚本与配置

1. 新增：`docker/Dockerfile.backtest-service`
2. 新增：`config/backtest_service.env.example`
3. 新增：`config/strategy_service_backtest.env.example`
4. 新增（可选）：`scripts/run/backend_backtest.sh`

### 5.4 测试计划

1. 新增：`tests/backtest/test_market_subscription_compat.py`
2. 新增：`tests/backtest/test_order_matching.py`
3. 新增：`tests/backtest/test_account_positions.py`
4. 新增：`tests/backtest/test_storage_isolation.py`（Redis DB 与 MariaDB DB 隔离）

### 5.5 需求4独立验收

1. `docker compose -f docker/docker-compose.backtest.yml up -d` 成功
2. `strategy-backtest` 可完成订阅并收到回放数据
3. Redis 校验：回测 key 仅存在 DB8
4. MariaDB 校验：回测数据仅写入 `algo_trader_backtest`
5. 固定区间重复回测，报告结果可复现（允许极小浮点误差）

---

## 6. 阶段交付计划（按顺序）

### 阶段A（需求1）

1. 先打通 collector -> audit-service 的最小闭环
2. 再做各服务埋点接入
3. 最后接 Audit 前端页面

### 阶段B（需求2）

1. 先补策略侧 snapshot/targets API
2. 再补网关与前端 targets 展示
3. 最后修 pair 策略诊断与 symbol 归一化

### 阶段C（需求3）

1. 先做 source 配置模型与管理 API
2. 再做 IB diagnostics
3. 再做 crawler source 与 UI

### 阶段D（需求4）

1. 先完成 market-data 同形接口（让策略跑起来）
2. 再接订单/账户闭环
3. 最后做回测报告与隔离验证

---

## 7. 评审通过后的执行方式

1. 你确认本文件后，我按顺序从需求1开始实际开发。
2. 每完成一个需求，我会提交：
   - 实际变更文件清单
   - 验收命令与结果
   - 风险与遗留项
3. 你确认通过后再进入下一个需求。
