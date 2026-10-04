# ATI Local Runtime

ATI Local Runtime 是 algo-trader 的本地交易与 SPEC 策略运行时主仓库。它通过统一的 Broker Runner 接入模拟、Paper/Demo 和受控只读 broker profile，并由 Account、Orders、Market Data、Risk、Strategy Spec、Audit 等服务共同提供本地执行能力。

面向普通用户的一键安装和升级入口位于 [`winglight/algo-trader-ib`](https://github.com/winglight/algo-trader-ib)。本仓库是完整源码和开发仓库，不是 public 安装脚本的替代品。

## 与 Cloud Strategy Studio 的关系

Cloud Strategy Studio 和 Local Runtime 是两个边界清晰的系统：

1. 用户在 Cloud 的 Audits 中直接输入策略想法、Pine、QuantConnect 或已有 Strategy。
2. Audit 通过 Intent/Definition、Workflow、Signal、Baseline、Controlled Research、Robustness 等阶段生成证据，并由确定性 Gate 作出阶段结论。
3. 通过 Gate 的 branch 可单向导出到 Cloud Strategy Workspace，继续修改、回测和模拟。
4. Local Runtime 只导入或更新明确的 Strategy version/spec hash，再由用户选择本地 Paper、Demo、dry-run 或允许的只读运行方式。

Audit 不直接写入 Local Runtime，不自动连接 broker，也不自动开始 Paper 或 live execution。Strategy Workspace 中的修改也不会反向改写 Audit evidence。

## 当前核心能力

- 统一 Broker Runner：Account、Orders 和 Market Data 通过一个 adapter contract 访问当前活动 profile；配置错误、能力不匹配或连接失败时 fail closed，不自动回退到 Sim 或其他 broker。
- Adapter 管理：支持已安装 profile 的校验、受控切换、唯一活动身份、能力投影、订单/账户归属和风险作用域隔离。
- 策略运行：Strategy Spec、Risk、Orders 和 Market Data 共同执行版本化策略，记录明确的 adapter、account、spec 和运行状态。
- 运行诊断：提供 SPEC 绩效与评估报告、Audit、风险/退出规则和运行日志。策略研究、回测及独立模拟在 Cloud/SDK/Worker 中维护。
- 本地控制台：React + TypeScript 前端展示策略、运行状态、账户、订单、风险、报告、通知、日志和 Broker Adapter Selector。
- 运维边界：服务注册、Redis/MariaDB、结构化日志、watchdog、健康/就绪检查以及显式环境文件生成。

详细行为契约以 [`docs/specification.md`](docs/specification.md) 为准。

## 本地服务边界

旧 `strategy`、AI Model Ops、News、Optimizer 和独立 Simulation 已移除。`strategy_spec_service` 是本地唯一策略服务；其 AI Provider、ML 推理侧车和绩效报告保留。Broker Runner 内置 `sim` adapter 用于本地行情与成交，继续保留。Cloud Strategy Studio、共享 SDK 和 Worker 调度器独立维护。

新安装 SQL 不再创建旧模块表；清理不执行现有数据库的 DROP 操作。

## Broker profiles

| Profile | 交付方式 | Public 安装路径 | 主要边界 |
|---|---|---|---|
| `sim` | Broker Runner 内置 | 可选，且始终安装 | 本地生成行情与成交；不连接 broker；结果不代表真实执行。 |
| `ibkr_paper` | 审核后的外部 adapter 包 | 可选 | 仅 IBKR Paper；需要 IB Gateway 和相应行情权限；不支持 live。 |
| `alpaca_paper` | 审核后的外部 adapter 包 | 可选 | 仅 Alpaca Paper 美股/ETF；整股；不支持 live、期货或 crypto。 |
| `ccxt_crypto` | 审核后的外部 adapter 包 | 可选 | 仅 OKX Demo 的限定 Spot/USDT perpetual；Production 和转账/提现关闭。 |
| `projectx_topstep` | Broker Runner 内置 controlled profile | 可选 `dry_run` 或 provider `read_only` | Public 安装禁止 provider mutation、live execution 和 remote execution。 |

独立 adapter 包及兼容矩阵见 [`winglight/algo-trader-broker-adapters`](https://github.com/winglight/algo-trader-broker-adapters)。

### ProjectX / Topstep 安全边界

`projectx_topstep` 的源码位于 [`src/broker_adapters/projectx_topstep`](src/broker_adapters/projectx_topstep)，不是 adapter 仓库中的独立包。

- `dry_run`：本地维护 MNQ account/order/fill/fee/risk state，不需要 provider 凭据，不调用 provider Order、Position 或 Account API。
- `read_only`：登录一个明确的 ProjectX 账户，只进行 REST reconciliation 和实时状态观察；place/cancel/modify/close 等 mutation 全部拒绝，也不会生成本地模拟成交。
- public 安装器始终写入 `LIVE=false`、provider activation off、remote execution off 和个人设备证明 off；`provider_api` 不属于 public 安装选项。
- username、API key、account identity 和 token 都是敏感交易凭据。只能通过受保护的本地配置或 public 安装器的安全文件/交互式输入提供，不得提交到 Git、写入命令行、日志、截图或报告。
- mode、凭据、账户、active MNQ 或 reconciliation 校验失败时必须停止，不得切回 dry-run 或另一 adapter。

配置和只读验收细节见 [`docs/prop_firm/projectx_topstep_read_only_configuration_runbook.md`](docs/prop_firm/projectx_topstep_read_only_configuration_runbook.md)。

## Public 用户快速开始

请使用发布仓库的安装器和固定镜像，而不是直接从本仓库拼装生产环境：

```bash
git clone https://github.com/winglight/algo-trader-ib.git
cd algo-trader-ib
./setup_and_run.sh
```

安装器会显式选择可用 adapter、收集所需配置、验证镜像/Compose 合同并保持安全默认值。ProjectX 的 public 示例和凭据文件要求见发布仓库的中英文 README。

## VPS上打包、安装public版本的脚本

bash algo-trader/scripts/deploy/weekly_public_release.sh
bash algo-trader/scripts/deploy/weekly_public_release.sh --status
bash algo-trader/scripts/deploy/weekly_public_release.sh --follow

## 源码开发

### 环境

- Python 3.11 推荐；依赖定义位于 `requirements.txt`。
- Node.js/npm 用于 `frontend/`。
- Redis、MariaDB 及 broker/provider 连接只在对应集成环境需要；单元/契约测试不得依赖真实交易凭据。

创建 Python 环境并生成本地配置：

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
./scripts/env/generate_all_envs.sh
```

生成器不会把真实凭据写入示例文件。实际 `*.env` 必须保持在本地并受 Git 忽略；提交、日志和测试 fixture 中不得出现 broker 密钥或完整账户标识。

启动后端服务：

```bash
./scripts/run/backend.sh main
```

启动主前端：

```bash
cd frontend
npm install
npm run dev
```

常用检查：

```bash
pytest
ruff check src tests scripts
cd frontend
npm run lint
npm run test
npm run build
```

大型集成、broker Paper/Demo 探测、ProjectX read-only soak 和任何具有外部副作用的验收都必须按对应 runbook 单独执行；单元测试通过不等于真实 broker 验收通过。

## 目录

```text
src/                    Python 服务、Broker Runner 和内置 adapters
packages/broker-sdk/    公开 Broker SDK contract
frontend/               Local Runtime 主前端
frontend-model-ops/     AI Model Ops 前端
config/                 各服务 env 示例与运行配置入口
scripts/env/            环境文件生成器
scripts/run/            本地服务启动脚本
scripts/validation/     有范围约束的专项验收工具
docs/                   设计、规范、部署与运行手册
tests/                  单元、契约和集成测试
```

## 风险声明

本项目用于软件开发、研究、教育以及模拟/Paper/Demo 交易，不构成投资建议、经纪服务或收益保证。自动化交易可能因策略、软件、配置、行情、延迟、连接、第三方服务或操作错误造成重大损失。用户必须独立验证策略、adapter、账户、订单、权限和风险控制，并遵守 broker、数据供应商、交易所及适用法律的要求。

## 清理验证（2026-10-04）

本地旧 Strategy、AI/News、Optimizer、独立 Simulation 与相关安装资源已删除。SPEC、其 Provider/ML 侧车、Broker Runner 的 `sim` adapter，以及独立 Cloud/SDK/Worker 功能保留。已有数据库、行情缓存、活动服务配置与用户偏好不执行破坏性迁移。

- 清理相关后端测试：163 passed；SQL/public 镜像及代理合同补充检查：10 passed。
- 前端 `npm run check`：lint、类型检查、生产构建与 84 个测试文件通过；筛选器事件补快照回归测试另行通过。
- 服务导入边界、Python 未定义引用、Shell 语法、三个 Compose 和初始化 SQL 外键引用检查通过。
- 一次后端全量检查记录为 2319 passed、64 failed、5 skipped。随后已修复旧 watchdog 停止数量和退役 public 镜像的测试断言；相关检查通过。保留模块中 15 项失败已在清理前 HEAD 源码复现；其他失败包括 Redis/MariaDB 不可达、沙箱禁止本地端口及既有安装/测试合同漂移。全量测试未宣称全部通过。

所有改动保留在本地工作区，未提交、发布或执行在线 DROP TABLE。
