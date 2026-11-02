# ATI Local Runtime

**Research a strategy with evidence. Observe its execution in your own environment.**

[English](README.md) · [简体中文](README.zh-CN.md) · [Website](https://ati.broyustudio.com/) · [Open Studio](https://ati-studio.broyustudio.com/) · [One-line install](https://github.com/winglight/algo-trader-ib) · [Videos](https://ati.broyustudio.com/resources)

ATI Local Runtime is the execution component of **Algo Trader Intelligence**: strategy packages, accounts, orders, market data, risk controls, exit rules, performance reports, and a browser console. It shares execution semantics with ATI's research tools through the Shared SDK.

**Publication preparation:** the source distribution and licensing transition are in progress. Current installers can still require account binding and membership capabilities. Fully independent personal use, self-authored package import, and removal of commercial runtime gates are release goals, not completed changes announced by this README.

## The ATI ecosystem

| Repository / product | Role |
| --- | --- |
| **[algo-trader](https://github.com/winglight/algo-trader)** | Local execution services and runtime integration; this repository |
| [ati-frontend](https://github.com/winglight/ati-frontend) | React / TypeScript console; checked out as the independent `frontend` Git submodule |
| [ati-shared-sdk](https://github.com/winglight/ati-shared-sdk) | Shared strategy contracts, indicators, execution, risk, exits, and historical replay |
| [ati-worker-orchestrator](https://github.com/winglight/ati-worker-orchestrator) | Task placement, workers, leases, local connectors, and Agent adapters |
| [algo-trader-ib](https://github.com/winglight/algo-trader-ib) | User-facing installer, release images, and platform-specific setup instructions |
| [Broker adapters](https://github.com/winglight/algo-trader-broker-adapters) | Reviewed broker integrations and their compatibility matrix |
| [ATI Studio](https://ati.broyustudio.com/strategy-studio) | Commercial strategy design, Audit, research, validation, and optimization workspace |

## Architecture

```mermaid
flowchart LR
    Author[Your strategy code or AI Agent] --> Package[Versioned strategy package]
    Studio[ATI Studio: design and research] --> Package
    Package --> Runtime[Local strategy runtime]
    Console[ATI browser console] <--> Runtime
    SDK[Shared SDK: signals, risk, exits and replay] --> Runtime
    Runtime --> Runner[Broker Runner]
    Runner <--> Adapter[Configured broker adapter]
    Runtime --> Evidence[Orders, events and reports]
    Evidence -. optional research feedback .-> Studio
    Worker[Local worker and Agent connector] -. supported research jobs .-> SDK
```

Broker Runner owns the active broker connection and execution routing. Research, package import, and an Agent connection do not independently authorize trading. The diagram shows product responsibilities, not deployment topology.

## Capabilities and current scope

| Capability | What is available | Boundary |
| --- | --- | --- |
| Strategy SPEC | Versioned packages, validation, runtime state, risk and exit configuration | Package compatibility and current signature / trust checks still apply |
| ML strategies | Portable model packages and local inference integration; candidate filtering, signal scoring, and target-position contracts | Supported model / feature contracts only; inference sidecar currently admits SHADOW / PAPER |
| Options | Chain and quote inspection, model-based valuation, Greeks / exposure, combination preparation, execution records and review | **Experimental: the complete options trading workflow has not been fully tested** |
| Strategy optimization | Performance evidence, candidate / configuration review, local replay and a research-feedback loop | Scientific research and validation are coordinated with Studio; changes do not imply automatic live deployment |
| MCP and AI Agents | Authenticated local tools, stdio bridge, and Studio research integration | Tool scopes and configured controls apply; Local MCP and Studio research MCP are different services |
| Historical validation | Shared replay semantics and supported local replay tools | The current offline CLI supports a limited single-asset / single-timeframe subset; it does not cover every ML, stateful or multi-asset workflow |
| Operations | Accounts, positions, orders, charts, alerts, PnL Calendar and strategy reports | Availability follows the installed version, adapter, data and current authorization |

### Broker delivery matrix

| Profile | Reviewed public scope |
| --- | --- |
| Sim | Local synthetic market / fill simulation; no broker connection |
| IBKR | Paper profile; requires the user's IB Gateway and data permissions |
| Alpaca | Paper equities / ETFs within the adapter's supported order and quantity scope |
| CCXT / OKX | Guarded OKX Demo spot and USDT perpetual scope |
| ProjectX / Topstep | Controlled dry-run / read-only scope |

Source availability does not enable live execution. Consult the [adapter repository](https://github.com/winglight/algo-trader-broker-adapters) before choosing a broker or market. Options, ML and multi-leg features require their own compatibility and end-to-end acceptance checks.

## Why use ATI Studio?

The [product website](https://ati.broyustudio.com/) describes ATI's central question: **is a strategy worth further research before committing capital?** Studio turns rules, Pine Script or supported strategy inputs into a reviewable research process: clarify the definition, examine the hypothesis, test signals and a baseline, investigate controlled changes, and review robustness and limitations.

- **Designer / Canvas:** visual strategy creation and editing belong to Studio. The intended local authoring experience uses templates, compatible packages, basic inputs and your own tools.
- **Audit and optimization:** preserve strategy versions, assumptions, costs, failed experiments and evidence instead of selecting only the highest backtest return.
- **Agent research:** Studio research MCP lets an authorized Agent coordinate supported strategy-generation and validation work. Access follows the published subscription and permissions.
- **Your compute and Agent:** supported local compute and self-provided Agent execution avoid the corresponding ATI compute / AI credits. Platform AI and hosted compute are metered separately; third-party model and data fees remain your responsibility.

See [Strategy Audit](https://ati.broyustudio.com/strategy-audit), [Studio](https://ati.broyustudio.com/strategy-studio), and [current plans](https://ati.broyustudio.com/pricing). Studio subscriptions and Trader commercial licenses purchase different rights.

## Installation

Install the ATI trading system with the one-line installer from [winglight/algo-trader-ib](https://github.com/winglight/algo-trader-ib):

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/winglight/algo-trader-ib/main/scripts/install.sh)"
```

Run it in a macOS or Linux terminal, or a WSL Linux terminal on Windows. Docker setup, supported adapters and configuration requirements are documented in the installer repository.

For an inspectable installer checkout:

```bash
git clone https://github.com/winglight/algo-trader-ib.git
cd algo-trader-ib
./setup_and_run.sh
```

Read the installer instructions and review its configuration before running it. Released images can differ from the current source branch. The source-publication transition does not remove requirements from an already published installer.

### Developer checkout

The console is a separate submodule. The Shared SDK and worker project are independent sibling repositories, not code to copy into this repository. Python dependencies are declared in `requirements.txt`; frontend commands live in its [README](https://github.com/winglight/ati-frontend#readme).

```bash
git clone --recurse-submodules https://github.com/winglight/algo-trader.git
```

The reviewed installer is the user entrypoint. A clean, fully independent source-build workflow remains part of the publication roadmap.

## Watch and learn

These bilingual videos are listed in the [official resource library](https://ati.broyustudio.com/resources):

| Tutorial | English | 简体中文 |
| --- | --- | --- |
| First Studio session | [Watch](https://www.youtube.com/watch?v=D6GvucbvlsE) | [观看](https://www.youtube.com/watch?v=cq6NVFWaqf8) |
| MCP: ideas to research evidence | [Watch](https://www.youtube.com/watch?v=BN75Ad_sccQ) | [观看](https://www.youtube.com/watch?v=Ymm1XCHkg1g) |
| Runtime watchlists and multi-timeframe charts | [Watch](https://www.youtube.com/watch?v=xwGZccxJASE) | [观看](https://www.youtube.com/watch?v=4BDUtnEewzg) |
| Runtime PnL and trade details | [Watch](https://www.youtube.com/watch?v=5kuDIe7isKU) | [观看](https://www.youtube.com/watch?v=YlqJIfteSYA) |
| Understand an Audit STOP before optimizing | [Watch](https://www.youtube.com/watch?v=M7wuG5fHNFI) | [观看](https://www.youtube.com/watch?v=m0PF7yp6ho8) |

**Installation YouTube tutorials: planned, not yet recorded.** Use the written installation guide above until the English and Chinese recordings are published.

## Source scope and commercial authorization

The intended public scope covers the local runtime, console, shared execution components, and reviewed worker / connector components. Studio's commercial web application, Designer / Canvas, internal research orchestration, private deployment material and internal documents are outside that scope. Repository publication and component separation are still being reviewed; visibility is not a release certification.

ATI's confirmed release policy for its own code is:

| Use | Policy |
| --- | --- |
| Individual learning, modification, research and trading with your own funds / accounts | Free personal use, including profits from your own trading |
| Institutional production research or proprietary trading | Separate commercial authorization required |
| Hosted services for others, white-label products, commercial redistribution or embedding | Separate service-provider / OEM authorization required |

This is **source-available with commercial-use restrictions**, not an OSI open-source license allowing unrestricted commercial use. The definitive root license text is still pending publication; this README states the intended policy and does not replace that license or grant additional rights. Third-party components and previously licensed versions keep their applicable terms. User-authored strategies and user data are not transferred to ATI by this policy.

For licensing and deployment-service inquiries, use [official support](https://ati.broyustudio.com/support). A Studio subscription does not automatically grant a Trader OEM license, and a Trader license does not automatically include Studio or credits.

## Roadmap

The following are development directions, not shipped features or delivery-date commitments:

- [ ] Finish public-component separation, definitive licensing and clean-source installation validation.
- [ ] Remove commercial membership gates from independent personal local use while preserving local authentication and optional Studio connectivity.
- [ ] Complete basic self-authored strategy generation, validation, packaging and import without a local Designer / Canvas.
- [ ] Broaden independent replay / simulation coverage and ML inference compatibility.
- [ ] Complete options end-to-end validation across supported data and broker profiles before expanding delivery claims.
- [ ] Unify AI / MCP entrypoints, permissions and durable task recovery.
- [ ] Productize recurring strategy revalidation and research-to-runtime feedback in Studio; validate team workflows before expanding them.
- [ ] Record English and Chinese installation / upgrade videos.

Historical, simulated and AI-generated results are research evidence, not guarantees of future returns. Review the [responsible-use guidance](https://ati.broyustudio.com/responsible-use) and use the supported observation modes first.
