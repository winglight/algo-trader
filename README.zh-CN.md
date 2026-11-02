# ATI Local Runtime · 本地交易运行系统

**用证据研究策略，在自己的环境中观察策略如何执行。**

[English](README.md) · [简体中文](README.zh-CN.md) · [产品网站](https://ati.broyustudio.com/) · [进入 Studio](https://ati-studio.broyustudio.com/) · [一键安装](https://github.com/winglight/algo-trader-ib) · [视频资源](https://ati.broyustudio.com/resources)

ATI Local Runtime 是 **Algo Trader Intelligence** 的本地执行部分，提供策略包运行、账户、订单、行情、风控、退出规则、绩效报告和浏览器控制台。它通过 Shared SDK 与研究工具共用策略执行语义。

**当前处于源码公开准备阶段。** 已发布安装器仍可能要求账户绑定和会员权益。个人独立使用、完整的自建策略包导入、移除商业会员运行门禁，属于发布目标，不能把本文更新理解为这些改造已经完成。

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
| 期权交易 | 期权链与报价、模型估值、Greeks／敞口、组合准备、执行记录及复查 | **实验性：完整期权交易流程尚未完成全面测试** |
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

源码公开不会自动开启实盘。选择市场和券商前，请查看[适配器兼容矩阵](https://github.com/winglight/algo-trader-broker-adapters)。期权、ML 和多腿交易需分别完成能力检查与端到端验收。

## 为什么使用 ATI Studio？

[产品网站](https://ati.broyustudio.com/)强调：**先判断策略是否值得继续研究，再决定是否值得投入资金。** Studio 将规则、Pine Script 或支持的策略输入组织成可复查的过程：明确策略定义、检查假设、验证信号和基准系统、研究受控修改，并评估稳健性与局限。

- **Designer / Canvas：**可视化策略创建与编辑属于 Studio。本地创作目标采用模板、兼容策略包、基础输入和用户自己的工具。
- **Audit 与优化：**保留版本、假设、成本、失败实验和验证证据，不只展示最高回测收益。
- **Agent 研究：**Studio 研究 MCP 让获授权的 Agent 编排已支持的策略生成与验证，权限以已发布套餐和配置为准。
- **使用自己的算力和 Agent：**在已支持任务中，本地计算与自有 Agent 不消耗对应的平台计算／AI credits；平台 AI 和托管计算另行计量，第三方模型和行情费用由用户承担。

参阅[策略 Audit](https://ati.broyustudio.com/strategy-audit)、[Studio 介绍](https://ati.broyustudio.com/strategy-studio)和[当前套餐](https://ati.broyustudio.com/pricing)。Studio 订阅与 Trader 商业许可授予不同的权益。

## 安装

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

### 开发者源码

控制台是独立子模块；Shared SDK 和 Worker 项目是相邻的独立仓库，不应复制到本仓库。Python 依赖见 `requirements.txt`，前端构建命令见[前端 README](https://github.com/winglight/ati-frontend#readme)。

```bash
git clone --recurse-submodules https://github.com/winglight/algo-trader.git
```

普通用户以已审查安装器为入口。完整、独立的源码构建流程仍属于公开发布验收工作。

## 视频教程

下列中英文视频已列在[官网资源库](https://ati.broyustudio.com/resources)：

| 教程 | 中文 | English |
| --- | --- | --- |
| 第一次使用 Studio | [观看](https://www.youtube.com/watch?v=cq6NVFWaqf8) | [Watch](https://www.youtube.com/watch?v=D6GvucbvlsE) |
| MCP：从灵感到研究证据 | [观看](https://www.youtube.com/watch?v=Ymm1XCHkg1g) | [Watch](https://www.youtube.com/watch?v=BN75Ad_sccQ) |
| Runtime 自选与多周期图表 | [观看](https://www.youtube.com/watch?v=4BDUtnEewzg) | [Watch](https://www.youtube.com/watch?v=xwGZccxJASE) |
| Runtime 盈亏与成交明细 | [观看](https://www.youtube.com/watch?v=YlqJIfteSYA) | [Watch](https://www.youtube.com/watch?v=5kuDIe7isKU) |
| 优化前理解 Audit 的 STOP | [观看](https://www.youtube.com/watch?v=m0PF7yp6ho8) | [Watch](https://www.youtube.com/watch?v=M7wuG5fHNFI) |

**安装 YouTube 教程待录制。** 中英文安装及升级视频发布前，请使用上方文字安装说明。

## 源码范围与商业授权

计划公开的范围包括本地运行系统、控制台、共享执行组件和已审查的 Worker／连接器。Studio 商业 Web 应用、Designer / Canvas、内部研究编排、私有部署资料和内部文档不在公开范围内。组件分离与发布审查仍在进行，仓库可见性不代表发布验收通过。

ATI 自有代码已确认的发布政策：

| 用途 | 政策 |
| --- | --- |
| 个人学习、修改、研究，使用本人资金和账户交易 | 个人自用免费，包括自有账户交易获利 |
| 机构内部生产研究、企业资金自营 | 需要单独商业授权 |
| 对外托管、白标、商业再分发或嵌入商业产品 | 需要服务商／OEM 授权 |

这是**附带商业使用限制的源码公开模式（source-available）**，不属于允许任意商用的 OSI 开源许可。正式根许可证文本尚待发布；本文说明发布政策，不能替代正式许可或额外授予权利。第三方组件和已授权历史版本遵循各自适用条款；用户原创策略和数据不会因该政策转归 ATI。

商业许可及部署服务请通过[官方支持页](https://ati.broyustudio.com/support)咨询。Studio 订阅不自动包含 Trader OEM 许可，Trader 商业许可也不自动包含 Studio 或 credits。

## 后续开发计划

以下为开发方向，不代表已经交付，也不承诺固定日期：

- [ ] 完成公开组件分离、正式许可证和干净环境源码安装验收。
- [ ] 移除个人本地独立使用的商业会员门禁，保留安全认证与可选 Studio 连接。
- [ ] 补齐基础自建策略生成、校验、打包与导入，不提供本地 Designer / Canvas。
- [ ] 扩展独立回测／历史模拟和 ML 推理兼容范围。
- [ ] 完成受支持数据与券商组合下的期权端到端验证，再扩展交付声明。
- [ ] 统一 AI / MCP 入口、权限及持久任务恢复。
- [ ] 在 Studio 产品化持续复验和研究—运行反馈；先验证团队需求，再扩展协作。
- [ ] 录制中英文安装、升级教程。

历史、模拟和 AI 生成结果是研究证据，不保证未来收益。请阅读[负责任使用说明](https://ati.broyustudio.com/responsible-use)，优先使用受支持的观察模式。
