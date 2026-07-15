# Phase 4 Alpaca Paper Adapter 构建、部署与运行手册

> 状态：`LOCAL_VALIDATION_ONLY`  
> 日期：2026-07-15  
> 适用范围：Phase 4 本地构建、默认关闭验证，以及取得独立批准后的分级在线验证

## 1. 权限边界

当前只批准本地源码开发、自动测试、wheel/SBOM 构建和默认关闭集成。以下动作仍需分别取得人工批准：adapters 远程推送、package/release 发布、真实 Alpaca credential probe、行情 shadow、Paper 订单、完整交易日 soak、生产 package provider 激活。

本手册中的“需批准”命令只是审核后的执行说明，不构成授权。任何阶段失败都必须停止，不得切换到 Sim/IB、IEX/SIP 或其他订单类型继续尝试。

## 2. 无凭据自动验证

### 2.1 Package tests

从项目根目录执行：

```bash
PYTHONPATH="$PWD/packages/broker-sdk/src:$PWD/adapters/packages/ibkr-paper/src:$PWD/adapters/packages/alpaca-paper/src" \
  conda run --no-capture-output -n py311 python -m pytest -q \
  -c adapters/pyproject.toml \
  adapters/packages/ibkr-paper/tests adapters/packages/alpaca-paper/tests
```

官方 SDK API 形状测试需要在临时环境安装精确版本 `alpaca-py==0.43.5`。该测试只构造 request model，不创建客户端、不发送 Alpaca API 请求；未安装 SDK 时测试明确 `SKIPPED`，不能把 skip 记作兼容性通过。

### 2.2 Core focused regression

```bash
conda run --no-capture-output -n py311 python -m pytest -q \
  tests/broker_runner \
  tests/orders/test_submit_order_idempotency.py \
  tests/test_strategy_runner_startup.py \
  tests/strategy_spec_service/test_broker_asset_capability.py
```

重点检查：package 缺失不 fallback；门禁关闭不能激活 Alpaca；Futures/Options 在持久化或策略启动前被拒绝；submit timeout unknown 禁止重发；disconnected adapter 的 `/readyz` 返回 503。

### 2.3 Wheel、checksum 与 SBOM

```bash
./scripts/adapters/build_alpaca_paper_artifacts.sh /private/tmp/phase4-adapter-artifacts
cd /private/tmp/phase4-adapter-artifacts
shasum -a 256 -c SHA256SUMS
```

预期生成 Broker SDK、IBKR Paper、Alpaca Paper 三个 wheel，以及 `SHA256SUMS`、`SBOM.spdx.json`。这些是本地候选工件，不得上传或发布。

## 3. 默认关闭部署验证

默认部署必须保持：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false
BROKER_RUNNER_IBKR_PAPER_PROVIDER=core
BROKER_ASSET_CAPABILITY_GATE_ENABLED=false
```

不得把 Alpaca secret 写入 `.env.example`、Compose 文件、命令历史或文档。默认 `runtime` Docker target 不安装 Alpaca package；`alpaca-paper` target 仅供取得生产 package provider 激活批准后的候选镜像验证。

无需重启即可完成静态/自动验证。若后续确需重启现有容器，必须先完成订单、持仓、策略和 deployment 预检并建立维护租约，然后通过 `SERVICE_WATCHDOG_URL` HTTP action 委托 watchdog；禁止直接使用 Docker CLI 启停业务容器。

启动后检查：

```bash
curl -sS http://127.0.0.1:8115/healthz
curl -sS http://127.0.0.1:8115/readyz
curl -sS http://127.0.0.1:8115/broker/manifest
curl -sS http://127.0.0.1:8115/broker/capabilities
curl -sS http://127.0.0.1:8115/broker/profiles
```

`healthz=200` 只代表进程存活；`readyz=200` 才代表 active adapter 已连接。默认验证中 manifest 不得变成 `alpaca_paper`。

## 4. 需独立批准：只读 credential probe

仅在取得批准后执行。使用非回显输入或部署 secret store，禁止把值放入命令参数：

```bash
read -r -p "Alpaca API key id: " BROKER_RUNNER_ALPACA_API_KEY_ID
read -r -s -p "Alpaca secret key: " BROKER_RUNNER_ALPACA_SECRET_KEY
export BROKER_RUNNER_ALPACA_API_KEY_ID BROKER_RUNNER_ALPACA_SECRET_KEY
export BROKER_RUNNER_ALPACA_DATA_FEED=iex
export BROKER_ASSET_CAPABILITY_GATE_ENABLED=true
```

还必须显式启用 registry、安装 checksum 已验证的 package，并选择 `alpaca_paper`。先验证 ready、manifest、capabilities、account、positions 和 asset qualification；不得调用 submit/cancel。失败后停止并撤销临时凭据，不得改用另一 feed 或 adapter。

## 5. 需独立批准：行情 shadow

只有第 4 节通过后才能申请执行：人工确认 feed entitlement；使用审核指定的股票/ETF 与 timeframe；验证历史、trade、quote、bar 的 symbol/timeframe/UTC；监控队列、断线和 reconcile；不调用订单 API，不在 SIP/IEX 间 fallback。完整交易日行情 soak 是另一项权限。

## 6. 需独立批准：Paper 订单与 soak

Paper 订单批准必须明确标的、方向、整数股数、订单类型、TIF、时段和最大订单数量。执行前确认 active manifest、ready、资产资格、已持久化且不超过 48 字符的 client order ID，以及 unsupported 能力均被拒绝。

出现 `broker_order_outcome_unknown` 时不得重发；先按 client order ID 只读查询并人工对账。完整交易日 soak 需另行批准，并输出脱敏 request ID、订单/成交/持仓差异和连接时间线。

## 7. 凭据撤销与回滚

1. 在 Alpaca 控制台撤销或轮换 Paper API key；
2. 清除 shell 与 secret store 的临时值；
3. 恢复默认关闭配置和 core provider；
4. 通过 watchdog action 重启 Broker Runner；
5. 验证 ready、manifest、active profile 和 deployment heartbeat；
6. 保留脱敏审计，禁止保存 key/secret 原文。

本阶段没有数据库 schema 变更，不需要迁移或回滚 SQL。
