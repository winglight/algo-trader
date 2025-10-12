# Demo Feature Migration Tasks

## Progress Tracker

| ID | Status | Last Update | Notes |
| -- | ------ | ----------- | ----- |
| T1 | ✅ Completed | 2024-05-19 | Introduced `DomService` orchestration layer with async subscription lifecycle and dependency hooks. |
| T2 | ✅ Completed | 2024-05-19 | Implemented persistent `DomCacheManager` with retention, metrics, and disk flushing. |
| T3 | ✅ Completed | 2024-05-19 | Ported rolling DOM statistics aggregation with persistence hooks. |
| T4 | ✅ Completed | 2024-05-19 | Added adaptive `DomParameterTuner` with session-aware penalties and sweep detection. |
| T5 | ✅ Completed | 2024-05-19 | Implemented DOM signal outcome tracker with cache annotations. |
| T6 | ✅ Completed | 2024-05-19 | Implemented async IB depth subscriber with restart handling and contract resolution. |
| T7 | ✅ Completed | 2024-05-19 | Delivered DOM optimisation orchestrator with scheduling, persistence, and service integration. |
| T8 | ✅ Completed | 2024-05-19 | Added DOM settings helpers with env-driven defaults for automation, logging, and outcomes. |
| T9 | ✅ Completed | 2024-05-19 | Enhanced candle subscription base with unified data-layer support and legacy fallback. |
| T10 | ✅ Completed | 2024-05-19 | Added DOM structure strategy with service orchestration, cooldowns, and risk hooks. |
| T11 | ✅ Completed | 2024-05-19 | Ported buy-the-dip candle strategy with RSI/MA/CVD analytics and queue orchestration. |
| T12 | ✅ Completed | 2024-05-19 | Added per-strategy risk manager with limits, add-on bans, and scheduled stops. |
| T13 | ✅ Completed | 2024-05-19 | Added production risk manager with ATR trailing, leverage mapping, circuit breaker, and order queue automation. |
| T14 | ✅ Completed | 2024-05-19 | Aligned `risk_rules` schema with demo stop-loss/take-profit fields and ATR flags. |
| T15 | ✅ Completed | 2024-05-19 | Added optimizer CLI shim providing FastAPI runner and DOM coverage helpers. |
| T16 | ✅ Completed | 2024-05-19 | Integrated packaged optimizer UI with FastAPI templates and static assets. |
| T17 | ✅ Completed | 2024-05-19 | Restored legacy optimizer API endpoints for metadata, DOM coverage, and plan tooling. |

## Task Breakdown

The tasks below translate every feature from the demo codebase that is **missing**, **partially implemented**, or **significantly different** in `src/` into concrete development work. Each task links back to the demo implementation for reference and should include test coverage and documentation updates where applicable.

| ID | Area | Task | Reference | Notes |
| -- | ---- | ---- | --------- | ----- |
| T1 | DOM Services | Implement a production-grade `DOMService` that orchestrates depth subscriptions, cache updates, and automated start/stop hooks consistent with the demo behaviour. | `demo/dom/dom_service.py` | Include dependency injection for cache, stats, tuner, and signal tracker components.
| T2 | DOM Services | Build a persistent `DomCacheManager` with snapshot retention, periodic persistence, and cache eviction comparable to the demo implementation. | `demo/dom/dom_cache.py` | Should integrate with existing storage/Redis infrastructure and expose metrics for monitoring.
| T3 | DOM Services | Port the `DomStatsAggregator` to compute rolling DOM statistics, chart payloads, and asynchronous flush workers. | `demo/dom/dom_stats.py` | Define clear interfaces for downstream consumers (strategies, dashboards).
| T4 | DOM Services | Implement an adaptive `DomParameterTuner` that adjusts thresholds based on live session profiles and penalty decay. | `demo/dom/dom_parameter_tuner.py` | Provide configuration hooks and persistence for learned parameters.
| T5 | DOM Services | Introduce a `SignalOutcomeTracker` to annotate DOM signals with realised outcomes and enrich cached metrics. | `demo/dom/dom_signal_tracker.py` | Ensure compatibility with existing signal publication paths.
| T6 | Market Data | Create a `DepthSubscriber` (IB market depth client) that manages subscriptions, callbacks, and restart logic feeding the DOM service. | `demo/dom/depth_subscriber.py` | Coordinate with connection manager and error handling policies.
| T7 | DOM Automation | Develop a `DomOptimizationOrchestrator` that schedules optimisation runs, persists state, and updates caches automatically. | `demo/dom/dom_optimizer.py` | Align with existing optimizer service architecture.
| T8 | DOM Automation | Add `dom_settings` style helpers for runtime configuration defaults, logging levels, and signal outcome parameters. | `demo/dom/dom_settings.py` | Expose typed settings with environment variable overrides.
| T9 | Strategy Framework | Enhance `CandleSubscriptionStrategy` to support unified data-layer subscriptions with retry loops and history snapshots. | `demo/strategies/candle_base.py` | Maintain backward compatibility with current Redis-based workflows.
| T10 | Strategy Framework | Expand `DomMomentumStrategy` (or introduce new DOM strategy base) to integrate full DOM service dependencies, cooldown logic, and risk coordination akin to `DOMStrategy`. | `demo/strategies/dom_strategy.py` | Consider strategy plug-in architecture for shared behaviours.
| T11 | Strategies | Implement a production `BuyTheDipStrategy` performing RSI/MA/CVD analytics with cooldown controls and order execution logic. | `demo/strategies/buy_the_dip_strategy.py` | Reuse shared indicators/utilities where possible.
| T12 | Risk Management | Build a `StrategyRiskManager` capable of per-strategy limits, add-on bans, and scheduled stop monitoring. | `demo/strategy_risk.py` | Integrate with existing risk evaluation engine and scheduler.
| T13 | Risk Management | Expand the core `RiskManager` to include ATR trailing stops, leverage maps, circuit breakers, and automated order queues. | `demo/risk_manager.py` | Ensure features are configurable and observable.
| T14 | Database | Align the production `risk_rules` schema with demo fields (stop-loss/take-profit, ATR parameters) or design a migration plan to support equivalent functionality. | `demo/db.sql` (`risk_rules` table) | Requires database migration scripts and repository updates.
| T15 | Optimizer | Provide a CLI shim equivalent to `optimizer_main.py` for invoking optimiser flows outside the API layer. | `demo/optimizer/optimizer_main.py` | Should wrap the production optimizer application entrypoint.
| T16 | Optimizer UI | Integrate or rebuild the DOM optimizer UI assets to serve via the production optimizer service. | `demo/optimizer/optimizer_ui` | Coordinate with frontend build pipeline and static asset serving.
| T17 | Optimizer API | Review the FastAPI entrypoint differences and ensure parity between demo `optimizer/main.py` and production optimizer service endpoints. | `demo/optimizer/main.py` | Determine if any features/endpoints remain unexposed in production.

