# Phase 4 Alpaca Paper Adapter 验证报告

> 状态：`LOCAL_SCOPE_COMPLETE_RESTRICTED_VALIDATION_PENDING`  
> 验证日期：2026-07-15  
> 核心基线：`alpaca_adapter@0621b1b71`  
> adapters 基线：`main@d0bedef25c792ed948ecc414f30dd618e907fc03`

## 1. 本地交付结果

- 新增独立 distribution `algo-trader-broker-adapter-alpaca-paper==0.1.0`；
- 支持 Alpaca Paper 美股/ETF account、positions、PnL、资产校验、整数股订单、取消、对账和 historical/live stock data；
- 明确拒绝 Futures、Options、crypto、零股、outside-RTH、replace、DOM 和 scanner；
- registry 只允许精确审核的 entry point，package/配置/门禁错误时 fail closed；
- Orders、Legacy Strategy 与 Strategy Spec 增加 Alpaca asset capability gate；
- `/readyz` 按 active adapter 真实连接状态返回 200/503；
- 默认 Docker runtime 不安装 Alpaca，生产 package provider 未激活。

## 2. 自动测试证据

| 验证项 | 结果 | 证据 |
| --- | --- | --- |
| Adapters package + 官方 SDK shape | PASS | 51 passed；`alpaca-py 0.43.5`；无 Alpaca API 调用 |
| Core focused regression | PASS | 89 passed |
| Python compileall | PASS | 核心相关模块与 Alpaca package |
| Root/submodule diff check | PASS | 无 whitespace error |
| Wheel build/checksum | PASS | SDK、IBKR Paper、Alpaca Paper 三个 wheel 均 `OK` |
| Wheel dependency boundary | PASS | 仅声明 Broker SDK、`alpaca-py`、`httpx`；无 `src.*`/IB/FastAPI/Redis/DB 内容 |
| SPDX SBOM | PASS | `/private/tmp/phase4-adapter-artifacts-final/SBOM.spdx.json` |

官方 SDK 检查确认这些 public API 与实现一致：`TradingClient(paper=True)`、`TradingStream(paper=True)`、`StockHistoricalDataClient`、`StockDataStream`、四种 order request、`GetOrdersRequest`、`StockBarsRequest`、`StockSnapshotRequest` 和固定 TimeFrame 映射。

## 3. 扩展回归中的既有失败

额外执行市场数据/账户/策略组合回归，以 `-x` 得到 `89 passed, 1 failed`：

```text
tests/test_market_data_routes.py::test_get_historical_returns_cached_items_without_ib_refresh
expected count=2, actual count=4
```

Phase 4 未修改 Market Data 源码。该失败是测试对“已有缓存时不补拉 IB”的既有行为假设与当前实现不一致，不属于本次 Alpaca 变更。首次非 `-x` 运行还观察到第二个 Market Data 失败并因测试进程未退出而人工中止；未把该次运行记作通过。后续应以独立任务确认当前 Market Data 预期。

另一次补充 Server Orders route 回归得到 `21 passed, 2 failed`，两个失败均因为测试 app 未配置现在强制要求的 `REDIS_URL`，在 license 初始化阶段失败，尚未进入订单 route 逻辑；该环境失败不记作 Phase 4 PASS。

## 4. 本地构建工件

候选目录 `/private/tmp/phase4-adapter-artifacts-final` 包含三个 wheel、`SHA256SUMS` 和 `SBOM.spdx.json`。文件未提交、上传或发布。Docker `alpaca-paper` target 需要匹配目标 Linux/Python 平台且经审核的完整 wheelhouse；本轮未构建或激活该 target，避免把 macOS 依赖工件用于生产镜像。

## 5. 未执行且需要单独批准

| 项目 | 状态 |
| --- | --- |
| adapters 远程 push | `NOT_EXECUTED_REQUIRES_APPROVAL` |
| package/tag/release 发布 | `NOT_EXECUTED_REQUIRES_APPROVAL` |
| 真实 credential/account/assets probe | `NOT_EXECUTED_REQUIRES_APPROVAL` |
| 行情 shadow | `NOT_EXECUTED_REQUIRES_APPROVAL` |
| Paper 下单/取消/成交 | `NOT_EXECUTED_REQUIRES_APPROVAL` |
| 完整交易日 soak | `NOT_EXECUTED_REQUIRES_APPROVAL` |
| 生产 package provider 激活 | `NOT_EXECUTED_REQUIRES_APPROVAL` |

本报告只证明获批的本地开发与离线验证范围，不宣称在线交易闭环或生产就绪。建议下一审核点先做代码审查和 Phase 4 本地验收；之后按只读 probe → 行情 shadow → 受限 Paper 订单 → 完整交易日 soak → 生产激活逐项申请权限。
