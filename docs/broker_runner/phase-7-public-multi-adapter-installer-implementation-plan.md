# Phase 7 Public 多 Adapter 安装器最终实施方案

> 状态：`AWAITING_HUMAN_APPROVAL`
> 日期：2026-07-16
> 前置条件：Phase 6 已完成首次 UI 启用、blocked 路径和 `ibkr_paper → sim` completed 路径验证
> 开发门禁：第 16 节审核结论全部由人工确认后，才能开始 Phase 7 代码开发

## 1. 当前代码结论

Phase 7 不是重写安装体系，而是在现有 Public 安装链路上完成一次受控演进。当前代码事实如下：

1. `public/setup_and_run.sh` 使用 `BROKER_ADAPTER_MODE=sim|ib` 单选，只能启动 Sim 或 IBKR；
2. 选择 IB 时才启动 `public/middle/docker-compose.yml` 的 `ib` profile；
3. Public Broker Runner 仍通过单一 `BROKER_RUNNER_ADAPTER_ENTRYPOINT` 启动，没有启用 profile registry；
4. Public `.env.example` 尚未包含 profile registry、Alpaca、switch/gate 和 UI 所需变量；
5. `public/docker-compose.yml` 没有把 profile registry、asset capability gate 和 switch gate 明确传给相关服务；
6. `docker/Dockerfile.broker_runner` 的默认 `runtime` target 不安装 Alpaca package；已有 `alpaca-paper` 验证 target，但当前 public image build 没有选择它，也没有稳定生成完整离线 wheelhouse；
7. IBKR 和 Alpaca 源码已经位于根目录 `adapters` submodule 的同一独立仓库；Public 第一版仍可让 IBKR 使用经过 Phase 3 验证的 core provider，package provider 激活留到 Phase 8；
8. `docker/Dockerfile.frontend` 尚未声明 `VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED` build arg；Public 预构建 nginx 镜像无法通过容器运行时环境变量打开 Vite 功能；
9. Public 安装脚本当前会直接逐项修改真实 `.env` 并启动中间件，缺少候选配置验证和原子提交；
10. Public 目录本身是独立 Git 仓库，Phase 7 会同时涉及主仓库和 Public 仓库，必须分别审查和提交。

因此，Phase 7 必须同时交付安装器、环境合同、公开镜像 target、Compose 注入、验证矩阵和运行文档；不能只修改 prompt。

## 2. 阶段目标

1. Public 新安装可同时配置 `sim`、`ibkr_paper`、`alpaca_paper`；
2. Sim 永久启用且无需配置，IBKR Paper 和 Alpaca Paper 可独立选择；
3. 新安装可选择初始 active adapter，且初始项必须属于 enabled profiles；
4. IBKR 被配置时启动 IB Gateway；Alpaca 不增加额外基础设施容器；
5. 安装生成的 profile 列表与 Phase 6 顶栏 selector 一致；
6. Alpaca key/secret 不回显、不写入命令历史、不进入日志；
7. Alpaca endpoint 固定为 Paper，安装器不能注入 live URL；
8. 交互和非交互安装都具备严格校验、原子配置写入、可重复运行和失败回滚；
9. Public 镜像包含经过固定版本、checksum 和 SBOM 验证的 Broker SDK 与 adapter wheels；
10. 不改变 Orders schema，不迁移交易历史，不修改 Phase 5 安全状态机。

## 3. 非目标与禁止范围

- 不支持 Alpaca Live、IBKR Live、真实资金账户或 DEX/Crypto；
- 不新增资产类型；Alpaca 第一版仍只支持已验收的美股/ETF 能力；
- 不发布 PyPI package，不改变 adapter 协议版本；
- 不在浏览器中采集或保存 broker credential；
- 不把 secret 写入命令行参数、URL、审计事件、stdout/stderr 或 README 示例；
- 不让安装器直接修改 Redis active selection；现有安装的切换必须在服务启动后使用 Phase 6 UI；
- 不启用 position override，不提供 installer force switch；
- 不删除现有 `.env`、数据卷、订单、持仓、日志或 license state；
- 不在本阶段激活 IBKR package provider；默认仍为 `core`；
- 不执行 Public 远程 push、GHCR push、release、生产安装或真实 credential probe，除非分别获得批准。

## 4. 目标安装模型

### 4.1 Enabled profiles

运行时统一使用现有 Phase 2 合同：

```dotenv
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
BROKER_RUNNER_ENABLED_ADAPTERS=sim,ibkr_paper,alpaca_paper
BROKER_RUNNER_DEFAULT_ADAPTER_ID=sim
BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY=broker_runner:active_adapter_id
BROKER_RUNNER_IBKR_PAPER_PROVIDER=core
```

规则：

- `sim` 始终存在并排在第一位；
- enabled 顺序固定为 `sim,ibkr_paper,alpaca_paper` 的子序列，安装器不接受重复项或未知 ID；
- default 必须位于 enabled 列表；
- 新安装 Redis selection 不存在时使用 default；
- 重跑安装器时不删除或覆盖现有 Redis selection，修改 default 不等于切换当前 adapter；
- 已安装系统若要切换 active adapter，启动后使用顶部栏 selector。

### 4.2 Feature gates

Public 多 adapter 安装启用：

```dotenv
BROKER_ADAPTER_SWITCH_ENABLED=true
BROKER_ADAPTER_SWITCH_GATE_ENABLED=true
BROKER_ADAPTER_SWITCH_POSITION_OVERRIDE_ENABLED=false
VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true
```

当启用 `alpaca_paper` 时：

```dotenv
BROKER_ASSET_CAPABILITY_GATE_ENABLED=true
```

该 gate 必须显式传入 Broker Runner、Strategy 和 Strategy Spec；switch gate 必须显式传入 API、Orders、Strategy 和 Strategy Spec。禁止依赖不同服务的 env 文件加载顺序碰巧生效。

## 5. 交互安装流程与完整 Prompt Transcript

交互流程使用 yes/no 和编号选择，不要求用户手工拼逗号列表。既有有效配置作为默认值，但 secret 永远只显示 `[keep existing]`。

```text
ATI Local Runtime setup

Install directory [...]:
Redis password [keep existing]:
MariaDB password [keep existing]:
ATI web password [keep existing]:

Sim Adapter is always enabled.
Configure IBKR Paper Adapter? [Y/n]:
IBKR Paper username [keep existing]:
IBKR Paper password [keep existing]:
IB Gateway VNC password [keep existing]:

Configure Alpaca Paper Adapter? [y/N]:
Alpaca Paper API key ID [keep existing]:
Alpaca Paper secret key [keep existing]:
Alpaca market data feed (iex/sip) [iex]:

Choose initial adapter:
  1) Sim Adapter
  2) IBKR Paper Adapter
  3) Alpaca Paper Adapter
Selection [1]:

Configuration summary:
  Enabled adapters: sim, ibkr_paper, alpaca_paper
  Initial adapter: sim
  IB Gateway: enabled
  Alpaca feed: iex
  Credentials: configured (values hidden)
Continue installation? [y/N]:
```

交互规则：

- Alpaca key ID 与 secret 都使用无回显读取；
- 选择 `sip` 时提示需要相应 Alpaca data entitlement，但不在线推断订阅等级；
- 启用 adapter 却缺少所需字段时立即失败，不生成“configured=false 但继续启动”的兜底配置；
- 用户取消时不修改真实配置、不启动或重启容器；
- 初始 adapter 菜单只列出本次 enabled profiles；
- 重跑时 summary 明确提示“现有 active selection 会保留，initial 仅在 selection 缺失时使用”。

## 6. 非交互 CLI 合同

新增以下非 secret 参数：

```text
public/setup_and_run.sh \
  --non-interactive \
  --enabled-adapters sim,ibkr_paper,alpaca_paper \
  --initial-adapter sim \
  --alpaca-data-feed iex
```

Secret 和 credential 只允许通过权限受控文件传入：

```text
--redis-password-file PATH
--mariadb-password-file PATH
--admin-password-file PATH
--ibkr-username-file PATH
--ibkr-password-file PATH
--ibkr-vnc-password-file PATH
--alpaca-api-key-id-file PATH
--alpaca-secret-key-file PATH
```

同时支持等价自动化环境变量，但仍然是文件路径：

```text
ATI_REDIS_PASSWORD_FILE
ATI_MARIADB_PASSWORD_FILE
ATI_ADMIN_PASSWORD_FILE
ATI_IBKR_USERNAME_FILE
ATI_IBKR_PASSWORD_FILE
ATI_IBKR_VNC_PASSWORD_FILE
ATI_ALPACA_API_KEY_ID_FILE
ATI_ALPACA_SECRET_KEY_FILE
```

非交互模式规则：

- 不接受 `--alpaca-secret-key VALUE`、`--ibkr-password VALUE` 等明文参数；
- secret file 必须是普通文件、非空、不可包含换行后的附加内容，并拒绝 group/other readable 权限；
- 缺少 enabled adapter 所需文件时以非零状态退出；
- 未显式提供 `--enabled-adapters` 和 `--initial-adapter` 时不得猜测；仅升级模式可从已存在的新合同读取；
- stdout 只输出字段是否 configured，不输出长度、前后缀或 hash。

## 7. `.env` 修改合同

### 7.1 Public 根 `.env` 新增/更新

```dotenv
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
BROKER_RUNNER_ENABLED_ADAPTERS=sim,ibkr_paper,alpaca_paper
BROKER_RUNNER_DEFAULT_ADAPTER_ID=sim
BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY=broker_runner:active_adapter_id
BROKER_RUNNER_IBKR_PAPER_PROVIDER=core

BROKER_ADAPTER_SWITCH_ENABLED=true
BROKER_ADAPTER_SWITCH_GATE_ENABLED=true
BROKER_ADAPTER_SWITCH_POSITION_OVERRIDE_ENABLED=false
BROKER_ASSET_CAPABILITY_GATE_ENABLED=true
VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true

BROKER_RUNNER_ALPACA_API_KEY_ID=<hidden>
BROKER_RUNNER_ALPACA_SECRET_KEY=<hidden>
BROKER_RUNNER_ALPACA_DATA_FEED=iex
BROKER_RUNNER_ALPACA_REQUEST_TIMEOUT_SECONDS=15.0
BROKER_RUNNER_ALPACA_RECONCILE_LOOKBACK_HOURS=72
BROKER_RUNNER_ALPACA_MAX_CONCURRENCY=8
BROKER_RUNNER_ALPACA_STREAM_QUEUE_SIZE=512
```

IBKR 字段沿用现有 `BROKER_RUNNER_IB_*` 和 `middle/.env` 的 TWS 字段。未启用的 adapter credential 不被清空，以避免重跑时意外破坏配置；但该 adapter 不出现在 enabled list 中，也不会被 Runner 加载。

### 7.2 Deprecated 字段

`BROKER_ADAPTER_MODE` 只用于一次性识别旧 Public 安装：

- `sim` → enabled=`sim`、default=`sim`；
- `ib` → enabled=`sim,ibkr_paper`、default=`ibkr_paper`；
- 一旦写入新 registry 合同，运行时和后续安装重跑均忽略 legacy 字段；
- 新安装不再写入 `BROKER_ADAPTER_MODE`；
- 这是安装配置升级，不涉及 Orders 或交易历史迁移，也不是运行时 fallback。

## 8. Compose 与公开镜像设计

### 8.1 Broker Runner 镜像

在 `docker/Dockerfile.broker_runner` 增加明确的 `public-multi-adapter` target：

- 基于现有 `broker-runner-base`；
- 仅从审核后的本地 wheelhouse 安装 `algo-trader-broker-sdk==1.0.0`、IBKR Paper adapter `0.1.0`、Alpaca Paper adapter `0.1.0`、`alpaca-py==0.43.5` 及锁定依赖；
- 使用 `--no-index --find-links`，构建阶段不解析浮动 package；
- 安装后运行 entrypoint discovery 和协议兼容 smoke test；
- 默认 `runtime` target 保持不变，降低非 Public 构建回归风险。

`scripts/deploy/build_and_push_public_images.sh` 在构建 Broker Runner 前：

1. 从 `adapters` submodule 与 `packages/broker-sdk` 构建 wheels；
2. 下载或准备 lock 中的第三方 wheels；
3. 校验 `SHA256SUMS` 和 SBOM；
4. 对 Broker Runner 显式使用 `--target public-multi-adapter`；
5. 任一 artifact 缺失或 checksum 不符时 fail closed。

本阶段可本地构建镜像；GHCR push、package release 和远程发布仍需单独批准。

### 8.2 Frontend 镜像

`docker/Dockerfile.frontend` 新增：

```dockerfile
ARG VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=false
ENV VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=${VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED}
```

Public image build 显式传 `true`；普通开发和其他镜像默认仍为 false。Public Compose 不再假装通过 nginx 容器运行时 env 修改 Vite build-time flag。

### 8.3 Public Compose

- Broker Runner 使用含多 adapter wheels 的现有固定 image name；
- IB Gateway profile 在 `ibkr_paper` enabled 时启动，即使 initial adapter 是 Sim 或 Alpaca；
- Alpaca 不增加容器；
- API、Orders、Strategy、Strategy Spec、Broker Runner 的 gate 变量显式来自根 `.env`；
- frontend 纳入 service-watchdog 固定 allowlist，仍只能控制 `algo-trader-frontend`；
- 安装器首次整体启动可使用 Compose；运行后的业务容器 restart 必须走 watchdog；
- Compose config 不得包含 live Alpaca endpoint 或未审核的 image tag。

## 9. Secret、配置原子性与重复安装

安装器先在同目录创建 mode `0600` 的候选 env 文件，完成以下验证后才原子替换真实文件：

1. 参数、profile 和 default 交叉校验；
2. secret 文件权限和内容校验；
3. `docker compose config`；
4. Broker Runner settings/profile registry 离线校验；
5. 候选配置 diff 只显示 key 和 `<redacted>`；
6. 人工确认。

提交前保存时间戳备份；失败时恢复原 `.env`/`middle/.env`。已有文件权限强制为 `0600`。安装器不得使用 `set -x`，错误 trap 不打印 secret-bearing 命令。

重复运行行为：

- 空输入保留有效现值；
- 新启用 adapter 要求补齐其 credential；
- 取消启用 adapter 只更新 enabled list，不删除 credential；
- 不修改现有 Redis active selection；
- 不重建数据卷；
- 新镜像或新配置启动失败时恢复 env，按旧 Compose 配置重新启动，并输出非敏感诊断。

## 10. 安装后验证与 Probe 边界

默认安装完成后只执行：

- `/healthz`、`/readyz`、`/broker/manifest`；
- `/broker/profiles` 或主 API `/runtime/broker-adapters` 的脱敏列表；
- active/default/enabled/installed/configured identity 一致性；
- UI selector 可见且顺序与后端一致。

默认不对非 active adapter 进行真实 credential probe。Alpaca target validate、真实行情 shadow 和 Paper order 需要分别批准。错误凭据必须表现为 target validation 失败或配置诊断，不能自动回退到 Sim。

## 11. 修改范围

### 主仓库预计修改

- `docker/Dockerfile.broker_runner`；
- `docker/Dockerfile.frontend`；
- `scripts/deploy/build_and_push_public_images.sh`；
- `scripts/adapters/*` 或新增 wheelhouse lock/verification 脚本；
- 必要的 image/build/config tests；
- `docs/broker_runner/phase-7-deployment-runbook.md`；
- `docs/broker_runner/phase-7-verification-report.md`；
- 如跨服务公开合同变化，更新 `docs/specification.md`。

### Public 仓库预计修改

- `public/setup_and_run.sh`；
- `public/scripts/install.sh`；
- `public/.env.example`；
- `public/middle/.env.example`；
- `public/docker-compose.yml`；
- `public/config/*` 中与 gate/watchdog 相关的模板；
- `public/README.md`、`public/README_en.md`；
- 新增隔离安装测试和 fixture。

不修改 Orders schema、adapter SDK/实现语义、交易服务业务逻辑或数据库初始化 SQL。

## 12. 并行与非并行流程

变量合同和 prompt transcript 必须先冻结，之后可并行：

### 流程 A：安装器与隔离测试

- 参数解析、交互 prompt、secret file、候选 env、原子提交、重跑和 rollback；
- 完全在临时目录与 fake docker/watchdog 下验证，不操作当前运行环境。

### 流程 B：镜像与 Compose

- 多 adapter image target、wheelhouse checksum/SBOM、frontend build flag；
- Public Compose gate 注入与 `docker compose config` 矩阵。

### 流程 C：Public 文档

- 中英文安装、升级、凭据轮换、UI 切换、失败恢复和卸载说明；
- 示例只引用 secret file，不放真实或伪装成真实的 credential。

必须非并行的集成顺序：

1. 冻结并审核变量合同；
2. 合并 A/B/C 到隔离安装矩阵；
3. 自动测试与本地 image build；
4. 生成 Phase 7 验证报告；
5. 人工批准首次 Public dry-run；
6. 人工批准首次真实 Public 安装验证；
7. Phase 7 人工验收后才进入 Phase 8。

多人或多 agent 并行时，不允许同时编辑 `public/setup_and_run.sh`、Public `.env.example` 或同一 Compose 文件。

## 13. 验证方法

### 13.1 静态与单元验证

- `bash -n` 覆盖全部修改 shell；
- ShellCheck（若环境已安装）；
- 参数 parser、profile normalizer、secret reader、env writer、rollback 单元测试；
- Python artifact/checksum/SBOM 测试；
- Dockerfile contract test；
- frontend build 分别验证默认 false 与 Public true；
- `docker compose config` 不得输出未知变量、live endpoint 或无效 profile。

### 13.2 隔离安装矩阵

至少覆盖：

| Enabled | Initial | 预期 |
| --- | --- | --- |
| sim | sim | 无 IB Gateway，Sim active |
| sim,ibkr_paper | sim | IB Gateway 启动，Sim active |
| sim,ibkr_paper | ibkr_paper | IB Gateway 启动，IBKR active |
| sim,alpaca_paper | sim | Alpaca configured，Sim active |
| sim,alpaca_paper | alpaca_paper | Alpaca active |
| sim,ibkr_paper,alpaca_paper | sim | 三项可见，Sim active |
| sim,ibkr_paper,alpaca_paper | ibkr_paper | 三项可见，IBKR active |
| sim,ibkr_paper,alpaca_paper | alpaca_paper | 三项可见，Alpaca active |

负向矩阵：

- default 不在 enabled；
- 重复或未知 profile；
- Alpaca 缺 key/secret；
- IBKR 缺 TWS/VNC 字段；
- Alpaca feed 非 iex/sip；
- secret file 为空、包含多行、权限过宽或不存在；
- 尝试传入 live URL；
- 用户取消；
- compose validation 失败；
- image 缺 adapter entry point；
- checksum/SBOM 不匹配；
- 重复运行、增加/移除 adapter；
- 旧 `BROKER_ADAPTER_MODE=sim|ib` 一次性升级；
- 已有 Redis selection 时重跑不覆盖当前 active。

### 13.3 运行时验证

- profile list 顺序、installed/configured/active 状态；
- Runner manifest/ready 与 active selection 一致；
- UI selector 与后端一致；
- Sim↔IBKR、Sim↔Alpaca 的切换仍由 Phase 5 preflight 控制；
- Orders/Strategy/Strategy Spec gate 生效；
- 无 WebSocket operation polling；
- 服务 restart 只通过 service-watchdog；
- 日志、audit、compose output 不含 secret。

真实 Alpaca credential probe、行情 shadow、Paper order 和 GHCR 安装验证不包含在自动测试授权中，必须分别审批。

## 14. 部署与运行说明

开发完成时必须新增 `docs/broker_runner/phase-7-deployment-runbook.md`，至少包含：

1. build artifact、checksum、SBOM 和 image target 验证；
2. 交互安装与非交互 secret-file 示例；
3. 全新安装和旧 Public 安装升级；
4. IB Gateway 2FA/VNC 与 Alpaca Paper key 获取说明；
5. IEX/SIP 选择与限制；
6. 初始 adapter 和现有 Redis selection 的差异；
7. UI 安全切换前置条件；
8. credential rotation；
9. 安装失败的 env 回滚与旧镜像恢复；
10. watchdog 健康检查和固定 allowlist；
11. 不删除数据卷的卸载/停用步骤；
12. 所有仍需单独批准的发布和真实交易动作。

首次部署顺序必须为：默认不 push 的本地 artifacts → 隔离 install dry-run → 本地 image smoke → 人工审核验证报告 → 单独批准 Public 真实安装。不得直接在当前交易环境上试跑 installer。

## 15. 阶段产物与退出条件

阶段产物：

- 多 adapter 交互/非交互安装器；
- 新 Public env/Compose 合同；
- `public-multi-adapter` Broker Runner image target；
- Public frontend UI-enabled build；
- checksum、SBOM 和锁定 wheelhouse；
- 安装矩阵自动测试；
- 中英文 Public 文档；
- Phase 7 deployment runbook 与 verification report。

退出条件：

1. 全部静态、单元、隔离安装矩阵通过；
2. secret 在输出、日志、diff、process args 和 Compose 诊断中均不泄露；
3. Sim 永久可用，IBKR/Alpaca 配置互不覆盖；
4. 已配置列表、初始 selection、Runner 和 UI 一致；
5. installer 重跑和失败 rollback 通过；
6. 本地多 adapter image 可验证；
7. 运行时重启遵守 watchdog 边界；
8. 人工验收 Phase 7 后才进入 Phase 8 灰度和发布。

## 16. 开发前人工审核结论（14 项）

开始 Phase 7 开发前，请逐项确认：

1. Phase 7 只实现 Public 多 adapter 安装、镜像/Compose/env 合同和文档，不新增资产类型；
2. Sim 永久启用；IBKR Paper 与 Alpaca Paper 可独立选择；
3. enabled profile ID 固定为 `sim`、`ibkr_paper`、`alpaca_paper`，不接受别名进入运行时合同；
4. 初始 adapter 只在 Redis active selection 缺失时生效，重跑 installer 不直接切换现有 active；
5. 旧 `BROKER_ADAPTER_MODE` 只做一次性确定性配置升级，新安装不再写入，运行时无 fallback；
6. Alpaca endpoint 永久固定 Paper，data feed 默认 IEX，SIP 由用户显式选择；
7. 非交互 secret 只接受权限受控文件，不接受明文命令行参数；
8. 安装配置使用候选文件校验、原子替换和失败回滚，不删除数据卷或历史数据；
9. Public Broker Runner 镜像从审核后的本地 wheelhouse安装固定 SDK、IBKR 和 Alpaca wheels，checksum/SBOM 不通过则 fail closed；
10. Phase 7 Public IBKR 仍使用 `core` provider，IBKR package provider 激活留待 Phase 8 单独批准；
11. Public frontend image 在构建时显式启用 Phase 6 selector，普通 frontend build 默认仍关闭；
12. 本阶段允许本地源码开发、自动测试、隔离 installer dry-run、wheel/SBOM 和本地 image 构建，但不自动操作当前运行环境；
13. Public 真实安装、真实 Alpaca credential probe、行情 shadow、Paper order、GHCR push、Public/adapters 远程 push、package/release 和生产 provider 激活仍需分别单独批准；
14. Phase 7 完成后先提交 verification report 并等待人工验收，通过后才能进入 Phase 8。

建议批准文本：

> 验收 Phase 6，通过；批准 Phase 7 开发，并确认 Phase 7 最终实施方案第 16 节的 14 项审核结论；允许本地源码开发、自动测试、隔离 Public installer dry-run、wheel/SBOM 和本地多 adapter image 构建，但 Public 真实安装、真实 Alpaca credential probe、行情 shadow、Paper 订单、GHCR push、Public/adapters 远程 push、package/release 和生产 provider 激活仍需分别单独批准。
