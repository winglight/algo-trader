# ATI交易系统 · 本地运行端

**用证据研究策略，在自己的环境中观察策略如何执行。**

[English](README.md) · [简体中文](README.zh-CN.md) · [产品网站](https://ati.broyustudio.com/) · [进入 Studio](https://ati-studio.broyustudio.com/) · [一键安装](https://github.com/winglight/algo-trader-ib) · [视频资源](https://ati.broyustudio.com/resources)

ATI Local Runtime 是 **ATI交易系统** 的本地执行部分，提供策略包运行、账户、订单、行情、风控、退出规则、绩效报告和浏览器控制台。它通过 Shared SDK 与研究工具共用策略执行语义。

## 观看产品介绍

[![ATI Trader — 让你的交易想法开始运行（中文版）](https://i.ytimg.com/vi/dBAAlXdt4Ms/maxresdefault.jpg)](https://youtu.be/dBAAlXdt4Ms)

**[观看中文版](https://youtu.be/dBAAlXdt4Ms) · [Watch in English](https://youtu.be/tzxKr1-PdRw)**

借助 AI 和 Agent，把交易想法变成自己的策略，并通过灵活的风控设置管理执行。

**版本兼容：** 本文介绍当前源码具备的能力。实际安装功能取决于运行镜像与组件版本，请结合[安装器指南](https://github.com/winglight/algo-trader-ib)及所用版本的发行清单配置。

## 本地独立使用

使用自己的本地账户即可运行交易系统，无需 Studio 会员。Studio 过期、断连或解绑不会禁用本地服务；需要研究和云端服务时再按需连接 Studio。本地登录、用户权限和交易控制继续生效。

控制台提供可选的 **14 天 Studio 免费会员试用**：符合条件的账号限一次，已有会员／试用保留原期限。不赠送 credits；平台 AI 与云端计算另计，本地回放不消耗 ATI credits。

在 SPEC Runtime 选择“用户自建策略”，即可导入自行编写或由自有 Agent 生成的规则／Agent 策略包。仍校验结构、内容哈希及执行能力，标记 `LOCAL_USER`；导入不会部署或启动交易。签名发布包继续验证签名。独立 ML 包导入不属于此规则／Agent 策略包导入路径，Designer／Canvas 保留在 Studio。

历史回测与模拟共用原生回放核心。在安装器仓库使用 `bash scripts/run_local_backtest.sh ...` 或 `bash scripts/run_local_simulation.sh ...`，参数见[离线回放合同](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-user-replay.md)。此处模拟指历史 K 线回放，仍受单资产／单周期等支持范围限制，不代表实时 Paper 交易或 Studio 认证研究结论。


## AI 与 Agent 接入

使用自己配置的 AI 服务商或 Agent。点击顶栏 **PnL** 左侧的 **AI**，即可配置本地 AI 服务商、查看 MCP 服务地址和管理客户端授权；连接兼容客户端后，使用当前账户获准访问的本地工具。

MCP 入口为 `/automation/mcp`，使用本地账户 OAuth / PKCE。研究授权与交易、切换执行连接和期权权限分开；客户端授权可随时撤销，已有授权不会自动扩大。stdio 使用显式授权的私有凭据文件。普通策略导入、启停、回放保留幂等回执，不自动重放未知结果。

配置与授权见[本地 AI / MCP 指南](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-ai-mcp.md)。MCP 回放复用有界原生规则回测／模拟，仅输出 `LOCAL_USER` 结果；完整 ML 研究继续使用现有研究执行器。


## 目录

- [观看产品介绍](#观看产品介绍)
- [本地独立使用](#本地独立使用)
- [AI 与 Agent 接入](#ai-与-agent-接入)
- [关联仓库与产品](#关联仓库与产品)
- [架构](#架构)
- [功能与当前范围](#功能与当前范围)
  - [券商交付范围](#券商交付范围)
- [运行时容器与模块职责](#运行时容器与模块职责)
- [按页面与弹窗了解功能](#按页面与弹窗了解功能)
  - [关键弹窗与侧栏](#关键弹窗与侧栏)
  - [Screener、绩效、PnL 与 Reports 如何配合](#screener绩效pnl-与-reports-如何配合)
- [跨模块功能与本地数据](#跨模块功能与本地数据)
  - [统一日志、事件与诊断](#统一日志事件与诊断)
  - [Redis 缓存与 MariaDB 账本](#redis-缓存与-mariadb-账本)
  - [数据目录与配置边界](#数据目录与配置边界)
  - [获取历史数据并运行本地回测](#获取历史数据并运行本地回测)
  - [如何获得本地模拟](#如何获得本地模拟)
- [为什么使用 ATI Studio？](#为什么使用-ati-studio)
- [安装](#安装)
  - [从源码构建 Docker 镜像](#从源码构建-docker-镜像)
- [视频教程](#视频教程)
- [源码范围与商业授权](#源码范围与商业授权)
- [后续开发计划](#后续开发计划)

## 关联仓库与产品

| 仓库／产品 | 职责 |
| --- | --- |
| **[algo-trader](https://github.com/winglight/algo-trader)** | 本地执行服务及运行集成，本仓库 |
| [ati-frontend](https://github.com/winglight/ati-frontend) | React / TypeScript 控制台，以独立 Git 子模块放在 `frontend` 目录 |
| [ati-shared-sdk](https://github.com/winglight/ati-shared-sdk) | 策略契约、指标、执行、风控、退出及历史回放的共享实现 |
| [ati-worker-orchestrator](https://github.com/winglight/ati-worker-orchestrator) | 任务分配、Worker、租约、本地连接器和 Agent 适配器 |
| [algo-trader-ib](https://github.com/winglight/algo-trader-ib) | 面向用户的安装器、发行镜像和各系统安装说明 |
| [Broker adapters](https://github.com/winglight/algo-trader-broker-adapters) | 已审查券商适配器与兼容矩阵 |
| [ATI Studio](https://ati.broyustudio.com/strategy-studio) | 商业化的策略设计、Audit、研究验证与优化工作区 |

## 架构

```mermaid
flowchart LR
    Author[自行编写策略或使用 AI Agent] --> Package[版本化策略包]
    Studio[ATI Studio：设计与研究] --> Package
    Package --> Runtime[本地策略运行时]
    Console[浏览器控制台] <--> Runtime
    SDK[Shared SDK：信号、风控、退出与回放] --> Runtime
    Runtime --> Runner[Broker Runner]
    Runner <--> Adapter[当前配置的券商适配器]
    Runtime --> Evidence[订单、事件与报告]
    Evidence -. 可选研究反馈 .-> Studio
    Worker[本地 Worker 与 Agent 连接器] -. 支持的研究任务 .-> SDK
```

Broker Runner 负责实际连接和执行路由。研究、策略导入和 Agent 连接分别授权，不会自动获得交易权限。此图说明产品职责，不展示部署拓扑。

## 功能与当前范围

| 能力 | 已有内容 | 边界 |
| --- | --- | --- |
| 策略 SPEC | 版本化策略包、校验、运行状态、风控和退出配置 | 仍检查包兼容性及当前签名／信任规则 |
| ML 策略 | 可移植模型包、本地推理集成；候选过滤、信号评分和目标仓位契约 | 仅支持已实现的模型与特征契约；推理侧车当前接受 SHADOW / PAPER |
| 策略优化 | 绩效证据、候选与配置评审、本地回放、研究反馈闭环 | 科学研究与验证和 Studio 协作完成；修改不等于自动部署实盘 |
| MCP 与 AI Agent | 带身份验证的本地工具、stdio 桥接、Studio 研究接入 | 遵守工具权限及已配置控制；Local MCP 与 Studio 研究 MCP 是不同服务 |
| 历史验证 | 共享回放语义及已支持的本地回放工具 | 当前离线 CLI 只覆盖有限的单资产／单周期子集，不覆盖全部 ML、有状态或多资产工作流 |
| 运行与复盘 | 账户、持仓、订单、图表、告警、盈亏日历和策略报告 | 取决于安装版本、适配器、数据及当前授权 |

### 券商交付范围

| Profile | 当前已审查的公开交付范围 |
| --- | --- |
| Sim | 本地合成行情和成交模拟，不连接券商 |
| IBKR | Paper，需要用户自己的 IB Gateway 和行情权限 |
| Alpaca | Paper 美股／ETF，遵循适配器订单和数量限制 |
| CCXT / OKX | 受控的 OKX Demo 现货和 USDT 永续范围 |
| ProjectX / Topstep | 受控 dry-run／只读范围 |

源码公开不会自动开启实盘。选择市场和券商前，请查看[适配器兼容矩阵](https://github.com/winglight/algo-trader-broker-adapters)。ML 与多腿交易需分别完成能力检查与端到端验收。

## 运行时容器与模块职责

下面以本仓库的[源码 Compose](docker/docker-compose.yml)为准，端口写作“宿主端口 → 容器端口”。普通用户安装的拓扑以[安装器 Compose](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.yml)为准；源码、发行镜像和旧版 [GHCR Compose](docker/docker-compose.ghcr.yml)的服务集合并不完全相同。

| Compose 服务 | 端口 | 功能与协作关系 |
| --- | --- | --- |
| `frontend` | `5173 → 80` | Nginx 托管 React 控制台，代理 API 和 WebSocket |
| `backend` | `8000 → 8000` | 浏览器 API 网关，负责登录、授权、配置、服务发现和跨服务接口聚合，将业务请求转给对应服务 |
| `broker-runner-service` | `8115 → 8115` | 管理 broker profile、适配器和券商连接，统一处理行情订阅及订单执行路由；Sim 也由此接入 |
| `account-service` | `8100 → 8100` | 提供账户余额、资产、持仓和自选列表，读取当前账户的 broker 数据 |
| `orders-service` | `127.0.0.1:8101 → 8101` | 管理订单、成交、交易记录、费用和 PnL 账本，经 Broker Runner 执行订单 |
| `market-data-service` | `8102 → 8102` | 提供报价、K 线、盘口及历史数据，管理行情订阅、Redis 热缓存和本地 Parquet 持久化 |
| `risk-service` | `8103 → 8103` | 评估账户与策略风险、入场约束和退出条件，提供风险状态与控制接口 |
| `audit-service` | `8109 → 8109` | 汇总运行事件，分析交易链路漏斗、问题和诊断结果；对应本地 Audit 页面 |
| `strategy-spec-service` | `8114 → 8114` | 导入和校验策略包，管理版本与部署，执行策略，记录绩效，提供组合报告和优化任务接口 |
| `screeners-service` | `8116 → 8116` | 管理扫描配置、调度、候选结果及运行日志；按配置衔接自选列表和策略部署 |
| `ml-inference-runtime` | 仅容器网络 `8120` | 隔离执行 ML 推理，只读挂载策略与共享代码；不持有券商、订单、Redis 或数据库凭据，当前接受 SHADOW / PAPER |

以下是外围依赖及按需组件，不是上述源码 Compose 默认定义的业务服务：

| 容器／组件 | 来源与启用方式 | 功能 |
| --- | --- | --- |
| `redis` | 安装器 [`middle/docker-compose.yml`](https://github.com/winglight/algo-trader-ib/blob/main/middle/docker-compose.yml)，容器端口 `6379` | 行情热缓存、事件发布订阅、服务注册及部分运行协调状态 |
| `mariadb` | 同一 middleware Compose，容器端口 `3306` | 业务持久化，包括账户配置、订单成交、策略部署及报告记录 |
| `ib-gateway` | middleware Compose 的 `ib` profile | IBKR Paper 登录和 API 接入；使用 Sim 或其他券商时不需要 |
| `trading-connector` / `research-worker` | 安装器的 [Trading connector](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.trading-connector.yml) / [Research Compose](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.research.yml) | 本地环境与 Studio 的连接、能力上报及已支持研究任务的执行；身份与组件交接由安装器管理 |
| `local-tools` | 安装器的 [Local tools Compose](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.local-tools.yml) | 按命令临时运行的离线数据／回测工具，不是常驻交易服务 |

源码 Compose 使用外部 `stack` 网络，Redis、MariaDB 需另行准备并配置连接。`screeners-service` 已在源码和当前安装器配置中出现，但未列入本仓库旧版 GHCR Compose；ML 侧车有独立执行依赖。以所选版本的镜像、配置和健康检查结果为准。

查看容器而不启动服务：在本仓库运行 `docker compose -f docker/docker-compose.yml ps -a`；在安装器目录运行 `docker compose -f docker-compose.yml ps -a` 和 `docker compose -f middle/docker-compose.yml ps -a`。不同 Compose 项目中的 connector／研究组件需使用各自的 Compose 文件和环境配置查看。

## 按页面与弹窗了解功能

默认控制台入口为 `http://localhost:5173`。下表路由来自[前端路由表](https://github.com/winglight/ati-frontend/blob/main/src/router/index.tsx)；可见功能受当前版本、账户、适配器能力和授权控制。

| 页面／路径 | 主要功能与操作入口 |
| --- | --- |
| 主页面 `/` | 日常交易监控：账户与持仓、订单、自选及行情图表、市场监控、SPEC 策略、Screener 和退出引擎概览；从卡片打开下单、详情、绩效或配置弹窗 |
| PnL Calendar `/pnl-calendar` | 按日期查看盈亏日历、统计和曲线；按策略、标的等条件筛选，展开当天交易及日志，生成分享视图；无匹配成交与数据不可用分别显示 |
| Reports `/reports` | 三个标签：**账户报告**按日／周／月／年汇总实际绩效与策略归因；**组合报告**研究 Screener × 策略版本的历史配合；**策略优化**基于冻结成交与配置证据管理评估、研究计划和后续决策 |
| SPEC Runtime `/strategies` | 管理本地策略包、版本、云端 workflow 导入及部署，查看运行状态、诊断和绩效；通过弹窗创建、导入和修改，部署启停是明确操作 |
| Orders `/orders` | 检索订单及执行状态，查看订单详情和成交信息，执行当前状态允许的订单操作 |
| Risk Rules `/risk-rules` | 查看和管理风险规则，通过规则详情／编辑弹窗检查条件、阈值及适用范围 |
| Exit Engine `/exit-engine` | 查看退出规则、策略绑定和退出运行状态，配置支持的止损、止盈等退出行为 |
| Audit `/audit` | 本地运行诊断：事件、问题、链路漏斗、解释和工具箱；用于排查行情 → 策略 → 风控 → 订单链路，与 Studio 的策略研究 Audit 分工不同 |
| Logs `/logs` | 按模块、级别等条件检索运行日志，展开结构化事件详情，定位服务和交易链路问题 |
| Settings `/settings` | 查看系统信息和服务状态；具有管理员权限时显示相应管理内容。日常配置还可从顶栏配置弹窗进入 |
| Docs `/docs` | 查看接口文档和使用说明，使用 API 操作浏览器与 WebSocket 调试工具 |
| Mobile `/mobile` | 窄屏监控入口，集中展示账户、交易与策略／扫描状态及相关操作 |
| Login `/login`、Onboarding `/onboarding` | 本地登录、条款确认与可选 Studio 绑定／试用入口 |

### 关键弹窗与侧栏

| 入口 | 内容与作用 |
| --- | --- |
| 主页面 SPEC 策略卡片 → 绩效 | 按策略包汇总所选日／周／月／年的净 PnL、已实现盈亏、佣金、交易数、成交订单数、胜率、最大回撤和 Sharpe，并支持排序；与账户总览、单次 deployment 详情的统计范围不同 |
| 主页面策略 → 详情 | 查看策略版本、部署、参数和运行证据；ML 策略使用相应模型／运行详情弹窗 |
| 主页面 Screener → 新增／详情 | 创建向导配置基础信息、扫描字段和可选动作；详情含概览、候选结果、日志、配置、动作标签，可查看历史日期、加入自选或为候选准备策略部署；扫描与交易动作分别控制 |
| 账户／顶栏 → 券商账户与风险设置 | 管理可用 broker profile、账户模式、订单偏好及账户风险配置；切换前显示相应检查与确认 |
| SPEC 策略卡片 → AI Provider | 配置本地 Agent 策略使用的模型服务和连接信息，查看配置状态；对应策略启动仍需通过自身预检 |
| 下单／订单详情 | 输入订单参数、预览摘要并提交，或查看订单、成交及执行状态 |
| 风控与退出设置 | 查看／编辑风险规则、全局风险及部署支持的 Risk / EE 阈值，影响后续风险检查与退出行为 |
| 顶栏 → 行情数据 | 查看订阅、缓存和可用的历史补数入口；**本地 K 线**标签只读展示文件覆盖并提供下载脚本和说明，不收数据商密钥、不启动本地文件下载任务 |
| 顶栏 → 配置、通知、日志 | 配置全局执行设置，查看运行时／IB Gateway 状态及允许的控制操作；管理通知偏好、查看通知和日志详情 |
| Reports → 创建组合／查看报告 | 选择实际存在的 Screener 与策略版本，查看历史范围、已完成／目标天数、排除日期、净收益和交易数；历史计算与自动更新取决于该组合的回放能力及数据 |
| Reports → 评估策略／查看优化任务 | 预览并冻结证据，设置研究目标、优化方向、净经济性容忍值、复评月份、候选上限与停止条件，查看时间线和决策；保存计划不会自动启动研究，后续执行／应用有单独操作 |
| PnL → 筛选、交易日志、分享 | 设置统计范围，沿单日成交查看详情和相关日志，预览分享内容 |

### Screener、绩效、PnL 与 Reports 如何配合

Screener 负责“哪些标的值得关注”，策略运行负责“何时产生信号并执行”；候选结果可以进入自选或已配置的策略动作。绩效弹窗用于快速比较策略包，PnL Calendar 用于按交易日追溯实际成交，Reports 用于账户归因、Screener × 策略的历史组合分析及有证据的优化。**组合回测、合成模拟和实际成交账本是不同来源，不能把它们的收益直接混加。**

## 跨模块功能与本地数据

### 统一日志、事件与诊断

常规业务服务将容器 `/app/logs` 映射到宿主 `./logs`，共享日志组件按 `logs/<module>/<module>.log` 分目录，例如 `logs/broker_runner/broker_runner.log`、`logs/strategy_spec_service/strategy_spec_service.log`。使用 `LOG_DIRECTORY`（兼容 `LOG_DIR`）、`LOG_MODULE_NAME`、`LOG_LEVEL`、`LOG_JSON`、`LOG_ROTATION` 和 `LOG_RETENTION_DAYS` 配置；默认 JSON、午夜轮转、保留 7 份备份，在默认每日轮转下约为 7 天。请求上下文带有 request ID，便于关联同一操作的日志。

从 Logs 页面／日志弹窗查看应用事件，从 Audit 查看链路诊断，从 `docker compose -f docker/docker-compose.yml logs --tail=100 <service>` 查看容器输出与启动错误；将 `<service>` 替换为上表中的真实服务名。Nginx、Redis、MariaDB 和临时工具的日志以各自容器输出／配置为准。日志不是交易账本。仓库的 `scripts/run/cleanup_old_logs.sh` 会删除非当天的日期后缀日志，属于主动清理，不等于默认 7 份轮转策略。

### Redis 缓存与 MariaDB 账本

`REDIS_URL` 指向共享 Redis，承担报价／K 线／盘口热缓存、事件 Pub/Sub、服务注册发现及部分运行协调状态。缓存容量、窗口和 TTL 由 Market Data 配置控制；前端通过网关的 WebSocket 接收事件。Redis **并非全部都是可随意清除的行情缓存**，清空会同时影响服务发现和运行状态。安装器 Redis 使用命名卷，并启用 AOF 和快照持久化。

`MARIADB_URL` 指向 MariaDB，保存订单、成交、业务配置、策略部署与报告等持久记录。安装器分别使用 `redis-data`、`mariadb-data` 卷挂载到 `/data`、`/var/lib/mysql`，实际卷名可配置；它们不在宿主 `./data` 目录内。备份／迁移应同时考虑数据库卷、文件目录和安装环境配置。

### 数据目录与配置边界

以下 `./` 指所选源码／安装器运行目录；自定义挂载、环境变量和发行版本可改变实际位置。

| 位置 | 保存内容与用途 |
| --- | --- |
| `./data/market-data` → `/app/data/market-data` | 历史 K 线及已启用的行情持久化数据；本地回测读取实际文件 |
| `./data/broker-plugins` | 安装器下载并校验的券商插件，供 Broker Runner 加载 |
| `./data/broker-profile-state` | broker profile 的本地状态，具体行为由适配器决定 |
| `./config`、根 `.env` | 服务配置、连接地址与执行开关；真实凭据保留在本机配置中 |
| `./logs` | 分模块运行日志及诊断文件 |
| `ATI_ENVIRONMENT_DIR` | 安装器环境身份与 connector 状态，默认 `~/.local/share/ati/environment`；与普通行情／日志目录分开 |
| 回测命令的 `--output` | 用户指定的本地结果 JSON，不会自动写入正式账户账本或云端认证报告 |

本地下载的 K 线格式为 `bar_<timeframe>/<symbol>/YYYYMM_<symbol>_<timeframe>.parquet`，包含 UTC 时间戳与 OHLCV，例如 `data/market-data/bar_5m/QQQ/202501_QQQ_5m.parquet`。起止时间只表示观测边界，不证明交易日连续覆盖；不同提供商、feed 或合约的数据应使用独立数据目录。行情数据、数据库账本和策略包分别管理，复制 K 线文件不会同时复制部署或账户历史。

### 获取历史数据并运行本地回测

以下命令在 **`algo-trader-ib` 安装器目录**运行，不在本仓库执行；需要 Docker Compose v2 和宿主 Python 3。安装器提供 `research`、`trading`、`all` 组件选择；只需离线工具时，可单独安装，不必启动交易或绑定 Studio：

```bash
bash scripts/install_local_tools.sh install
bash scripts/download_market_data.sh --status

# 先预览下载计划；示例日期与标的需按自己的研究范围选择。
bash scripts/download_market_data.sh --provider alpaca \
  --symbols QQQ --timeframes 5m --feed iex \
  --start 2024-12-01T00:00:00Z --end 2025-02-01T00:00:00Z
```

在本机终端环境配置自己的 `APCA_API_KEY_ID`、`APCA_API_SECRET_KEY`；确认计划后，对同一命令加 `--execute` 才会下载。也支持已有权限的 IB Gateway 和 Databento：IB 需精确合约及历史行情权限；Databento 需本地 `DATABENTO_API_KEY`、明确 dataset／原始合约，并按脚本报价流程确认费用。安装不会自动下载行情。见[行情下载中文说明](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-data-download.zh-CN.md)。

准备自己的 `workflow.json`、`execution.json` 和 `instrument.json`，确认数据及暖身范围足够，在安装器目录执行：

```bash
mkdir -p output
bash scripts/run_local_backtest.sh \
  --workflow ./workflow.json --execution ./execution.json \
  --instrument ./instrument.json --symbol QQQ --timeframe 5m \
  --start 2025-01-02T14:30:00Z --end 2025-01-02T21:00:00Z \
  --context-start 2024-12-31T20:50:00Z \
  --data-root ./data/market-data --output ./output/local-result.json
```

这三个 JSON 必须符合[离线回放合同与示例](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-user-replay.md)：明确初始资金、整数数量、真实费用 profile、滑点、成交模型、资产乘数、Risk / EE 和期末平仓；不提供空成本默认收益。时间须带时区，开始含、结束不含，`context-start` 是固定因果起点。输入和行情只读挂载，回测禁用网络，仅输出目录可写；输出文件必须尚不存在。

当前 CLI 支持有限的单资产／单周期、向量化原生 workflow，不支持的 ML、有状态、多资产等输入会明确拒绝。输出包含成交、费用、源文件哈希和执行身份，标记为 `LOCAL_USER`，不自动成为 Studio Audit 认证证据。Studio 派发的任务使用自身校验过的冻结数据块；选择本地 worker 不会自动改用这里的 Parquet。接入 Studio 研究环境见[本地研究运行说明](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-research-runtime.md)。

### 如何获得本地模拟

| 方式 | 操作方法 | 数据与结果含义 |
| --- | --- | --- |
| 离线合成回放 | 在已安装 Shared SDK 及离线依赖的 Python 环境运行下方示例 | 自动生成测试 K 线及完整输入，不需要数据商或 broker；仅验证回放链路 |
| Sim 运行时 | 完成交易组件安装，在安装器中选择 `sim` profile，或通过控制台券商选择器切换到已配置的 Sim；从 SPEC Runtime 明确部署／启动策略 | 本地合成行情与成交，经账户、订单、风控等实际服务链路运行；不是历史行情回测，也不是券商 Paper |
| 券商 Paper／Demo | 在安装器配置已支持的 IBKR Paper、Alpaca Paper 或 OKX Demo profile，满足相应连接与数据权限后使用 | 使用对应券商的模拟账户和行情能力；支持范围见上方交付矩阵 |

可在 **SDK Python 环境**执行的合成示例（不在任意未安装依赖的 Python 中直接运行）：

```bash
python -m ati_shared_sdk.common.historical_runtime.local_example --directory ./replay-example
python -m ati_shared_sdk.common.historical_runtime.local_cli \
  --workflow ./replay-example/workflow.json --execution ./replay-example/execution.json \
  --instrument ./replay-example/instrument.json --symbol QQQ --timeframe 5m \
  --start 2025-01-02T14:30:00Z --end 2025-01-02T21:00:00Z \
  --context-start 2024-12-31T20:50:00Z \
  --data-root ./replay-example/data --output ./replay-example/result.json
```

使用尚不存在的示例目录；生成的是合成数据，示例收益不能用作真实市场绩效证据。Sim 的初始资金、佣金、滑点及随机种子由 `BROKER_RUNNER_SIM_*` 配置控制，修改前检查当前安装配置，研究计划与交易启动分别操作。

## 为什么使用 ATI Studio？

[产品网站](https://ati.broyustudio.com/)强调：**先判断策略是否值得继续研究，再决定是否值得投入资金。** Studio 将规则、Pine Script 或支持的策略输入组织成可复查的过程：明确策略定义、检查假设、验证信号和基准系统、研究受控修改，并评估稳健性与局限。

- **Designer / Canvas：**可视化策略创建与编辑属于 Studio。本地创作目标采用模板、兼容策略包、基础输入和用户自己的工具。
- **Audit 与优化：**保留版本、假设、成本、失败实验和验证证据，不只展示最高回测收益。
- **Agent 研究：**Studio 研究 MCP 让获授权的 Agent 编排已支持的策略生成与验证，权限以已发布套餐和配置为准。
- **使用自己的算力和 Agent：**在已支持任务中，本地计算与自有 Agent 不消耗对应的平台计算／AI credits；平台 AI 和托管计算另行计量，第三方模型和行情费用由用户承担。

参阅[策略 Audit](https://ati.broyustudio.com/strategy-audit)、[Studio 介绍](https://ati.broyustudio.com/strategy-studio)和[当前套餐](https://ati.broyustudio.com/pricing)。Studio 订阅与 Trader 商业许可授予不同的权益。

## 安装

交易端安装范围包含 Docker 中的交易工作台、Broker Runner、账户、订单、行情、风控、SPEC、筛选器和审计。Redis 和 MariaDB 由安装器一并启动。watchdog 和 ATI Options 单独维护。首次体验请选择交易端与 Sim，并使用本机账号登录。

ATI 交易系统的一键安装入口是 [winglight/algo-trader-ib](https://github.com/winglight/algo-trader-ib)，在终端执行：

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/winglight/algo-trader-ib/main/scripts/install.sh)"
```

macOS、Linux 用户在系统终端执行；Windows 用户在 WSL 的 Linux 终端执行。Docker、适配器与配置要求见安装器仓库说明。

需要先检查安装脚本时，可以克隆安装器：

```bash
git clone https://github.com/winglight/algo-trader-ib.git
cd algo-trader-ib
./setup_and_run.sh
```

运行前请阅读安装说明并检查配置。已发布镜像和当前源码分支可能不同，源码公开准备不会自动移除现有安装器的要求。

### 从源码构建 Docker 镜像

在同一目录下检出 Trader、Shared SDK 和安装器。请使用发布清单中对应的源码提交，
并以 Trader 提交锁定的版本检出 Console 与 Broker adapters 子模块。

```bash
git clone --recurse-submodules https://github.com/winglight/algo-trader.git
git clone https://github.com/winglight/ati-shared-sdk.git
git clone https://github.com/winglight/algo-trader-ib.git
cd algo-trader
docker buildx bake --allow=fs.read=../ati-shared-sdk -f docker/docker-bake.trader.hcl --load
cd ../algo-trader-ib
./setup_and_run.sh --local-images local --components trading --no-studio-connect \
  --enabled-adapters sim --initial-adapter sim
```

Bake 从固定的 Python 基础镜像构建交易端镜像，结果保存在本机 Docker。登录地址默认为
`http://127.0.0.1:5173`。首次安装仍需取得 Redis、MariaDB 和构建依赖。
发布前的匿名检出和多架构验收以发行清单为准。

## 视频教程

以下产品介绍与教程提供中英文版本，更多视频请查看[官网资源库](https://ati.broyustudio.com/resources)。

| 教程 | 中文 | English |
| --- | --- | --- |
| **ATI Trader：让你的交易想法开始运行** | [观看](https://youtu.be/dBAAlXdt4Ms) | [Watch](https://youtu.be/tzxKr1-PdRw) |
| 第一次使用 Studio | [观看](https://www.youtube.com/watch?v=cq6NVFWaqf8) | [Watch](https://www.youtube.com/watch?v=D6GvucbvlsE) |
| MCP：从灵感到研究证据 | [观看](https://www.youtube.com/watch?v=Ymm1XCHkg1g) | [Watch](https://www.youtube.com/watch?v=BN75Ad_sccQ) |
| Runtime 自选与多周期图表 | [观看](https://www.youtube.com/watch?v=4BDUtnEewzg) | [Watch](https://www.youtube.com/watch?v=xwGZccxJASE) |
| Runtime 盈亏与成交明细 | [观看](https://www.youtube.com/watch?v=YlqJIfteSYA) | [Watch](https://www.youtube.com/watch?v=5kuDIe7isKU) |
| 优化前理解 Audit 的 STOP | [观看](https://www.youtube.com/watch?v=m0PF7yp6ho8) | [Watch](https://www.youtube.com/watch?v=M7wuG5fHNFI) |

**安装与升级：** 环境准备、券商配置及版本更新请参阅[安装器指南](https://github.com/winglight/algo-trader-ib)。

两支待录制教程的完整脚本已提供：[Docker 安装与首次登录](docs/tutorials/trader-install-first-login-recording.md) · [ATI交易系统使用教程](docs/tutorials/trader-workflow-recording.md)。脚本包含逐段画面、旁白和章节时间；录制稿不代表视频已经上线。

## 源码范围与商业授权

[ATI交易系统源码开放声明](docs/release-statement.md)

计划公开的范围包括本地运行系统、控制台、共享执行组件和已审查的 Worker／连接器。Studio 商业 Web 应用、Designer / Canvas、内部研究编排、私有部署资料和内部文档不在公开范围内。组件分离与发布审查仍在进行，仓库可见性不代表发布验收通过。

ATI 自有代码已确认的发布政策：

| 用途 | 政策 |
| --- | --- |
| 个人学习、修改、研究，使用本人资金和账户交易 | 个人自用免费，包括自有账户交易获利 |
| 机构内部生产研究、企业资金自营 | 需要单独商业授权 |
| 对外托管、白标、商业再分发或嵌入商业产品 | 需要服务商／OEM 授权 |

这是**附带商业使用限制的源码公开模式（source-available）**，不属于允许任意商用的 OSI 开源许可。本版本明确按该许可提供的 ATI 自有代码适用正式的 [ATI Source Available License 1.0](LICENSE)，并提供[中文全文](LICENSE.zh-CN.md)。本文为政策摘要，具体权利与条件以许可证正文为准。第三方组件和已授权历史版本遵循各自适用条款；用户原创策略和数据不会因该政策转归 ATI。

已有独立授权的 broker SDK 与适配器子模块保留各自适用的 Apache-2.0 条款，见[许可例外](LICENSE-EXCEPTIONS.md)。新构建的 Docker 镜像会在 `/usr/share/licenses/ati` 中包含许可文件；发布许可证不代表已发布新镜像或完成安装验收。

商业许可及部署服务请通过[官方支持页](https://ati.broyustudio.com/support)咨询。Studio 订阅不自动包含 Trader OEM 许可，Trader 商业许可也不自动包含 Studio 或 credits。

## 后续开发计划

已勾选项目对应当前源码能力；未勾选项目为开发方向，不承诺固定日期。实际安装功能以所选版本为准：

- [x] 为适用代码发布正式 ATI Source Available License 1.0 及中文全文。
- [ ] 完成公开组件分离和干净环境源码安装验收。
- [x] 支持本地独立使用，保留本地登录与权限控制，并可按需连接 Studio。
- [ ] 补齐基础自建策略生成、校验、打包与导入，不提供本地 Designer / Canvas。
- [ ] 扩展独立回测／历史模拟和 ML 推理兼容范围。
- [x] 统一本地 AI 配置与 MCP 入口、客户端授权及持久任务恢复。
- [ ] 在 Studio 产品化持续复验和研究—运行反馈；先验证团队需求，再扩展协作。
- [ ] 录制中英文安装、升级教程。

历史、模拟和 AI 生成结果是研究证据，不保证未来收益。请阅读[负责任使用说明](https://ati.broyustudio.com/responsible-use)，优先使用受支持的观察模式。

### 本地 AI Provider：Codex / Claude

运行[一键安装器](https://ati.broyustudio.com/local-runtime#local-agent-setup)，在同一套安装中选择交易端与本地 Agent（Codex 或 Claude Code）。按提示登录并等待 Agent 上线。在 ATI交易系统的 AI Provider 弹窗选中 `Local Agent` 和安装时选定的模型，测试连接后保存。交易端通过安装器配置的私有 Unix socket 请求单次推理，不需要填写桥接地址或令牌，Agent 容器也不开放额外端口。

同一个 Agent 也可以在 ATI策略研究中代替平台 AI：打开「执行设置」，选择「本地 AI」及已上线的 Agent 设备。模型和 CLI 费用由相应服务商结算。保存 Provider 设置不会启动研究或交易。
