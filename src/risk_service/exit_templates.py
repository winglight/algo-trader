"""Available EE presets. Selecting a preset only fills the asset settings draft."""

BUILTIN_EXIT_TEMPLATES = {
    "builtin:atr": dict(template_name="ATR Stop and Target", exit_mode="atr", atr_timeframe="5m",
                        stop_loss_mode="atr", take_profit_mode="atr", stop_loss_offset=2.0,
                        take_profit_offset=4.0, trailing_enabled=False),
    "builtin:trail-atr": dict(template_name="ATR Trailing Stop", exit_mode="trail_atr", atr_timeframe="5m",
                              stop_loss_mode="atr", take_profit_mode="atr", stop_loss_offset=2.0,
                              take_profit_offset=4.0, trailing_enabled=True),
}
