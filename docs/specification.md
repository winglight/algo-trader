# 本地交易系统开发规范

本文以当前 Local Runtime 源码为基线。Cloud Strategy Studio、共享 SDK 和 Worker 的研究、回测与模拟功能在各自仓库维护。

## 服务与目录

| 服务 | 源码 | 职责 |
| --- | --- | --- |
| Backend | `src/server` | 认证、授权、服务代理、WebSocket、控制台接口 |
| Broker Runner | `src/broker_runner`、`src/broker_adapters` | 唯一活动 broker profile、行情与账户/订单协议 |
| Account | `src/account` | 账户、持仓、净值、Watchlist |
| Orders | `src/orders` | 下单、撤单、对账、成交与交易日志 |
| Market Data | `src/market_data` | 实时订阅、历史行情、缓存与指标数据 |
| Risk | `src/risk_service` | 账户风控、资产规则与 Exit Engine |
| Strategy Spec | `src/strategy_spec_service` | 版本化 SPEC、部署、策略运行、绩效报告与本地 AI Provider |
| ML inference | `src/ml_inference_runtime` | 校验并执行 SPEC 的可移植 ML 推理包 |
| Screeners | `src/screeners` | 筛选任务、候选标的与一次性 SPEC 部署 |
| Audit | `src/audit_service` | 事件采集结果、漏斗、问题与诊断工具 |
| Watchdog | `tools/service_watchdog.py` | 健康检查、服务启停、事件 Collector 与 HTTP Scheduler |

旧 `src/strategy_service`、`src/strategy`、`src/strategies`、AI/News、Optimizer 和独立 Simulation 已退役。不得重新引入这些包。Broker Runner 的内置 `sim` adapter 保留，它与独立 Simulation 服务是不同功能。

前端唯一入口为 `frontend/`，采用 React、TypeScript 和 Redux。SPEC 页面、移动监控、账户/订单、行情、风控、报告、日志和 PnL 复盘仍属于本地产品。

## 依赖与通信

- 服务之间通过 REST、Redis 消息与共享 SDK 合同通信，禁止直接导入其他服务的实现。
- 共享协议位于 `packages/ati-shared-sdk` 与 `packages/broker-sdk`；共享 SDK 不得反向导入本地应用代码。
- SPEC 与 Orders/Risk/Market Data 的依赖由客户端和服务发现绑定；Account、Orders、Market Data 通过 Broker Runner 访问 broker。
- `scripts/deploy/check_service_imports.py` 在构建前检查跨服务导入和退役模块引用。更改服务边界或 Docker 打包时运行 `tests/test_service_import_boundaries.py`。

## 配置与依赖

根 `.env.example` 和 `config/*.env.example` 保存默认配置；实际 `.env`、凭据及本地服务配置保持 Git 忽略。通过 `scripts/env/generate_all_envs.sh` 生成当前服务环境文件。

后端使用 Python 3.11，依赖定义在 `requirements.txt`。前端依赖在 `frontend/package.json` 和 lockfile。训练依赖、旧模型环境和旧服务生成器不属于本地运行时。

服务发现必须忽略退役服务，即使旧配置或 Redis 注册项仍存在。日志、缓存和数据目录由应用或安装器建立。

## 实时数据与调度

账户、订单、行情、SPEC、Screeners、通知和服务状态以初始 REST 快照配合 WebSocket 更新。断线重连或版本缺口触发快照恢复，不增加定时 HTTP 轮询。

日志历史查询使用 `/system/logs`；实时日志使用 `/system/logs/events` 的 SSE 连接，页面或弹窗关闭后中止连接。SPEC LLM 报告评估完成后发布 `strategy_spec.reports`，前端按事件刷新报告。

业务定时任务统一通过 Watchdog 的 HTTP Scheduler 触发。业务服务处理幂等性、开关、校验、审计与执行记录。容器操作集中在 Watchdog，主程序及业务服务通过 HTTP 请求控制操作。

## Broker 与交易边界

活动 broker profile 必须有明确且一致的 adapter/account 身份。配置错误、能力不匹配或连接失败时明确失败，不自动切换到其他 profile。

受控切换由 Backend 持有锁、gate、操作状态与幂等标识，Watchdog 执行必要的服务重启。切换前检查 Orders 与运行中的 SPEC 部署；账户现有资产和持仓不因切换而被修改。失败时仅允许显式回滚到 previous profile，回滚失败保持 gate 供人工恢复。

ProjectX/Topstep、IBKR Paper、Alpaca Paper 与 OKX Demo 的具体约束继续以 Broker Runner runbook 和 public 安装器为准。

## 持久化与清理

MariaDB 保存 broker/profile、账户、订单/成交、交易日志、SPEC package/version/deployment、风险、Watchlist、Audit 与 Screeners 数据。历史订单的策略标识和 `sim_run_id` 仍用于追溯，不据此恢复旧服务。

`data/algo_trader.sql` 与 public 初始化 SQL 只创建当前需要的表。删除初始化定义不等于删除已部署数据库中的历史数据；本次源码清理不执行在线数据迁移或 DROP TABLE。

清理生成缓存、旧日志和退役模块文件时保留当前行情缓存、用户偏好、活动服务状态与交易凭据。安装升级仍保护已有用户自定义文件。

## 验证

```bash
python scripts/deploy/check_service_imports.py
pytest tests/test_service_import_boundaries.py
cd frontend
npm run check
```

后端单元与合同测试应独立于真实 broker 凭据。MariaDB/Redis 集成及 Paper/Demo 验收按对应 runbook 单独运行，不因单元测试通过而自动部署或执行交易。
