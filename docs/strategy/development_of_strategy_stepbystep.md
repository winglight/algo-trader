# Strategy Development Step-by-Step Guide

## 1. Understand Built-in Strategy Categories

### DOM Structure Strategies
- Implemented by `DomStructureStrategy`, combining market structure signals with risk controls.
- Focus on DOM (depth-of-market) snapshots, structure windows, stacking intensity, and circuit breakers.
- Provided configuration keys: subscription symbols, structure window size, structural trend thresholds, order book imbalance thresholds, etc.

### DOM Momentum Strategies
- Implemented by `DomMomentumStrategy`, which mixes `DOMSubscriptionStrategy` (data intake) and `StrategyTemplate` (metadata and scheduling).
- Monitor the difference between bid and ask depth, apply cooldown timers, and emit buy/sell signals when momentum criteria are met.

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
- **Data Subscription Types**: classes such as `DOMSubscriptionStrategy` or `CandleSubscriptionStrategy` handle connectivity to market data (Redis DOM stream, candle aggregation, etc.) and event dispatching.
- Most concrete strategies use multiple inheritance to combine a data subscription class with `StrategyTemplate`. Example: `DomMomentumStrategy` inherits from both to reuse data plumbing and expose strategy parameters.

## 4. Building a New Strategy
1. **Choose the Data Intake Layer**  
   - Use `DOMSubscriptionStrategy` for DOM snapshots.  
   - Use `CandleSubscriptionStrategy` for candle aggregates.  
   - For custom services (e.g., DOM structure engine), inherit directly from `StrategyTemplate` and declare dependencies in `set_dependencies`.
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

## 5. Example: Customizing a DOM Structure Strategy
You can adjust `DomStructureStrategy` parameters without rewriting its logic.

```python
from dataclasses import dataclass
from src.strategy.types import StrategyIdentifier
from src.strategies.templates import DomStructureStrategy

@dataclass
class TestDom1(DomStructureStrategy):
    """DOM structure variant with custom default configuration."""

    name: str = "Test DOM 1"
    identifier: StrategyIdentifier = "test_dom_1"
    strategy_type: str = "test_dom_1"

    # Option 1: override field defaults directly
    cooldown_seconds: float = 5.0
    trend_threshold: float | None = 0.8

    # Option 2: override default parameters in bulk
    default_parameters = {
        **DomStructureStrategy.default_parameters,
        "cooldown_seconds": 5.0,
        "trend_threshold": 0.8,
        "obi_long_threshold": 0.65,
    }
```

### How It Works
- Inheriting from `DomStructureStrategy` preserves its lifecycle hooks and data subscriptions.
- Overriding `default_parameters` updates the values shown in UIs/APIs when creating the strategy.
- A unique `strategy_type` ensures proper registration and configuration persistence.
- After placing this class under `src/strategies`, restart the service and create an instance via the REST API or console to run with the new defaults.

## 6. Checklist Before Shipping a New Strategy
- [ ] Unique `strategy_type` and identifier configured.  
- [ ] Default parameters documented and validated.  
- [ ] Lifecycle methods tested (start/stop, event processing).  
- [ ] Dependencies declared in `set_dependencies`.  
- [ ] Market data subscriptions verified.  
- [ ] Strategy registered and start-up validated via logs/telemetry.

