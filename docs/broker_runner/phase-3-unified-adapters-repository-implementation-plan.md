# Phase 3 统一 Adapters 仓库与 IBKR Paper 渐进迁移最终实施方案

> 状态：`DEPLOYED_AWAITING_ACCEPTANCE`
> 方案日期：2026-07-15
> 核心仓库基线：`alpaca_adapter@ca87cc8e154687cd58f864be314072c61a350d10`
> Adapter submodule 路径：`/Users/chenyu/work/opensource/algo-trader/adapters`
> Adapter 远程仓库：`git@github.com:winglight/algo-trader-broker-adapters`
> 预计开发时间：8–12 个工作日
> 部署风险：中；全部新增路径默认关闭，生产仍使用核心内 IBKR Paper

## 1. 审核门禁与前置条件

Phase 0、Phase 1、Phase 2 已验收。用户已确认当前 `alpaca_adapter` 分支没有问题，因此 Phase 3 以当前可见代码和已提交的 Phase 2 registry 为基线，不切回缺少 Phase 1/2 变更的 `main`。

本文件是 Phase 3 开发前的强制设计/修改方案。开始开发前必须满足：

1. 人工明确批准本文第 16 节的 10 项审核结论；
2. 人工确认允许在核心仓库 `adapters/` 路径添加 Git submodule，远程固定为 `git@github.com:winglight/algo-trader-broker-adapters`；
3. 人工确认新仓库使用 Apache-2.0 许可证；
4. Phase 3 批准只授权本地源码、测试、构建和默认关闭集成，不自动授权创建远程公开仓库、推送代码、发布 PyPI/GitHub Release 或发送真实 Paper 订单；这些外部动作分别设置独立门禁。

当前工作区已有 Studio、frontend 子模块等与本阶段无关的用户修改。开发时必须保留并绕开这些修改，不纳入 Phase 3 commit。

## 2. 阶段目标

建立可独立开源、可独立构建、可持续增加 broker adapter 的统一仓库，并将现有 IBKR Paper 实现复制、解耦为第一个独立 package。

本阶段完成后应具备：

- 核心仓库 `adapters/` submodule 中的独立 `algo-trader-broker-adapters` 仓库和稳定目录规范；
- 可独立构建的 `algo-trader-broker-adapter-ibkr-paper` wheel；
- package 只依赖公开 Broker SDK、`ib_async` 和通用 Python 依赖，不导入核心仓库 `src.*`；
- 核心内旧 IBKR 实现和外部 package 实现可并存，默认明确选择核心实现；
- 新旧实现共享 `adapter_id=ibkr_paper`，但 provider 选择显式、可诊断、无自动 fallback；
- manifest、订单、成交、账户、持仓、行情和异常语义有自动 parity 证据；
- 为后续 Alpaca package 固化模板和仓库规则，但不实现 Alpaca 业务逻辑。

## 3. 当前代码基线与迁移边界

### 3.1 当前可复用基础

- Broker SDK 位于 `packages/broker-sdk`，distribution 为 `algo-trader-broker-sdk==1.0.0`，protocol 为 `1.0`；
- 标准 plugin group 已冻结为 `algo_trader.broker_adapters`；
- `src/broker_adapters/ibkr_paper/adapter.py` 已实现 vendor-neutral adapter facade；
- `src/ib/client.py`、`orders.py`、`supervisor.py` 等承载实际 IB 行为；
- Phase 2 registry 支持 package entry point discovery，但当前将同名 built-in/package 视为 duplicate；
- 默认 registry mode 关闭，生产 active adapter 仍是核心内 `ibkr_paper`。

### 3.2 当前耦合

独立迁移不能只复制 `adapter.py`。当前 IB 路径约包含：

```text
src/broker_adapters/ibkr_paper/adapter.py   667 lines
src/ib/client.py                           4886 lines
src/ib/orders.py                            465 lines
src/ib/supervisor.py                        149 lines
src/ib/market_data.py                       120 lines
packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/contract_builder.py       895 lines
packages/ati-shared-sdk/src/ati_shared_sdk/common/ib_gateway.py                    settings
```

其中存在以下核心依赖：

- adapter/client 导入 `ati_shared_sdk.common.*` DTO、errors、TradeUpdate 和 settings；
- adapter 延迟导入 `src.ib.*`；
- contract builder 位于核心 common，但实际是 IB 专属实现并直接依赖 `ib_async`；
- Broker Runner application 仍直接导入 `src.ib.exceptions`；
- 数据回填脚本和若干测试仍直接使用 `src.ib`。

Phase 3 采用 additive copy + import decoupling，不移动或删除这些核心文件。核心脚本继续使用旧 `src.ib`，避免一次性扩大迁移面。

## 4. 明确不在本阶段实施的内容

- 不实现 Alpaca API、凭据、订单、行情或 WebSocket；
- 不修改 Orders、order_fills 或其他数据库 schema；
- 不实现运行时 adapter 切换 API、顶部 UI selector 或安装脚本；
- 不删除、重命名或改为 re-export 核心 `src/ib` 与 `src/broker_adapters/ibkr_paper`；
- 不自动把已安装外部 wheel 设为 active；
- 不同时运行两个 IB client 连接同一 Paper 账户做交易；
- 不在 parity test 中访问真实 IB Gateway；
- 不通过放宽断言、吞异常、fallback 到核心实现来获得 parity；
- 不在未单独批准前创建远程公开仓库、发布 package 或发送 Paper 订单。

## 5. 仓库与 package 设计

### 5.1 两仓边界

```text
algo-trader/                         # 核心平台
  .gitmodules                       # adapters submodule 固定远程地址
  adapters/                         # algo-trader-broker-adapters submodule
    packages/ibkr-paper/            # 第一项可安装 adapter
    packages/alpaca-paper/          # 仅预留说明，无 entry point
    templates/adapter-package/      # 不可安装模板
    tests/contract/
    tests/parity/
    docs/
    scripts/
    .github/workflows/
  packages/broker-sdk/               # vendor-neutral contract source
  src/broker_runner/                 # plugin host/profile registry
  src/broker_adapters/ibkr_paper/    # legacy/core provider，继续保留
```

`adapters/` 虽位于核心工作树内，但仍是拥有独立 Git 历史、CI、release 和权限边界的 submodule。核心运行代码不得通过 `from adapters...`、相对路径或临时 `PYTHONPATH` import submodule 源码；两者只通过已安装 wheel、Broker SDK protocol、Python entry point 和 JSON-compatible DTO 通信。

`.gitmodules` 新增：

```ini
[submodule "adapters"]
    path = adapters
    url = git@github.com:winglight/algo-trader-broker-adapters
```

核心仓库 commit 只记录已审核的 adapters commit pointer。不得让 submodule 跟踪浮动 branch，也不得在构建时自动拉取远端最新 commit。

### 5.2 IBKR package identity

```text
distribution: algo-trader-broker-adapter-ibkr-paper
import:       algo_trader_broker_adapter_ibkr_paper
entry point:  ibkr_paper = algo_trader_broker_adapter_ibkr_paper:create_adapter
adapter_id:   ibkr_paper
version:      0.1.0（首个迁移候选）
protocol:     1.0
python:       >=3.11
```

依赖范围：

```text
algo-trader-broker-sdk >=1.0,<2.0
ib_async >=2.0.1,<3.0
```

不得依赖 `algo-trader` distribution、核心源码路径、Alpaca SDK、FastAPI、数据库或 Redis。

### 5.3 外部 package 内部结构

```text
packages/ibkr-paper/
  pyproject.toml
  README.md
  CHANGELOG.md
  src/algo_trader_broker_adapter_ibkr_paper/
    __init__.py
    adapter.py
    client.py
    settings.py
    supervisor.py
    orders.py
    contract_builder.py
    market_data.py
    exceptions.py
    py.typed
  tests/
    test_adapter_contract.py
    test_client_*.py
    test_contract_builder.py
    test_orders.py
```

`exceptions.py` 中的 adapter-facing 异常必须继承 Broker SDK 的通用 errors；底层 `ib_async` 异常只在 package 内部存在并在 adapter 边界映射。

### 5.4 Alpaca 与模板目录

Phase 3 的 `packages/alpaca-paper/` 只有 README/范围说明，不包含 `pyproject.toml`、可导入 package 或 entry point，避免 registry 把未实现 adapter 识别为 installed。

`templates/adapter-package/` 使用 `.template`/占位文件，不参与 workspace package discovery，也不能产生可安装 wheel。

## 6. 双实现选择与无 fallback 规则

### 6.1 同一 identity、显式 provider

新旧实现必须继续使用相同业务 identity：

```text
profile_id = adapter_id = ibkr_paper
```

不能用 `ibkr_paper_v2` 绕过冲突，否则 Orders identity、审计与后续切换都会被人为分裂。

为解决 Phase 2 的同名 built-in/package 冲突，registry 增加显式 provider 配置：

```env
BROKER_RUNNER_IBKR_PAPER_PROVIDER=core   # 默认值
```

合法值只有：

- `core`：加载现有 built-in descriptor；即使外部 wheel 已安装，也不加载 package；
- `package`：必须发现唯一同名 entry point，并加载外部 package；package 缺失、重复、manifest 不匹配或 SDK 不兼容时启动失败。

禁止 `auto`、`prefer-package`、自动 fallback 或按安装状态猜测 provider。

### 6.2 Legacy 模式

Phase 3 默认部署仍保持：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false
BROKER_RUNNER_ADAPTER_ENTRYPOINT=src.broker_adapters.ibkr_paper:create_adapter
```

legacy 模式不读取 provider 变量，因此现有生产行为不变。隔离验证外部 package 时可在专用测试进程显式指定外部 entrypoint；不修改生产 `.env`。

### 6.3 API 投影

`GET /broker/profiles` 不返回 Python entrypoint 或安装路径。可新增非敏感字段：

```text
provider: core | package
package_version: string | null
```

若认为暴露 provider 不必要，也可只写结构化日志；最终实现前冻结 API schema，不能把 entrypoint 暴露给 UI。

## 7. IBKR 源码迁移策略

### 7.1 复制顺序

1. 复制纯数据结构和 settings；
2. 复制 order request/native mapping；
3. 复制 contract builder；
4. 复制 client 与 supervisor；
5. 复制 adapter facade；
6. 将全部 `src.*` imports 改为 package-relative 或 Broker SDK imports；
7. 逐模块迁移原有 focused tests；
8. 最后接入 package entry point。

每一步保持小 commit，禁止在复制同时大规模重写 client。仅允许为解耦 import、公开 contract 和 package namespace 做必要修改。

### 7.2 共享代码处理

- Broker DTO、manifest、capabilities、serialization、contract test kit：直接依赖 Broker SDK；
- IB settings、client、native orders、contract builder、market-data native helpers：复制到 IB package；
- 日志：使用标准 `logging`，不依赖核心 `ati_shared_sdk.app_logging`；
- Redis/database/service discovery：不得进入 adapter package；
- 核心数据回填脚本：Phase 3 继续使用旧 `src.ib`，不改为外部 package。

### 7.3 漂移控制

新增 `docs/source-map.md`，记录每个外部模块对应的核心来源 commit/path。双实现观察期内修复 IB bug 时必须：

1. 判断是否影响两份实现；
2. 同时增加共享 golden/parity fixture；
3. 分别修复并运行 parity；
4. 在 verification report 记录差异。

不得依赖长期手工“记得同步”；parity CI 是观察期的强制门禁。

## 8. Parity 设计

### 8.1 分层验证

Parity 分为四层：

1. **Manifest/capability parity**：除 `entrypoint` 和允许独立演进的 package build metadata 外完全一致；
2. **Adapter contract parity**：对相同 fake client 输入，账户、持仓、订单、取消、reconcile、事件和行情 DTO 一致；
3. **Native client characterization**：迁移现有 IB client、cancel、execution/commission、stream、client-id、timeout tests；
4. **隔离进程 parity**：核心 provider 与 package provider 分别在新 Python 进程运行同一 JSON fixture，比较规范化输出，避免 import cache 造成假通过。

### 8.2 必须覆盖的关键行为

- 初始空/Inactive ack 映射为 `PendingSubmit`；
- 数字 native order ID 保持字符串 adapter identity；
- `position_effect` 到 IB `openClose` 映射；
- 单笔精确 cancel 不影响其他挂单；
- executions、completed orders、commission 与 replay 标记；
- account summary/PnL/positions；
- stock/future order mapping；
- contract qualification、期货 expiry/local symbol；
- historical bars/ticks、realtime/tick-by-tick streams；
- reconnect、timeout、client ID fallback；
- options/DOM capability 显式拒绝；
- secret 不进入异常、日志和 manifest。

### 8.3 允许差异

允许差异必须列入单独 allowlist，首版只允许：

- manifest `entrypoint`；
- distribution/build version 元数据；
- logger namespace；
- source file/module path。

订单状态、error code、event source、capabilities、DTO 字段和值不允许加入宽泛忽略列表。

## 9. 修改范围与文件计划

### 9.1 新外部仓库

在 `adapters/` submodule 中新增第 5 节目录、package 源码、tests、README、Apache-2.0 LICENSE、NOTICE、CI/release workflow、SBOM/checksum scripts。

### 9.2 核心仓库修改

预计修改：

```text
.gitmodules
adapters（gitlink/pinned commit）
src/broker_runner/profile_models.py
src/broker_runner/profile_registry.py
src/broker_runner/profile_settings.py
src/broker_runner/application.py
packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/errors.py（仅在 SDK/common 异常边界确有缺口时）
config/broker_runner_service.env.example
tests/broker_runner/test_profile_registry.py
tests/broker_runner/test_profile_settings.py
tests/broker_runner/test_profile_api.py
tests/broker_runner/test_ibkr_paper_adapter.py
tests/broker_runner/parity/*
docker/Dockerfile.base（只增加可选、锁定 wheel 安装机制时）
docs/broker_runner/*
docs/specification.md
```

`src/ib/**` 和核心 `src/broker_adapters/ibkr_paper/**` 默认只读。若 parity 暴露真实共享 bug，可按用户“发现 bug 即修改”的授权修复，但必须记录为实施偏差并同时覆盖外部实现。

### 9.3 禁止触碰

- Orders/MariaDB schema；
- Strategy/Risk/Account 业务路径；
- 主前端切换 UI；
- Public 安装器；
- 当前无关的 Studio/frontend 用户修改。

## 10. 开发步骤与并行流程

### Step 3.0：基线与仓库创建（串行）

- 记录核心 commit、dirty files、Python/SDK/ib_async 版本；
- 使用固定远程 `git@github.com:winglight/algo-trader-broker-adapters` 在 `adapters/` 添加 submodule；若远程不存在、无权限、默认分支异常或仓库非预期为空/非空，立即停止，不创建替代本地仓库；
- 固定 adapters commit pointer，不配置浮动 branch；
- 写 LICENSE/NOTICE、README、CONTRIBUTING、SECURITY；
- 冻结 package identity、entry point 和目录结构；
- 输出首份 source map。

### Step 3.1：仓库骨架与 contract（可并行）

模型冻结后可并行：

- 流程 A：workspace、package build、lint/test、SBOM/checksum scripts；
- 流程 B：adapter template、adding-an-adapter 文档、Alpaca reserved README；
- 流程 C：核心 provider schema、duplicate resolution 和 fail-closed tests。

三路不得修改 IB 业务实现。

### Step 3.2：IB package 机械迁移（串行为主）

- 按 settings → DTO/native orders → contract builder → client/supervisor → adapter 顺序迁移；
- 每个模块先迁 test 再迁下一模块；
- 清除全部 `src.*` imports；
- 构建 wheel 并在未安装核心源码的 clean venv 中运行 tests。

client/contract-builder 体量大且相互依赖，不安排多人同时修改同一文件。

### Step 3.3：Parity harness 与 core package provider（可并行）

在外部 adapter contract 稳定后：

- 流程 A：golden/parity runner 与隔离进程比较；
- 流程 B：核心 registry provider 选择、API/日志投影；
- 流程 C：依赖树、secret scan、wheel metadata、SBOM 测试。

合并后执行统一回归；任何 parity 差异必须先解释和审核，不能直接扩大 allowlist。

### Step 3.4：默认关闭集成与隔离 soak（串行）

- 核心默认仍使用 `provider=core`/legacy entrypoint；
- 外部 wheel 只安装到 clean venv 或专用测试环境；
- 先执行无 Gateway 的 contract soak；
- 若人工另行批准，再用专用 IB Paper 环境执行 read-only connectivity soak；
- 发送 Paper 订单、切换生产 entrypoint、创建远程仓库和发布 release 均需各自显式批准。

### Step 3.5：验证报告与阶段验收（串行）

- 输出 `phase-3-verification-report.md`；
- 记录两个仓库 commit、wheel hash、SBOM、parity 结果和未解决差异；
- 核心默认关闭部署后验证当前 IBKR Paper 行为不变；
- 等待人工验收，未验收不进入 Phase 4。

## 11. 验证方法

### 11.1 外部仓库

至少执行：

```bash
python -m build packages/ibkr-paper
python -m venv <clean-venv>
pip install algo-trader-broker-sdk-1.0.0.whl
pip install algo_trader_broker_adapter_ibkr_paper-0.1.0-py3-none-any.whl
pytest packages/ibkr-paper/tests tests/contract tests/parity
```

clean venv 不设置核心仓库 `PYTHONPATH`。测试中加入 import guard，发现 `src.*` import 立即失败。

核心 CI checkout 必须显式初始化 `adapters` submodule，并验证：

```text
git submodule status adapters
git -C adapters rev-parse HEAD == core gitlink
git -C adapters remote get-url origin == git@github.com:winglight/algo-trader-broker-adapters
```

CI 不执行 `git submodule update --remote`。

### 11.2 核心仓库

至少执行：

```text
tests/broker_runner/
tests/test_ib_client_*.py
tests/test_ib_future_order_request.py
tests/test_ib_contract_builder_alignment.py
tests/orders/
tests/test_server_routes_system_notifications.py
Python compileall
git diff --check
```

核心测试矩阵：

| 场景 | 期望 |
| --- | --- |
| provider 缺失 | 明确使用 core |
| provider=core，wheel 未安装 | 核心 IB 可加载 |
| provider=core，wheel 已安装 | 仍只加载核心 IB |
| provider=package，wheel 已安装 | 只加载外部 IB |
| provider=package，wheel 缺失 | 启动失败，无 fallback |
| provider 非法 | 配置失败 |
| 同名 package entry point 重复 | 启动失败 |
| package manifest ID/protocol 不匹配 | 启动失败 |
| legacy mode | 完全保持当前 entrypoint 行为 |

### 11.3 依赖与供应链

- wheel `METADATA` 不含核心源码依赖和 Alpaca SDK；
- `pip check` 通过；
- 生成 CycloneDX/SPDX SBOM；
- wheel、sdist、SBOM 生成 SHA-256；
- 连续两次构建比较可复现性；若 zip timestamp 导致 byte hash 不同，记录并固定 `SOURCE_DATE_EPOCH`；
- secret scan 覆盖源码、fixture、日志 golden 和 artifacts；
- package entry point 可由 `importlib.metadata` 正确发现。

## 12. 安全、许可证与版本策略

### 12.1 许可证

建议新仓库采用 Apache-2.0，与 Broker SDK 声明一致，并包含 LICENSE、NOTICE 和第三方依赖清单。迁移前检查所有复制文件均为本项目自有代码；不得复制 IB 官方闭源组件或凭据。

### 12.2 Secrets

- fixture 中账户号、host、order ID 使用假值；
- 日志 golden 不包含 API secret/password/token/authorization；
- README 只写环境变量名，不写真实值；
- 外部 package 不读取 `.env` 文件，只接收 Runner 传入的脱敏 settings mapping。

### 12.3 版本

- Broker SDK：`1.x` 兼容 protocol `1.x`；
- IB adapter：独立 SemVer；迁移候选从 `0.1.0` 开始；
- breaking SDK/protocol 变更必须升级 major；
- 每个 release artifact 锁定 commit、version、checksum 和 SBOM；
- 核心镜像不得使用未固定版本、branch URL 或浮动 `latest`。

## 13. 部署与运行说明

Phase 3 新增 `phase-3-deployment-runbook.md`，至少包含：

### 13.1 默认关闭部署

1. 确认 Broker open orders、Orders active orders、持仓和运行策略；
2. 部署核心 provider 解析代码，但保持 registry flag/legacy entrypoint 不变；
3. 通过 service-watchdog 重启 Broker Runner；
4. 验证 `/healthz`、`/readyz`、`/broker/manifest`、`/broker/profiles`；
5. 确认 manifest 仍为核心 `ibkr_paper`，open orders/positions 无漂移；
6. 不在生产容器临时 `pip install` wheel。

### 13.2 外部 package 本地运行

- 在独立 clean venv 安装 SDK wheel 和 adapter wheel；
- 使用假 client 运行 contract/parity；
- read-only Gateway soak 使用单独 client ID 和专用配置；
- 日志写入外部仓库测试输出或核心 `logs/broker_runner` 的明确子目录；
- 不通过 Docker CLI/API 启停现有业务容器。

### 13.3 可选镜像集成

若人工批准把 wheel 放入镜像：

- Docker build context 使用已验证的本地 artifact/checksum；
- Dockerfile 固定 wheel 文件名和 SHA-256；
- 安装 wheel 不改变 provider；
- 镜像验证后仍通过 watchdog 委托业务容器重启。

## 14. 回滚与失败处理

### 14.1 核心回滚

1. 保持/恢复 `BROKER_RUNNER_IBKR_PAPER_PROVIDER=core`；
2. 保持 legacy `BROKER_RUNNER_ADAPTER_ENTRYPOINT`；
3. 通过 watchdog 重启 Broker Runner；
4. 核对 manifest、连接、挂单和持仓；
5. package provider 失败时禁止自动 fallback，必须由人工显式修改配置回 core。

### 14.2 外部仓库回滚

- wheel 发布前直接停止候选，不改核心运行环境；
- adapters commit 必须先在独立仓库形成可审核 commit，核心仓库随后单独更新 gitlink；任一侧失败都不能提交半完成 pointer；
- 已构建 artifact 不覆盖同版本文件，修复必须升 patch version；
- 已公开 release 不删除或替换 artifact，只标记 deprecated/yanked 并发布修复版；
- parity 未通过时不得进入 Gateway soak。

### 14.3 双实现观察期

核心旧 IB 至少保留到：

1. 外部 package contract/parity 全通过；
2. 独立 wheel 已发布并校验；
3. read-only 与 Paper order soak 分别验收；
4. Phase 4/5 的 package provider 与切换链路通过；
5. 另有独立人工方案批准删除。

Phase 3 不满足删除条件，也不包含删除动作。

## 15. 阶段完成/退出条件

- `adapters/` submodule、固定远程、pinned gitlink、许可证、贡献/安全/发布文档完成；
- IB package 无任何 `src.*` import；
- wheel/sdist 可在 clean venv 安装并通过 SDK contract tests；
- package 依赖树不含核心、Alpaca、数据库、Redis、FastAPI；
- 新旧 IB manifest/capability/订单/事件/行情/error parity 通过，允许差异有精确清单；
- provider=core/package 选择严格、默认 core、无自动 fallback；
- 默认关闭核心部署保持当前 IBKR Paper 行为；
- wheel、SBOM 和 checksum 可复现并归档；
- 外部发布或 Paper soak 若未获批准，可作为明确的后续人工 gate，但不能伪报已完成；
- `phase-3-verification-report.md`、部署/运行文档和 `docs/specification.md` 更新；
- 人工验收 Phase 3 后才可生成 Phase 4 最终实施方案。

## 16. 本阶段人工审核结论

批准 Phase 3 开发前，需要同时确认以下 10 项：

1. 确认核心开发基线为当前 `alpaca_adapter@ca87cc8`，不切回缺少 Phase 1/2 的 `main`。
2. 同意在核心仓库 `adapters/` 添加 Git submodule，远程固定为 `git@github.com:winglight/algo-trader-broker-adapters`，IB 与未来 Alpaca 均放入该仓库的独立 package；核心只记录 pinned gitlink，不跟踪浮动 branch。
3. 同意新仓库使用 Apache-2.0，IB distribution/import/entry point identity 采用本文第 5.2 节定义。
4. 同意 Phase 3 采用 additive copy，核心 `src/ib` 和核心 IB adapter 全部保留，不在本阶段删除或改为薄转发。
5. 同意新旧实现共享 `adapter_id=ibkr_paper`，通过 `BROKER_RUNNER_IBKR_PAPER_PROVIDER=core|package` 显式选择，默认 `core`，禁止 `auto` 和自动 fallback。
6. 同意 Phase 3 只预留 Alpaca 目录/模板，不实现或注册 Alpaca adapter。
7. 同意外部 IB package 只能依赖 Broker SDK `>=1,<2` 与 `ib_async >=2.0.1,<3.0`，不得依赖核心 `src.*`、Alpaca、Redis、数据库或 FastAPI。
8. 同意 parity 只允许 entrypoint/build metadata/logger/module path 差异，交易状态、事件、error code、capabilities 和 DTO 不得宽泛忽略。
9. 同意默认部署不切换生产 entrypoint、不临时修改生产容器安装 wheel；本次批准可授权从指定远程初始化 submodule，但向远程推送 commit、Gateway soak、Paper 下单和 package/release 发布分别需要额外人工批准。
10. 同意 Phase 3 未验收前不得进入 Phase 4，核心旧 IB 的删除必须另立方案并单独批准。

建议批准措辞：

```text
批准 Phase 3 开发，并确认 Phase 3 最终实施方案第 16 节的 10 项审核结论；允许在项目根目录的 adapters 路径从 git@github.com:winglight/algo-trader-broker-adapters 初始化 Git submodule，但向远程推送、package/release 发布和真实 Paper 订单仍需单独批准。
```

审批记录：用户已明确回复“批准 Phase 3 开发，并确认 Phase 3 最终实施方案第 16 节的 10 项审核结论；允许在项目根目录的 adapters 路径从 git@github.com:winglight/algo-trader-broker-adapters 初始化 Git submodule，但向远程推送、package/release 发布和真实 Paper 订单仍需单独批准。”Phase 3 开发门禁已解除；远程推送、package/release 发布和真实 Paper 订单仍未授权。

实施记录：本地实现与自动验证已于 2026-07-15 完成，外部仓库 commit `d0bedef25c792ed948ecc414f30dd618e907fc03` 已由人工推送到远程 `main`，核心 gitlink 与远程一致。默认关闭部署已通过 watchdog 执行并验证，核心 provider 保持 `core`；尚未执行 release、Gateway soak、package provider 切换或 Paper 下单。详见 [phase-3-verification-report.md](phase-3-verification-report.md) 与 [phase-3-deployment-runbook.md](phase-3-deployment-runbook.md)。
