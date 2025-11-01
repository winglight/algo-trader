# Strategy Risk Controls

This document explains the risk-control extensions recently merged into the trading platform, how to configure them, and how they influence different strategy archetypes. The goal is to help strategy authors wire the core risk engine, news-aware guards, and strategy-level tiering so that the protections align with their execution logic.

## Feature Summary

- **Indicator-driven trade gates** – `RiskRule` now includes `min_adx`, `max_adx`, `min_atr_ratio`, `max_atr_ratio`, `max_bullish_fractals`, and `max_bearish_fractals`. When populated, the rule engine evaluates these thresholds on every order (`OrderEvaluationContext`) and open position (`PositionRiskContext`), blocking trades or forcing exits when market state is unfavourable.
- **News-triggered trading halts** – `RiskManagerSettings.news_halt` enables coordinated pauses around high-impact events. A background refresh queries a `NewsImpactClientProtocol` implementation; matching events are cached and cause subsequent order checks to be rejected until the halt expires.
- **Volatility- and time-weighted exits** – `RiskRule` can compute dynamic take-profit / forced-reduction offsets from `atr_day_percentage`, `session_decay`, and `max_time_span`. These combine daily ATR levels with session progress to shrink targets later in the day or during low-volatility regimes.
- **Tiered strategy risk budgets** – `StrategyRiskConfig` accepts ordered `StrategyRiskTierConfig` entries. Each tier can define its own `position_cap`, optional `lot_size`, and optional `atr_target`. The `StrategyRiskManager` automatically unlocks tiers as exposure grows, enforces their limits, and tracks tier-specific exit targets.

## Risk Rule Configuration

Risk rules are stored via `RiskRuleRepository` and evaluated by `RiskEngine`. They can be configured through the admin UI/API or programmatically.

### Indicator gates

| Field | Purpose | Context requirement |
| --- | --- | --- |
| `min_adx` / `max_adx` | Prevent trades when directional strength is too weak or extreme. | Provide `adx` in both `OrderEvaluationContext` and `PositionRiskContext`.
| `min_atr_ratio` / `max_atr_ratio` | Block entries during quiet or overly volatile sessions. | Provide `atr_ratio` (typically intraday ATR ÷ daily ATR).
| `max_bullish_fractals` / `max_bearish_fractals` | Stop further exposure when fractal count signals exhaustion. | Provide directional fractal counts; optional `direction` automatically suppresses irrelevant sides.

Populate only the thresholds you need; unset fields are ignored. When a limit fires, the engine returns a `BLOCK_ORDER` action with diagnostic metrics, and no order reaches the broker.

### Dynamic exits

1. **Daily ATR targeting** – Set `atr_day_percentage` to a positive fraction (e.g., `0.45`). The engine multiplies the current `daily_atr` from `PositionRiskContext` to obtain a base offset.
2. **Session decay** – Optionally set `session_decay` (0–1). Provide `session_progress` (0 at open, 1 at close) in the position context; the engine scales take-profit targets by `1 - session_decay * session_progress` so that late-session targets shrink automatically.
3. **Time stops** – Supply `max_time_span` (minutes) to cap holding time. When exceeded, `_check_position_rule` emits a `CLOSE_POSITION` action.
4. **Trailing overlays** – Static and ATR-based trailing stops remain available via `trailing_stop` and `atr_params`. Dynamic ATR targets can coexist with trailing logic for layered protection.

> **Data requirements:** Ensure market data services populate `daily_atr`, `session_progress`, and `atr_value` in the `PositionRiskContext`. Missing values disable the corresponding dynamic adjustments without failing the rule.

## News Halt Configuration

1. **Enable the feature** by setting `RiskManagerSettings.news_halt.enabled = True` in the risk manager bootstrap (e.g., strategy service or orchestrator wiring).
2. **Tune sensitivity:**
   - `sentiment_threshold` – absolute magnitude required to trigger a halt.
   - `lookback_minutes` – how far back to scan for impactful headlines.
   - `persistence_minutes` – how long the halt remains active once triggered.
   - `refresh_interval_seconds` – polling cadence for new flags.
3. **Provide a news client** implementing `NewsImpactClientProtocol`. The manager calls `get_high_impact_flags(symbol=...)` and maintains halts per symbol plus a global cache key.
4. **Runtime behaviour:** When an active halt exists, `RiskManager.evaluate_order` returns a `RiskDecision` with `permitted=False` and an explanatory reason. Halts clear automatically after `persistence_minutes` unless a fresh flag re-extends them.

## Strategy Risk Tiering & Stops

`StrategyRiskManager` wraps each strategy with coarse-grained limits, including maximum position, single-trade size, loss caps, and tier progression.

| Configuration knob | Description |
| --- | --- |
| `max_position` | Absolute cap across all tiers; defaults to the highest tier’s `position_cap`.
| `max_trade_quantity` | Single order cap; defaults to the first tier that defines `lot_size`.
| `max_unrealized_loss` | Triggers protective stops once unrealised P&L exceeds the limit.
| `allow_add_ons` | When `False`, prohibits increasing exposure while a position exists.
| `stop_timeout` / `stop_reason` | If loss duration exceeds `stop_timeout` seconds, the manager invokes the supplied `StopHandler` with `stop_reason`.
| `tiers` | Ordered tuple of `StrategyRiskTierConfig` definitions. Each tier can override the lot size used for new orders and set an `atr_target` for automatic scaling.

The manager maintains tier state (`max_unlocked_tier_index`, `tier_exit_targets`) and emits structured `StrategyRiskEvaluationResult` entries so strategies can surface rationale to operators.

## Strategy Impact Overview

- **Trend / momentum strategies:** Indicator gates filter out low-ADX ranges and reduce overexposure during parabolic moves. Dynamic ATR targets keep profits proportional to volatility, while tiered caps stage-in exposure as conviction builds.
- **Mean-reversion / stat-arb strategies:** Time stops and session decay rapidly wind down stale trades. Fractal limits and ATR ratios help avoid choppy ranges that erode edge. Lower tiers can cap early probes before scaling into full size.
- **Event-driven strategies:** News halts provide automatic circuit breakers around scheduled releases or breaking news. Pair them with tight `max_time_span` to exit residual legs quickly once volatility subsides.
- **Grid / layered execution strategies:** Tiered budgets mirror grid steps; each tier can set its own lot size and ATR target, allowing grids to realise profits sooner when volatility contracts without disabling deeper levels.

## Example Setups

### 1. Futures trend follower

```python
from src.risk.engine import OrderEvaluationContext, PositionRiskContext
from src.risk.models import RiskRule, PositionLimit, TrailingStopConfig
from src.risk.manager import RiskManagerSettings
from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskTierConfig

# Risk rule combining indicator gates with dynamic exits
rule = RiskRule(
    id="ES-primary",
    symbol="ES",
    position_limit=PositionLimit(max_net=6),
    min_adx=18.0,
    min_atr_ratio=0.35,
    max_bearish_fractals=2,
    atr_day_percentage=0.55,
    session_decay=0.6,
    max_time_span=180,
    trailing_stop=TrailingStopConfig(atr_multiplier=2.5),
)

settings = RiskManagerSettings()
settings.news_halt.enabled = True
settings.news_halt.sentiment_threshold = 0.9

trend_strategy = StrategyRiskConfig(
    strategy_id="es_trend",
    max_unrealized_loss=7500.0,
    tiers=(
        StrategyRiskTierConfig(name="probe", position_cap=2, lot_size=1, atr_target=2.0),
        StrategyRiskTierConfig(name="scale", position_cap=4, lot_size=1, atr_target=3.0),
        StrategyRiskTierConfig(name="core", position_cap=6, lot_size=2, atr_target=4.0),
    ),
)
```

### 2. FX mean reversion bot

```python
rule = RiskRule(
    id="EURUSD-meanrev",
    symbol="EURUSD",
    take_profit_offset=0.0008,
    stop_loss_offset=0.0005,
    max_adx=22.0,  # avoid strong trends
    max_bullish_fractals=3,
    max_bearish_fractals=3,
    atr_day_percentage=0.25,
    session_decay=0.4,
    max_time_span=45,
)

meanrev_strategy = StrategyRiskConfig(
    strategy_id="eurusd_meanrev",
    allow_add_ons=False,
    stop_timeout=900,  # 15 minutes
    tiers=(StrategyRiskTierConfig(name="base", position_cap=1.5, lot_size=0.5),),
)
```

### 3. Event-driven equity scalper

```python
rule = RiskRule(
    id="AAPL-event",
    symbol="AAPL",
    min_adx=10.0,
    min_atr_ratio=0.2,
    atr_day_percentage=0.6,
    session_decay=0.8,
)

settings = RiskManagerSettings()
settings.news_halt.enabled = True
settings.news_halt.lookback_minutes = 120
settings.news_halt.persistence_minutes = 30

scalper_strategy = StrategyRiskConfig(
    strategy_id="aapl_events",
    max_position=2000,
    max_trade_quantity=500,
    max_unrealized_loss=15000.0,
    tiers=(
        StrategyRiskTierConfig(name="pre", position_cap=500, lot_size=250),
        StrategyRiskTierConfig(name="live", position_cap=1500, lot_size=500),
        StrategyRiskTierConfig(name="post", position_cap=2000, lot_size=500),
    ),
)
```

Each configuration snippet can be serialised to the platform’s risk settings repository or loaded via the strategy service API. Ensure the market data adapters provide the context metrics referenced above so the risk engine can activate the intended protections.
