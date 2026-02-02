import argparse
import json
import subprocess
import sys
import os
from itertools import product

STRATEGY_INTERVALS = {
    "mean_reversion": "5m",
    "orb_fvg": "1m",
    "brr": "5m",
    "momentum": "5m",
    "dynamic_orb_breakout": "5m",
    "buy_the_dip": "1h"
}

def _parse_symbol_entry(entry: object) -> tuple[str, float | None]:
    if not isinstance(entry, str):
        return str(entry), None
    text = entry.strip()
    if not text or "-" not in text:
        return text, None
    base, value = text.rsplit("-", 1)
    base = base.strip()
    value = value.strip()
    if not base or not value:
        return text, None
    try:
        max_position = float(value)
    except ValueError:
        return text, None
    return base, max_position

def main():
    parser = argparse.ArgumentParser(description="Batch execute strategy simulations from JSON config.")
    parser.add_argument("config_file", help="Path to JSON configuration file")
    args = parser.parse_args()

    try:
        with open(args.config_file, "r") as f:
            config = json.load(f)
    except Exception as e:
        print(f"Error reading config file: {e}")
        sys.exit(1)

    market_data_url = config.get("market_data_url", "http://localhost:8102")
    start = config.get("start")
    end = config.get("end")
    warmup_days = config.get("warmup_days", 30)
    symbols = config.get("symbols", [])
    strategies = config.get("strategies", [])
    exit_scenarios = config.get("exit_scenarios", [])
    daily_max_losses = config.get("daily_max_losses")
    if not isinstance(daily_max_losses, list):
        daily_max_loss = config.get("daily_max_loss")
        daily_max_losses = [daily_max_loss] if daily_max_loss is not None else []
    daily_max_loss_values = []
    for value in daily_max_losses:
        try:
            daily_max_loss_values.append(float(value))
        except (TypeError, ValueError):
            continue
    if not daily_max_loss_values:
        daily_max_loss_values = [None]
    forbid_pyramiding_options = config.get("forbid_pyramiding_options")
    if not isinstance(forbid_pyramiding_options, list):
        forbid_pyramiding_options = []
    forbid_pyramiding_values = [bool(v) for v in forbid_pyramiding_options if v is not None]
    if not forbid_pyramiding_values:
        forbid_pyramiding_values = [None]

    if not start or not end:
        print("Error: 'start' and 'end' dates are required.")
        sys.exit(1)
        
    if not symbols:
        print("Error: 'symbols' list is required.")
        sys.exit(1)

    if not strategies:
        print("Error: 'strategies' list is required.")
        sys.exit(1)
        
    if not exit_scenarios:
        print("Error: 'exit_scenarios' list is required.")
        sys.exit(1)

    combinations = list(product(symbols, strategies, exit_scenarios, forbid_pyramiding_values, daily_max_loss_values))
    total = len(combinations)
    print(f"Found {total} simulation combinations.")

    for i, (symbol, strategy_entry, exit_config, forbid_pyramiding, daily_max_loss) in enumerate(combinations, 1):
        symbol_value, max_position = _parse_symbol_entry(symbol)
        # Handle strategy entry which can be string or dict
        if isinstance(strategy_entry, dict):
            strategy_name = strategy_entry.get("name")
            interval = strategy_entry.get("interval", STRATEGY_INTERVALS.get(strategy_name, "5m"))
        else:
            strategy_name = strategy_entry
            interval = STRATEGY_INTERVALS.get(strategy_name, "5m")

        exit_type = exit_config.get("exit_type", "unknown")
        forbid_label = "default" if forbid_pyramiding is None else str(bool(forbid_pyramiding))
        max_label = "default" if max_position is None else str(max_position)
        daily_label = "default" if daily_max_loss is None else str(daily_max_loss)
        print(f"[{i}/{total}] Running: Symbol={symbol_value}, Strategy={strategy_name}, Exit={exit_type}, ForbidPyramiding={forbid_label}, MaxPosition={max_label}, DailyMaxLoss={daily_label}")
        
        # Construct the command
        # Note: We use sys.executable to ensure we use the same python interpreter
        cmd = [
            sys.executable, "scripts/run/simulate_strategies.py",
            "--symbol", symbol_value,
            "--strategy", strategy_name,
            "--intervals", interval,
            "--start", start,
            "--end", end,
            "--market-data-url", market_data_url,
            "--warmup-days", str(warmup_days),
            "--replay"
        ]

        if exit_type:
            cmd.extend(["--exit-type", exit_type])
        
        # Add exit-specific params
        if exit_type == "fixed":
            if "rr_ratio" in exit_config:
                cmd.extend(["--rr-ratio", str(exit_config["rr_ratio"])])
            if "risk_amount" in exit_config:
                cmd.extend(["--risk-amount", str(exit_config["risk_amount"])])
        elif exit_type in ("atr", "trail_atr"):
            if "rr_ratio" in exit_config:
                cmd.extend(["--rr-ratio", str(exit_config["rr_ratio"])])
            if "atr_period" in exit_config:
                cmd.extend(["--atr-period", str(exit_config["atr_period"])])
            if "atr_mult" in exit_config:
                cmd.extend(["--atr-mult", str(exit_config["atr_mult"])])
            if "atr_timeframe" in exit_config:
                cmd.extend(["--atr-timeframe", str(exit_config["atr_timeframe"])])
        if forbid_pyramiding is True:
            cmd.append("--forbid-pyramiding")
        if max_position is not None:
            cmd.extend(["--max-position", str(max_position)])
        if daily_max_loss is not None:
            cmd.extend(["--daily-max-loss", str(daily_max_loss)])

        try:
            # We assume the script is run from project root, so scripts/run/... is valid relative path
            # If not, we might need to adjust cwd or path.
            # Assuming user runs from project root.
            subprocess.run(cmd, check=True)
        except subprocess.CalledProcessError as e:
            print(f"Error running simulation: {e}")
            sys.exit(1)
        except KeyboardInterrupt:
            print("\nBatch execution interrupted by user.")
            sys.exit(1)

if __name__ == "__main__":
    main()
