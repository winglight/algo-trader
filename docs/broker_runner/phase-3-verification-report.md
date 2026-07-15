# Phase 3 统一 Adapters 仓库验证报告

> 状态：`DEPLOYED_AWAITING_ACCEPTANCE`
> 验证日期：2026-07-15
> 核心基线：`ca87cc8e154687cd58f864be314072c61a350d10`
> adapters commit：`d0bedef25c792ed948ecc414f30dd618e907fc03`
> 部署状态：默认关闭部署已执行并验证；核心行为仍为 provider=`core`

## 1. 结论

Phase 3 本地开发范围完成：统一 adapters 仓库已作为根目录 submodule 登记，IBKR Paper 已形成不导入核心 `src.*` 的独立 package，Alpaca 只保留不可执行目录，核心 registry 增加显式 `core|package` provider 且默认 core、无 fallback。

adapters commit 已由人工推送，远程 `main`、核心 gitlink 与本地 submodule 完全一致。默认关闭部署已通过 watchdog 执行，运行环境继续使用核心 `ibkr_paper` entrypoint；未执行 package/release 发布、Gateway soak、package provider 切换或 Paper 下单。

## 2. 已完成范围

- 根目录 `.gitmodules` 新增固定 `adapters/` submodule；
- 外部 workspace 包含许可证、贡献/安全规范、adapter 模板和 source map；
- `packages/ibkr-paper` 提供 distribution `algo-trader-broker-adapter-ibkr-paper==0.1.0`；
- entry point 为 `algo_trader.broker_adapters:ibkr_paper`，协议 `1.0`；
- package 只声明 Broker SDK `>=1,<2` 与 `ib_async>=2.0.1,<3`；
- `packages/alpaca-paper` 仅有 README，无 pyproject、import package 或 entry point；
- registry 只有显式 `BROKER_RUNNER_IBKR_PAPER_PROVIDER=package` 才选择外部实现；
- package 缺失或 provider 非法时 fail closed；
- 增加 wheel/checksum/SPDX SBOM 构建脚本和新旧实现 parity tests。

## 3. 自动化证据

### 3.1 独立 package、registry 与 parity

```bash
conda run -n py311 env \
  PYTHONPATH=packages/broker-sdk/src:adapters/packages/ibkr-paper/src \
  pytest -q adapters/packages/ibkr-paper/tests \
  tests/broker_runner/test_profile_registry.py \
  tests/broker_runner/test_ibkr_package_parity.py \
  tests/broker_runner/test_ibkr_paper_adapter.py \
  tests/broker_runner/test_contract_baseline.py
```

结果：`45 passed in 7.54s`。

最终完整 Broker Runner suite：`57 passed in 27.72s`。

### 3.2 IB/Orders 回归

IB client、contract builder 与 Orders focused suite：`195 passed in 6.09s`。

覆盖账户 PnL、client ID 选择、历史行情 timeout/stream、订单提交确认、contract builder 与 Orders 全套测试。

### 3.3 wheel 与 clean venv

两次设置固定 `SOURCE_DATE_EPOCH` 构建得到相同 SHA-256：

```text
17ed1dc242dc0e533c0d1921dfd75998943762c9753f1e2c3520e10a3a0d3abc  algo_trader_broker_adapter_ibkr_paper-0.1.0-py3-none-any.whl
2574773fec7e1ebb6643ecdd719383d3017952629c83b1077258c049b47e4836  algo_trader_broker_sdk-1.0.0-py3-none-any.whl
```

真正无 system-site-packages 的 clean venv 安装 Broker SDK、adapter 与解析出的 `ib_async==2.1.0` 依赖后：

- `pip check`：`No broken requirements found`；
- 从 `/tmp` 且无核心仓库路径时，entry point 唯一且可加载；
- manifest identity=`ibkr_paper`、protocol=`1.0`；
- SPDX 2.3 SBOM 与 SHA256SUMS 成功生成。

### 3.4 静态验证

- package `src` import guard：无 `from src`/`import src`；
- Python compileall：通过；
- credential assignment pattern scan：无命中；
- adapters 与核心修改 `git diff --check`：通过。

## 4. 未执行项与门禁

| 项目 | 状态 | 原因/后续门禁 |
| --- | --- | --- |
| adapters 远程 push | 已由人工执行 | 远程 `main` 已验证为 pinned commit |
| package/release 发布 | 未执行 | 用户要求单独批准 |
| Gateway read-only soak | 未执行 | 需要单独批准和独占 client ID |
| Paper 验证订单 | 未执行 | 用户要求单独批准 |
| 默认关闭运行部署 | 已执行并验证 | watchdog 重启成功，核心 provider/交易状态无漂移 |
| provider=`package` 生产切换 | 未执行 | 不属于 Phase 3 默认部署 |

## 5. 验收建议

Phase 3 的源码、远程 gitlink、自动验证和默认关闭部署均已完成，可以进入最终人工验收。package/release、Gateway soak、package provider 切换和 Paper 下单仍保留为后续独立门禁；未验收前不得开始 Phase 4。

## 6. 默认关闭部署证据

- 部署前：Broker open orders=0、Orders active orders=0、MNQ position=0；
- watchdog restart：HTTP 200、`succeeded=true`、duration `10377.931 ms`；
- 部署后：Broker Runner ready 且 connected，manifest 仍为核心 `src.broker_adapters.ibkr_paper:create_adapter`；
- manifest identity=`ibkr_paper`、adapter version=`0.1.0`、protocol=`1.0`，capabilities 无变化；
- 部署后 Broker open orders=0、Orders active orders=0、MNQ position=0；
- 主 API `broker_adapter.status=active`，service discovery 中 Broker Runner/Orders/Account/Market Data/Strategy 均为 online；
- watchdog 后续状态：HTTP 200、failures=0；重启窗口未出现新增 warning/error/critical；
- 运行中的 SPEC deployment 8 在 `2026-07-15T11:15:00Z` 更新 heartbeat 和 `MNQ|bar_5m` processed timestamp，确认策略持续运行。
