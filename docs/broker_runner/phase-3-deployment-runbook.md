# Phase 3 统一 Adapters 仓库部署与运行手册

> 状态：`READY_NOT_DEPLOYED`
> 部署类型：默认关闭兼容部署；无数据库变更；不安装外部 wheel；不切换 provider

## 1. 部署门禁

本手册只覆盖核心 provider 解析代码的默认关闭部署。执行前必须：

- Phase 3 自动验证通过且人工明确批准部署；
- 外部 adapters commit 已推送到固定远程，否则其他机器无法初始化核心 gitlink；
- 记录 Broker open orders、Orders active orders、持仓、运行策略和 deployment；
- 确认 `SERVICE_WATCHDOG_URL` 可用；不得直接通过 Docker CLI/API 启停业务容器；
- 备份当前 Broker Runner 配置，文档和日志不得包含凭据。

远程 push、release、Gateway soak 和 Paper 订单不属于本手册授权范围。

## 2. 修改范围与默认配置

部署只引入 registry provider 解析和文档配置：

```env
BROKER_RUNNER_IBKR_PAPER_PROVIDER="core"
```

必须保持当前 `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED` 与 legacy entrypoint 不变。不得在生产容器临时安装 wheel，不得把 provider 改为 `package`。

## 3. 部署前验证

```bash
conda run -n py311 pytest -q tests/broker_runner
conda run -n py311 pytest -q tests/test_ib_client_*.py tests/test_ib_contract_builder_alignment.py tests/orders
conda run -n py311 python -m compileall -q src/broker_runner adapters/packages/ibkr-paper/src
git diff --check
git submodule status adapters
git -C adapters remote get-url origin
```

必须确认 gitlink 等于已审核的 adapters commit，且远程为 `git@github.com:winglight/algo-trader-broker-adapters`。

## 4. 默认关闭部署

1. 更新核心代码和已可从远程取得的 pinned submodule；
2. 保持 provider=`core`、registry/legacy 配置不变；
3. 通过 `SERVICE_WATCHDOG_URL` 对 Broker Runner 发起 restart action；
4. 验证 `GET /healthz`、`GET /readyz`、`GET /broker/manifest`；registry 已启用的环境再验证 `GET /broker/profiles`；
5. 确认 manifest 仍为原核心 `ibkr_paper`，且 adapter version/capabilities 未漂移；
6. 核对挂单、持仓、账户摘要和连接状态；
7. 检查 `logs/broker_runner`，不得出现 provider、plugin、SDK 或 identity 错误。

本阶段不发送验证订单。

## 5. 外部 package 隔离运行

仅在独立虚拟环境执行：

```bash
python -m venv <clean-venv>
<clean-venv>/bin/pip install <broker-sdk-wheel> <ibkr-paper-wheel>
cd /tmp
<clean-venv>/bin/python -m pip check
```

随后使用 `importlib.metadata` 验证唯一的 `algo_trader.broker_adapters:ibkr_paper` entry point。该进程不得设置核心仓库 `PYTHONPATH`，不得连接 Gateway 或提交订单。

## 6. 回滚

1. 显式恢复 `BROKER_RUNNER_IBKR_PAPER_PROVIDER=core`；
2. 保持/恢复原 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`；
3. 通过 watchdog 重启 Broker Runner；
4. 重新核对 manifest、连接、挂单和持仓；
5. package provider 失败时不得自动回退，必须由人工修改配置并记录操作。

若 pinned adapters commit 尚未推送，停止部署，不得改用其他远程、浮动 branch 或复制目录绕过 gitlink。
