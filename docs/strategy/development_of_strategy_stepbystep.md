# Strategy Development Step-by-Step Guide

## 1. Understand Built-in Strategy Categories

### Mean Reversion Strategies
- Implemented by `MeanReversionStrategy`, combining `CandleSubscriptionStrategy` with `StrategyTemplate`.
- Aggregate candles, compute rolling z-scores, and generate entry/exit signals when thresholds are crossed while managing signal queues.

## 2. `strategy_type` and Why It Matters
- `strategy_type` is the unique identifier for every strategy template.
- Configuration models, registries, and database schemas use it to look up the correct template class.
- REST APIs require `strategy_type` when creating strategies and store it for restarts.
- Template discovery (`StrategyServiceResources.refresh_templates`) only registers `BaseStrategy` subclasses that define a non-empty `strategy_type`.
- Because of `strategy_type`, adding a new template is plug-and-play: place it under `src/strategies`, restart the service, and it becomes available automatically.

## 3. Strategy Templates vs. Data Subscription Types
- **Strategy Templates (`StrategyTemplate`)**: define parameters, defaults, metadata, and core trading logic. They can run on any data source, including specialized services.
- **Data Subscription Types**: classes such as `CandleSubscriptionStrategy` handle connectivity to market data (candle aggregation, etc.) and event dispatching.
- Concrete strategies can use multiple inheritance to combine a data subscription class with `StrategyTemplate` when they need shared data plumbing and template metadata.

## 4. Building a New Strategy
1. **Choose the Data Intake Layer**  
   - Use `CandleSubscriptionStrategy` for candle aggregates.  
   - For custom services, inherit directly from `StrategyTemplate` and declare dependencies in `set_dependencies`.
2. **Define Metadata and Parameters**  
   - Provide `strategy_type`, `identifier`, `name`, and descriptive text.  
   - Supply `default_parameters` and `parameter_definitions` to control runtime defaults and UI presentation.  
   - Optional: override `__post_init__` to pre-compute defaults or fetch services.
3. **Implement Lifecycle and Logic**  
   - Override `on_start`/`on_stop` to handle subscriptions.  
   - Implement `on_market_event` to transform incoming data into strategy state.  
   - Implement `generate_orders` to produce orders or signals.  
   - Record telemetry or metrics as needed.
4. **Register and Deploy**  
   - Place the new class under `src/strategies` (or the configured package).  
   - Restart the strategy service so `StrategyServiceResources.refresh_templates` discovers it.  
   - Create strategy instances via API/UI, specifying `strategy_type` and parameters.  
   - Configurations persist to the database for recovery after restarts.
5. **Lifecycle in Production**  
   - `StrategyManager` injects shared dependencies (risk, logging, order clients).  
   - `StrategyRunner` schedules callbacks, processes events, and dispatches orders.  
   - Subscription classes automatically manage market data subscriptions during start/stop events.

## 5. Predictive Strategy Lifecycle and Configuration

### End-to-End Runtime Flow
- `PredictiveStrategy` only inherits from `StrategyTemplate`, yet it still receives
  market data because the `StrategyRunner` delivers every event to the strategy
  via `on_market_event()` and then requests orders through `generate_orders()`.
- `PredictiveLiveStrategyRunner` (and test harnesses) inject shared
  dependencies into the strategy at registration time. The runner provides a
  `PredictiveModelRepository`, default `FusionConfig`, and an optional
  `news_signal_provider` callable.
- During `on_start()` the strategy validates the configured symbol, subscribes to
  repository updates, and pulls the active `PredictiveModelState`. The strategy
  keeps the latest price, applies the model to each incoming tick, optionally
  fuses news sentiment, and buffers resulting `StrategySignal` payloads until
  `generate_orders()` is invoked.
- `StrategyServiceResources.attach_market_data_handlers()` ensures that when the
  strategy starts, the runner subscribes to the requested symbol/timeframe on the
  market data services so that price events continue to arrive. No DOM or candle
  mixin is required for this lifecycle.
### Configuring and Deploying
1. **Template Discovery** – Place `PredictiveStrategy` (or any subclass) under
   `src/strategies`. Restart the strategy service so
   `StrategyServiceResources.refresh_templates()` registers the template because
   it exposes `strategy_type = "predictive"`.
2. **Dependency Wiring** – Ensure the runner (production uses
   `PredictiveLiveStrategyRunner`) is initialised with a `PredictiveModelRepository`
   instance, fusion defaults, and the news provider. These are injected through
   `StrategyManager.register()` and consumed by `set_dependencies()`.
3. **Parameter Configuration** – When creating a strategy instance via REST or
   CLI, supply the `strategy_type` of `predictive`, desired `symbol`, optional
   `timeframe`, and `default_quantity`. The configuration persists to the
   database and is restored across restarts.
4. **Model Activation** – Populate the repository with `PredictiveModelState`
   entries and activate the desired version before or during runtime. Each
   update automatically reaches live strategy instances through the repository
   subscription callback.
5. **Order Handling** – Connect an order execution handler to the runner so that
   emitted strategy signals are forwarded to the trading venue or simulation
   backend.

### Extending the Predictive Template
- To build a bespoke predictive variant, inherit from `PredictiveStrategy`,
  override metadata (name, identifiers) and adjust defaults or thresholds. The
  core event handling and dependency wiring remain intact.
- You can replace `_resolve_news_probability()` or `_policy_thresholds()` in a
  subclass to tweak fusion logic or decision boundaries while keeping the rest
  of the pipeline unchanged.

## 6. Example: Customizing a Mean Reversion Strategy
You can adjust `MeanReversionStrategy` parameters without rewriting its logic.

```python
from dataclasses import dataclass
from src.strategy.types import StrategyIdentifier
from src.strategies.mean_reversion_strategy import MeanReversionStrategy

@dataclass
class TestMeanReversion(MeanReversionStrategy):
    """Mean reversion variant with custom default configuration."""

    name: str = "Test Mean Reversion"
    identifier: StrategyIdentifier = "test_mean_reversion"
    strategy_type: str = "test_mean_reversion"

    # Option 1: override field defaults directly
    cooldown_seconds: float = 5.0
    entry_zscore: float = 2.0

    # Option 2: override default parameters in bulk
    default_parameters = {
        **MeanReversionStrategy.default_parameters,
        "cooldown_seconds": 5.0,
        "entry_zscore": 2.0,
        "exit_zscore": 0.5,
    }
```

### How It Works
- Inheriting from `MeanReversionStrategy` preserves its lifecycle hooks and candle subscriptions.
- Overriding `default_parameters` updates the values shown in UIs/APIs when creating the strategy.
- A unique `strategy_type` ensures proper registration and configuration persistence.
- After placing this class under `src/strategies`, restart the service and create an instance via the REST API or console to run with the new defaults.

## 7. Checklist Before Shipping a New Strategy
- [ ] Unique `strategy_type` and identifier configured.  
- [ ] Default parameters documented and validated.  
- [ ] Lifecycle methods tested (start/stop, event processing).  
- [ ] Dependencies declared in `set_dependencies`.  
- [ ] Market data subscriptions verified.  
- [ ] Strategy registered and start-up validated via logs/telemetry.
