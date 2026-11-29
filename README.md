# ATI Trading System · Local Runtime

Product names: **ATI Trading System** (English) / **ATI交易系统** (Chinese). Cloud Studio is a separate product: ATI Strategy Studio / ATI策略研究. Local Runtime and SDK identify components.

**Research a strategy with evidence. Observe its execution in your own environment.**

[English](README.md) · [简体中文](README.zh-CN.md) · [Website](https://ati.broyustudio.com/local-runtime) · [Open Studio](https://ati-studio.broyustudio.com/) · [One-line install](https://github.com/winglight/algo-trader-ib) · [Videos](https://ati.broyustudio.com/resources)

ATI Local Runtime is the execution component of **ATI Trading System**: strategy packages, accounts, orders, market data, risk controls, exit rules, performance reports, and a browser console. It shares execution semantics with ATI's research tools through the Shared SDK.

## Watch the introduction

[![ATI Trader — Put your trading ideas to work (English)](https://i.ytimg.com/vi/tzxKr1-PdRw/maxresdefault.jpg)](https://youtu.be/tzxKr1-PdRw)

**[Watch in English](https://youtu.be/tzxKr1-PdRw) · [观看中文版](https://youtu.be/dBAAlXdt4Ms)**

Turn your trading ideas into strategies with AI and agents, then manage execution with flexible risk controls.

**Version compatibility:** This README describes the current source. Installed features depend on the runtime image and component versions; use the [installer guide](https://github.com/winglight/algo-trader-ib) and the release manifest for the version you run.

## Independent local use

Run locally with your own account, without requiring a Studio membership. Local services remain available if Studio expires, disconnects, or is unbound. Connect Studio when you need its research and cloud services; local login, user permissions, and trading controls remain in effect.

The console offers an optional **14-day free Studio membership trial**, once for an eligible account; existing membership/trial dates are preserved. No credits are included. Platform AI and cloud compute remain separately metered; local replay does not consume ATI credits.

In SPEC Runtime, choose **User-created strategy** to import a locally authored rule or Agent package. Structural, content-hash and execution-capability checks remain enforced; the package is marked `LOCAL_USER`, and import never deploys or starts trading. Signed releases retain signature verification. Independent ML import is outside this rule / Agent package import path. Designer / Canvas remains in Studio.

Historical backtest and simulation use the same shared replay kernel. In the installer repository, use `bash scripts/run_local_backtest.sh ...` or `bash scripts/run_local_simulation.sh ...` with the [explicit offline replay contract](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-user-replay.md). Simulation here means historical bar replay, with the same supported single-asset/timeframe limitations; it is not live paper trading or a Studio-certified research result.


## AI and Agent integration

Bring your own AI provider or Agent. Open **AI** beside **PnL** in the top bar to configure the local AI provider, find the MCP address, and manage client authorizations. Connect a compatible client to work with the local tools available to your account.

The `/automation/mcp` endpoint uses local-account OAuth / PKCE. Research authorization does not grant trading, connection-switching, or Options permissions. Grants can be revoked and do not expand automatically. For stdio, use an explicitly authorized private credential file. Native strategy import, start/stop, and replay retain idempotent receipts; unknown outcomes are not automatically replayed.

See the [local AI / MCP guide](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-ai-mcp.md) for setup. Bounded native rule backtests/simulations produce `LOCAL_USER` evidence; full ML research keeps its existing research executor.


## Contents

- [Watch the introduction](#watch-the-introduction)
- [Independent local use](#independent-local-use)
- [AI and Agent integration](#ai-and-agent-integration)
- [The ATI ecosystem](#the-ati-ecosystem)
- [Architecture](#architecture)
- [Capabilities and current scope](#capabilities-and-current-scope)
  - [Broker delivery matrix](#broker-delivery-matrix)
- [Runtime containers and module responsibilities](#runtime-containers-and-module-responsibilities)
- [Pages, dialogs, and daily workflows](#pages-dialogs-and-daily-workflows)
  - [Main dialogs and side panels](#main-dialogs-and-side-panels)
  - [How Screeners, performance, PnL, and Reports connect](#how-screeners-performance-pnl-and-reports-connect)
- [Cross-cutting services and local data](#cross-cutting-services-and-local-data)
  - [Unified logs, events, and diagnostics](#unified-logs-events-and-diagnostics)
  - [Redis caches and the MariaDB ledger](#redis-caches-and-the-mariadb-ledger)
  - [Data directories and configuration](#data-directories-and-configuration)
  - [Download data and run a local backtest](#download-data-and-run-a-local-backtest)
  - [Local simulation options](#local-simulation-options)
- [Why use ATI Studio?](#why-use-ati-studio)
- [Installation](#installation)
  - [Build the Docker images from source](#build-the-docker-images-from-source)
- [Watch and learn](#watch-and-learn)
- [Source scope and commercial authorization](#source-scope-and-commercial-authorization)
- [Roadmap](#roadmap)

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

## Runtime containers and module responsibilities

The table follows this repository's [source Compose](docker/docker-compose.yml). Ports are written as host → container. User installations follow the [installer Compose](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.yml); source, released images, and the older [GHCR Compose](docker/docker-compose.ghcr.yml) do not contain identical service sets.

| Compose service | Port | Responsibility |
| --- | --- | --- |
| `frontend` | `5173 → 80` | Nginx serves the React console and proxies API / WebSocket traffic |
| `backend` | `8000 → 8000` | Browser API gateway: authentication, authorization, configuration, service discovery, and aggregation of business-service APIs |
| `broker-runner-service` | `8115 → 8115` | Owns broker profiles, adapters, connections, market subscriptions, and order execution routing, including Sim |
| `account-service` | `8100 → 8100` | Account balances, assets, positions, and watchlists for the current broker account |
| `orders-service` | `127.0.0.1:8101 → 8101` | Orders, fills, trade records, fees, and the PnL ledger; routes execution through Broker Runner |
| `market-data-service` | `8102 → 8102` | Quotes, bars, depth, and historical data; subscriptions, Redis hot caches, and local Parquet persistence |
| `risk-service` | `8103 → 8103` | Account / strategy risk evaluation, entry constraints, exit conditions, and risk-control APIs |
| `audit-service` | `8109 → 8109` | Runtime events, execution-funnel analysis, issues, and diagnostics for the local Audit page |
| `strategy-spec-service` | `8114 → 8114` | Strategy-package import and validation, versions, deployments, execution, performance, combination reports, and optimization tasks |
| `screeners-service` | `8116 → 8116` | Scan configuration, scheduling, candidate results, and logs; connects configured actions to watchlists and strategy deployments |
| `ml-inference-runtime` | Container network only: `8120` | Isolated model inference with read-only code mounts; no broker, order, Redis, or database credentials; currently accepts SHADOW / PAPER |

Supporting dependencies and optional components are defined separately from the source Compose above:

| Container / component | Where it is defined | Purpose |
| --- | --- | --- |
| `redis` | Installer [middleware Compose](https://github.com/winglight/algo-trader-ib/blob/main/middle/docker-compose.yml), container port `6379` | Market-data hot caches, event Pub/Sub, service registration, and some runtime coordination state |
| `mariadb` | Same middleware Compose, container port `3306` | Durable business records: account configuration, orders / fills, strategy deployments, and reports |
| `ib-gateway` | Middleware Compose, `ib` profile | IBKR Paper login and API access; unnecessary for Sim or other brokers |
| `trading-connector` / `research-worker` | Installer [Trading connector](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.trading-connector.yml) / [Research Compose](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.research.yml) | Studio environment connectivity, capability advertisement, and supported research execution; the installer manages identity and component handoff |
| `local-tools` | Installer [Local tools Compose](https://github.com/winglight/algo-trader-ib/blob/main/docker-compose.local-tools.yml) | Temporary offline data / replay tools invoked by a command, not a persistent trading service |

Source Compose requires the external `stack` network and separately configured Redis / MariaDB. Screeners appear in source and current installer configuration but are absent from this repository's older GHCR Compose. The ML sidecar is a separate execution dependency. Check the selected version's images, configuration, and actual health status.

Inspect without starting services: in this repository, run `docker compose -f docker/docker-compose.yml ps -a`; in the installer directory, run `docker compose -f docker-compose.yml ps -a` and `docker compose -f middle/docker-compose.yml ps -a`. Connectors / research components in other Compose projects require their own Compose files and environment configuration.

## Pages, dialogs, and daily workflows

The default console address is `http://localhost:5173`. Routes below follow the [frontend router](https://github.com/winglight/ati-frontend/blob/main/src/router/index.tsx). Availability depends on the installed version, account, adapter capabilities, and authorization.

| Page / route | What it does |
| --- | --- |
| Dashboard `/` | Daily monitoring: account / positions, orders, watchlists and charts, market monitor, SPEC strategies, Screeners, and exit-engine overview; cards open order entry, details, performance, and configuration dialogs |
| PnL Calendar `/pnl-calendar` | Daily PnL, statistics, and charts; strategy / symbol filters, daily trades and logs, and a sharing view; distinguishes no matching trades from unavailable data |
| Reports `/reports` | Three tabs: **Account** aggregates actual performance and strategy attribution by day / week / month / year; **Combinations** examines historical Screener × strategy-version behavior; **Optimization** manages assessments, research plans, and decisions using frozen fill / configuration evidence |
| SPEC Runtime `/strategies` | Local packages, versions, Cloud workflow import, deployments, runtime diagnostics, and performance; create / import / edit through dialogs, with explicit deployment start / stop actions |
| Orders `/orders` | Browse orders and execution status, inspect order / fill details, and perform operations allowed by the current order state |
| Risk Rules `/risk-rules` | Inspect and manage risk rules, conditions, thresholds, and scope through detail / edit dialogs |
| Exit Engine `/exit-engine` | Exit rules, strategy bindings, runtime status, and supported stop-loss / take-profit behavior |
| Audit `/audit` | Local events, issues, execution funnel, explanations, and diagnostic tools for market data → strategy → risk → orders; a different responsibility from Studio's strategy-research Audit |
| Logs `/logs` | Filter runtime logs by module, level, and other criteria; inspect structured events and trace service / trading problems |
| Settings `/settings` | System information and service status, with role-dependent administration; everyday configuration also opens from the top bar |
| Docs `/docs` | API documentation and usage information, an API operation explorer, and WebSocket debugging tools |
| Mobile `/mobile` | Compact account, trading, strategy, and screener monitoring with related actions |
| Login `/login`, Onboarding `/onboarding` | Sign-in, consent, environment binding, and activation required by the installed version |

### Main dialogs and side panels

| Entry point | Contents and effect |
| --- | --- |
| Dashboard SPEC card → Performance | Strategy-package aggregates for a selected day / week / month / year: net PnL, realized PnL, commission, trades, filled orders, win rate, maximum drawdown, and Sharpe, with sorting; its scope differs from account totals and individual deployment details |
| Strategy → Details | Version, deployment, parameters, and runtime evidence; ML packages have corresponding model / runtime details |
| Screener → Add / Details | Wizard for basics, scan fields, and optional actions; detail tabs cover overview, candidates, logs, configuration, and actions, including historical dates, watchlist additions, and candidate strategy-deployment preparation; scanning and trading actions have separate controls |
| Account / top bar → Broker accounts and risk | Available broker profiles, account modes, order preferences, and account risk; relevant checks and confirmation appear before switching |
| SPEC card → AI Provider | Configure the model service and connection used by local Agent strategies and inspect configuration status; strategy startup still requires its own preflight |
| Order entry / Details | Enter parameters, review the summary, and submit; inspect order, fill, and execution state |
| Risk / exit settings | Rule inspection / editing, global risk, and supported deployment Risk / EE thresholds affecting subsequent checks and exits |
| Top bar → Market Data | Subscriptions, caches, and available historical-backfill controls; the **Local bars** tab only reads file coverage and offers scripts / guides, never receiving provider keys or starting local-file downloads |
| Top bar → Configuration, Notifications, Logs | Global execution settings, runtime / IB Gateway status and supported controls, notification preferences / history, and log details |
| Reports → New combination / View report | Select an existing Screener and strategy version; inspect historical bounds, completed / target days, exclusions, net PnL, and trades; calculation / automatic updates depend on replay capability and data |
| Reports → Assess strategies / View task | Preview and freeze evidence, define objectives, optimization axis, net-economic tolerance, review interval in months, candidate limit, and stopping conditions, and inspect decisions / history; saving a plan does not start research, and execution / application are separate actions |
| PnL → Filters, Trade logs, Share | Select the reporting scope, trace daily trades and related logs, and preview sharing content |

### How Screeners, performance, PnL, and Reports connect

A Screener identifies symbols to follow; strategy execution determines signals and orders. Candidates can feed a watchlist or configured strategy action. Performance compares strategy packages, PnL Calendar traces actual trades by day, and Reports handles account attribution, historical Screener × strategy combinations, and evidence-based optimization. **Combination backtests, synthetic simulation, and actual-fill ledgers are separate sources whose returns must not be added together.**

## Cross-cutting services and local data

### Unified logs, events, and diagnostics

Regular business services map container `/app/logs` to host `./logs`. Shared logging writes `logs/<module>/<module>.log`, such as `logs/broker_runner/broker_runner.log` and `logs/strategy_spec_service/strategy_spec_service.log`. Configure `LOG_DIRECTORY` (or `LOG_DIR`), `LOG_MODULE_NAME`, `LOG_LEVEL`, `LOG_JSON`, `LOG_ROTATION`, and `LOG_RETENTION_DAYS`. Defaults are JSON, midnight rotation, and seven retained backups: approximately seven days with daily rotation. Request contexts include a request ID for correlating an operation.

Use Logs / log dialogs for application events, Audit for pipeline diagnostics, and `docker compose -f docker/docker-compose.yml logs --tail=100 <service>` for container output and startup failures, substituting a real service name from the table. Nginx, Redis, MariaDB, and temporary tools follow their own output / configuration. Logs are separate from the trading ledger. `scripts/run/cleanup_old_logs.sh` actively deletes dated logs other than today's; it is not the default seven-backup rotation policy.

### Redis caches and the MariaDB ledger

`REDIS_URL` connects services to quote / bar / depth hot caches, event Pub/Sub, service discovery, and some runtime coordination state. Market Data configuration controls cache caps, windows, and TTL; browsers receive events through the gateway's WebSocket. Redis contains more than disposable market caches: clearing it also affects discovery and runtime state. Installer Redis uses a named volume with AOF and snapshot persistence.

`MARIADB_URL` points to durable order, fill, configuration, deployment, and report records. Installer `redis-data` and `mariadb-data` volumes mount at `/data` and `/var/lib/mysql`, with configurable actual volume names; these are outside host `./data`. Backup / migration must account for database volumes, file directories, and installation environment configuration.

### Data directories and configuration

Here `./` means the selected source / installer working directory. Mount overrides, environment variables, and release versions can change locations.

| Location | Contents and use |
| --- | --- |
| `./data/market-data` → `/app/data/market-data` | Historical bars and enabled market-data persistence; offline replay reads actual files |
| `./data/broker-plugins` | Installer-downloaded, verified broker plugins loaded by Broker Runner |
| `./data/broker-profile-state` | Local broker-profile state; behavior depends on the adapter |
| `./config`, root `.env` | Service settings, connections, and execution switches; real credentials stay in local configuration |
| `./logs` | Per-module runtime logs and diagnostic files |
| `ATI_ENVIRONMENT_DIR` | Installer environment identity and connector state, defaulting to `~/.local/share/ati/environment`, separate from market data / logs |
| Replay `--output` | User-selected result JSON; not automatically a formal account ledger or certified Cloud report |

Downloaded bars use `bar_<timeframe>/<symbol>/YYYYMM_<symbol>_<timeframe>.parquet` with UTC timestamps and OHLCV, for example `data/market-data/bar_5m/QQQ/202501_QQQ_5m.parquet`. Observed start / end bounds do not prove continuous trading-day coverage. Separate providers, feeds, or contracts into separate data directories. Market files, database ledgers, and strategy packages are managed separately; copying bars does not copy deployments or account history.

### Download data and run a local backtest

Run these commands in the **`algo-trader-ib` installer directory**, not this repository. Docker Compose v2 and host Python 3 are required. The installer offers `research`, `trading`, and `all` components; offline tools can also be installed alone without starting trading or binding Studio:

```bash
bash scripts/install_local_tools.sh install
bash scripts/download_market_data.sh --status

# Preview only; choose symbols and dates for your own research scope.
bash scripts/download_market_data.sh --provider alpaca \
  --symbols QQQ --timeframes 5m --feed iex \
  --start 2024-12-01T00:00:00Z --end 2025-02-01T00:00:00Z
```

Set your own `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in the local terminal environment, then add `--execute` to the same command after reviewing its plan. Existing authorized IB Gateway access and Databento are also supported. IB requires exact contracts and historical-data permissions. Databento requires a local `DATABENTO_API_KEY`, explicit dataset / raw instruments, and the script's quoted-cost confirmation. Installation never downloads bars automatically. See the [data download guide](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-data-download.md).

Prepare your own `workflow.json`, `execution.json`, and `instrument.json`, verify data and warmup coverage, and run in the installer directory:

```bash
mkdir -p output
bash scripts/run_local_backtest.sh \
  --workflow ./workflow.json --execution ./execution.json \
  --instrument ./instrument.json --symbol QQQ --timeframe 5m \
  --start 2025-01-02T14:30:00Z --end 2025-01-02T21:00:00Z \
  --context-start 2024-12-31T20:50:00Z \
  --data-root ./data/market-data --output ./output/local-result.json
```

The JSON files must follow the [offline replay contract and examples](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-user-replay.md): explicit capital, integer quantity, a real fee profile, slippage, fill model, instrument multiplier, Risk / EE, and end-of-window flattening. No empty cost defaults produce a nominal net return. Dates require timezones; start is inclusive, end exclusive, and `context-start` is a fixed causal origin. Inputs / bars mount read-only, replay has no network, and only the output directory is writable. The output file must not already exist.

The CLI supports a limited single-asset / single-timeframe vectorized native workflow subset and rejects unsupported ML, stateful, or multi-asset inputs. Results include fills, costs, source hashes, and execution identity, marked `LOCAL_USER`; they do not automatically become Studio-certified Audit evidence. Studio-dispatched jobs use their own checked frozen data chunks: choosing a local worker does not automatically substitute these Parquet files. See [local research integration](https://github.com/winglight/algo-trader-ib/blob/main/docs/local-research-runtime.md).

### Local simulation options

| Method | How to use it | Meaning of the results |
| --- | --- | --- |
| Offline synthetic replay | Run the example below in a Python environment with Shared SDK and offline dependencies installed | Generates test bars and complete inputs without a provider or broker; exercises replay plumbing |
| Sim runtime | Install trading components, select `sim` in the installer or switch to a configured Sim through the broker selector, then explicitly deploy / start a strategy in SPEC Runtime | Synthetic quotes and fills through account, order, and risk services; separate from historical replay and broker Paper |
| Broker Paper / Demo | Configure a supported IBKR Paper, Alpaca Paper, or OKX Demo profile and satisfy its connection / data requirements | Uses the broker's simulated account and available market data; scope follows the delivery matrix above |

Run this synthetic example in an **SDK-enabled Python environment**, not an arbitrary Python installation:

```bash
python -m ati_shared_sdk.common.historical_runtime.local_example --directory ./replay-example
python -m ati_shared_sdk.common.historical_runtime.local_cli \
  --workflow ./replay-example/workflow.json --execution ./replay-example/execution.json \
  --instrument ./replay-example/instrument.json --symbol QQQ --timeframe 5m \
  --start 2025-01-02T14:30:00Z --end 2025-01-02T21:00:00Z \
  --context-start 2024-12-31T20:50:00Z \
  --data-root ./replay-example/data --output ./replay-example/result.json
```

Use a new example directory. Generated bars are synthetic, and their returns are not market-performance evidence. `BROKER_RUNNER_SIM_*` controls Sim capital, commission, slippage, and seed; inspect the installed settings before changing them. Research-plan preparation and trading startup remain separate actions.

## Why use ATI Studio?

The [product website](https://ati.broyustudio.com/) describes ATI's central question: **is a strategy worth further research before committing capital?** Studio turns rules, Pine Script or supported strategy inputs into a reviewable research process: clarify the definition, examine the hypothesis, test signals and a baseline, investigate controlled changes, and review robustness and limitations.

- **Designer / Canvas:** visual strategy creation and editing belong to Studio. The intended local authoring experience uses templates, compatible packages, basic inputs and your own tools.
- **Audit and optimization:** preserve strategy versions, assumptions, costs, failed experiments and evidence instead of selecting only the highest backtest return.
- **Agent research:** Studio research MCP lets an authorized Agent coordinate supported strategy-generation and validation work. Access follows the published subscription and permissions.
- **Your compute and Agent:** supported local compute and self-provided Agent execution avoid the corresponding ATI compute / AI credits. Platform AI and hosted compute are metered separately; third-party model and data fees remain your responsibility.

See [Strategy Audit](https://ati.broyustudio.com/strategy-audit), [Studio](https://ati.broyustudio.com/strategy-studio), and [current plans](https://ati.broyustudio.com/pricing). Studio subscriptions and Trader commercial licenses purchase different rights.

## Installation

The Docker installer starts the trading console, Broker Runner, account, order, market-data, risk, SPEC, Screeners and Audit services with Redis and MariaDB. Watchdog and ATI Options are maintained separately. Start with Trading and Sim, then sign in using the local account.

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

### Build the Docker images from source

Check out Trader, Shared SDK and the installer as sibling directories. Use the
source commits in the release manifest and retain the console and adapter revisions
pinned by the Trader commit.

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

Bake builds the trading images from the pinned Python base and loads them into
local Docker. Open `http://127.0.0.1:5173` after installation. Redis, MariaDB
and build dependencies must be available during setup. Check the release
manifest for public checkout and platform verification.

## Watch and learn

Product introductions and tutorials are available in English and Chinese. See the [official resource library](https://ati.broyustudio.com/resources) for more videos.

| Tutorial | English | 简体中文 |
| --- | --- | --- |
| **ATI Trader: put your trading ideas to work** | [Watch](https://youtu.be/tzxKr1-PdRw) | [观看](https://youtu.be/dBAAlXdt4Ms) |
| First Studio session | [Watch](https://www.youtube.com/watch?v=D6GvucbvlsE) | [观看](https://www.youtube.com/watch?v=cq6NVFWaqf8) |
| MCP: ideas to research evidence | [Watch](https://www.youtube.com/watch?v=BN75Ad_sccQ) | [观看](https://www.youtube.com/watch?v=Ymm1XCHkg1g) |
| Runtime watchlists and multi-timeframe charts | [Watch](https://www.youtube.com/watch?v=xwGZccxJASE) | [观看](https://www.youtube.com/watch?v=4BDUtnEewzg) |
| Runtime PnL and trade details | [Watch](https://www.youtube.com/watch?v=5kuDIe7isKU) | [观看](https://www.youtube.com/watch?v=YlqJIfteSYA) |
| Understand an Audit STOP before optimizing | [Watch](https://www.youtube.com/watch?v=M7wuG5fHNFI) | [观看](https://www.youtube.com/watch?v=m0PF7yp6ho8) |

**Installation and upgrades:** Follow the [installer guide](https://github.com/winglight/algo-trader-ib) for setup, broker configuration, and updates.

Recording scripts for the upcoming tutorials: [Docker installation and first login](docs/tutorials/trader-install-first-login-recording.md) · [Using ATI Trading System](docs/tutorials/trader-workflow-recording.md). Each script includes shots, Chinese narration, and chapter timing; the videos are still to be recorded.

## Source scope and commercial authorization

[ATI Trading System source release statement](docs/release-statement.md#ati-trading-system-source-release-statement)

The intended public scope covers the local runtime, console, shared execution components, and reviewed worker / connector components. Studio's commercial web application, Designer / Canvas, internal research orchestration, private deployment material and internal documents are outside that scope. Repository publication and component separation are still being reviewed; visibility is not a release certification.

ATI's confirmed release policy for its own code is:

| Use | Policy |
| --- | --- |
| Individual learning, modification, research and trading with your own funds / accounts | Free personal use, including profits from your own trading |
| Institutional production research or proprietary trading | Separate commercial authorization required |
| Hosted services for others, white-label products, commercial redistribution or embedding | Separate service-provider / OEM authorization required |

This is **source-available with commercial-use restrictions**, not an OSI open-source license allowing unrestricted commercial use. The governing terms for ATI-owned code offered in this version are [ATI Source Available License 1.0](LICENSE), with a [Chinese translation](LICENSE.zh-CN.md). This README summarizes those terms; the license text controls. Third-party components and previously licensed versions keep their applicable terms. User-authored strategies and user data are not transferred to ATI by this policy.

The separately licensed broker SDK and adapter submodule retain their applicable Apache-2.0 terms; see [licensing exceptions](LICENSE-EXCEPTIONS.md). New Docker builds include the license files in `/usr/share/licenses/ati`; publishing this license does not certify a new image release or a successful installation.

For licensing and deployment-service inquiries, use [official support](https://ati.broyustudio.com/support). A Studio subscription does not automatically grant a Trader OEM license, and a Trader license does not automatically include Studio or credits.

## Roadmap

Completed items reflect the current source. Open items are development directions, not delivery-date commitments; installed capabilities depend on the selected version.

- [x] Publish ATI Source Available License 1.0 and its Chinese translation for the covered code.
- [ ] Finish public-component separation and clean-source installation validation.
- [x] Support independent local use with local authentication, user permissions, and optional Studio connectivity.
- [ ] Complete basic self-authored strategy generation, validation, packaging and import without a local Designer / Canvas.
- [ ] Broaden independent replay / simulation coverage and ML inference compatibility.
- [x] Unify local AI configuration and MCP access, client authorizations, and durable command recovery.
- [ ] Productize recurring strategy revalidation and research-to-runtime feedback in Studio; validate team workflows before expanding them.
- [ ] Record English and Chinese installation / upgrade videos.

Historical, simulated and AI-generated results are research evidence, not guarantees of future returns. Review the [responsible-use guidance](https://ati.broyustudio.com/responsible-use) and use the supported observation modes first.
