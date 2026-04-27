# Strategy Simulation & Replay Guide

This guide explains how to use the `scripts/simulate_strategies.py` script to test and simulate candle-based strategies using historical market data.

## Overview

The `simulate_strategies.py` script provides a framework for:
1.  **Historical Replay**: Replaying historical K-line (candle) data to verify strategy logic, signal generation, and exit execution.
2.  **Performance Metrics**: Calculating key performance indicators (PnL, Win Rate, Sharpe Ratio, Max Drawdown) based on the replay.
3.  **Synthetic Simulation**: Running strategies against synthetic/generated data patterns (default behavior if `--replay` is not used).

## Prerequisites

1.  **Backend Services**: The **Market Data Service** must be running to serve historical data or metadata.
    ```bash
    ./scripts/run/backend.sh start market_data
    ```
2.  **Market Data**: You need historical data for the symbol and timeframes you intend to test. You can use the `--auto-backfill` flag to download missing data automatically, or run `scripts/data/run_backfill.py` beforehand.

## Usage

### Basic Command Structure

```bash
python scripts/simulate_strategies.py \
  --symbol <SYMBOL> \
  --intervals <INTERVALS> \
  --start <START_DATE> \
  --end <END_DATE> \
  --market-data-url <URL> \
  --strategy <STRATEGY_NAME> \
  --replay \
  [--auto-backfill] \
  [--forbid-pyramiding] \
  [--max-position <SIZE>] \
  [--rr-ratio <RATIO>] \
  [--risk-amount <AMOUNT>]
```

### Arguments

| Argument | Required | Description | Example |
| :--- | :---: | :--- | :--- |
| `--symbol` | Yes | Instrument symbol to simulate. | `MNQ` |
| `--intervals` | Yes | Comma-separated list of K-line intervals required by the strategy. | `1m,5m,1h` |
| `--start` | Yes | Start timestamp (ISO 8601). | `2024-01-01T00:00:00Z` |
| `--end` | Yes | End timestamp (ISO 8601). | `2024-01-31T00:00:00Z` |
| `--market-data-url` | Yes | URL of the Market Data Service. | `http://localhost:8102` |
| `--strategy` | No | Strategy to test. Default: `mean_reversion`. | `brr`, `momentum` |
| `--replay` | No | **Crucial Flag**. If present, runs historical replay. If omitted, runs synthetic simulation. | (flag) |
| `--auto-backfill` | No | Automatically run backfill for missing data ranges before simulation. | (flag) |
| `--rr-ratio` | No | Override strategy exit logic with a Fixed Risk-Reward ratio. | `2.0` |
| `--risk-amount` | No | Override strategy exit logic with a Fixed Risk Amount (currency). | `500` |
| `--forbid-pyramiding` | No | Disallow adding to existing positions during replay. | (flag) |
| `--max-position` | No | Maximum absolute position size allowed during replay. | `4` |
| `--data-root` | No | Directory for local data cache. Default: `data/market-data`. | `/tmp/data` |

## Supported Strategies

Use these keys with the `--strategy` argument:

| Key | Strategy Class | Description |
| :--- | :--- | :--- |
| `mean_reversion` | `MeanReversionStrategy` | Basic mean reversion logic. |
| `orb_fvg` | `OpeningRangeBreakoutStrategy` | Opening Range Breakout (defaults to 09:30 UTC open, 15m range). |
| `brr` | `BRRStrategy` | Breakout-Retest-Rejection strategy. |
| `momentum` | `FiveMinuteMomentumStrategy` | Multi-timeframe momentum (requires `5m` and `1h` data). |

## Examples

### 1. Basic Replay (Mean Reversion)

Simulate Mean Reversion on `MNQ` for January 2024 using 1-minute data:

```bash
python scripts/simulate_strategies.py \
  --symbol MNQ \
  --intervals 1m \
  --start 2024-01-01T00:00:00Z \
  --end 2024-01-31T23:59:59Z \
  --market-data-url http://localhost:8102 \
  --strategy mean_reversion \
  --replay \
  --auto-backfill
```

### 2. Multi-Timeframe Strategy (Momentum)

The Momentum strategy requires both `5m` and `1h` data. Note the comma-separated intervals:

```bash
python scripts/simulate_strategies.py \
  --symbol MNQ \
  --intervals "5m,1h" \
  --start 2024-01-01T00:00:00Z \
  --end 2024-01-07T23:59:59Z \
  --market-data-url http://localhost:8102 \
  --strategy momentum \
  --replay
```

### 3. Testing Exit Logic Overrides

Force a Fixed Risk-Reward ratio of 1.5, ignoring the strategy's internal dynamic exit logic (unless the strategy sets explicit SL/TP on order submission):

```bash
python scripts/simulate_strategies.py \
  --symbol MNQ \
  --intervals 1m \
  --start 2024-01-01T00:00:00Z \
  --end 2024-01-02T23:59:59Z \
  --market-data-url http://localhost:8102 \
  --strategy brr \
  --replay \
  --rr-ratio 1.5
```

### 4. Dynamic ORB Breakout Strategy

Simulate Dynamic ORB Breakout on `MNQ`:

```bash
python scripts/simulate_strategies.py \
  --symbol MNQ \
  --intervals 5m \
  --start 2024-01-01T00:00:00Z \
  --end 2024-01-31T23:59:59Z \
  --market-data-url http://localhost:8102 \
  --strategy dynamic_orb_breakout \
  --replay
```

### 5. Buy The Dip Strategy

Simulate Buy The Dip on `MNQ`:

```bash
python scripts/simulate_strategies.py \
  --symbol MNQ \
  --intervals 5m \
  --start 2024-01-01T00:00:00Z \
  --end 2024-01-31T23:59:59Z \
  --market-data-url http://localhost:8102 \
  --strategy buy_the_dip \
  --replay
```

## Batch Symbol Max Position

When generating batch configs, you can attach a max position to each symbol using `SYMBOL-N`, for example `MNQ-4` or `MES-8`. The batch runner will pass `--max-position` with the provided value for that symbol.

## Output

The script provides two types of output:

1.  **Logs (stderr)**: Progress information, backfill status, and a summary table of performance metrics.
    ```text
    ...
    Performance Summary
      Trades         15
      Total PnL      1250.00
      Win Rate       60.00%
      Sharpe         1.85
    ...
    ```

2.  **JSON Report (stdout)**: A full JSON object containing:
    *   Configuration (`strategy`, `symbol`, `intervals`, etc.)
    *   `summary`: The calculated metrics.
    *   `equity_curve`: Time-series data of account equity.
    *   `trades`: Detailed list of every trade (entry/exit time, price, reason, PnL).

You can pipe the JSON output to a file for analysis:
```bash
python scripts/simulate_strategies.py ... > simulation_results.json
```
