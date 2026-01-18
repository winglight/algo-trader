
import asyncio
import sys
import os
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Any

# Ensure project root is in path
sys.path.insert(0, os.getcwd())

from src.strategies.brr_strategy import BRRStrategy
from scripts.run.simulate_strategies import CandleReplayEngine

# Configure Logging
# Note: simulate_strategies.py configures logging on import, so we need to adjust levels
logging.getLogger().setLevel(logging.DEBUG)
logging.getLogger("strategy").setLevel(logging.DEBUG)
logging.getLogger("strategy.test_brr").setLevel(logging.DEBUG)

logger = logging.getLogger("verify_replay")

def create_candle(
    timestamp: datetime,
    open_p: float,
    high: float,
    low: float,
    close_p: float,
    volume: int = 1000,
    interval: str = "1m"
) -> Dict[str, Any]:
    # timestamp is treated as close time (end)
    delta = timedelta(minutes=1) if interval == "1m" else timedelta(hours=1)
    start = timestamp - delta
    return {
        "timestamp": timestamp,
        "start": start,
        "end": timestamp,
        "open": open_p,
        "high": high,
        "low": low,
        "close": close_p,
        "volume": volume,
        "interval": interval,
        "symbol": "MNQ"
    }

async def run_verification():
    logger.info("Generating synthetic data...")
    
    start_time = datetime(2026, 1, 12, 10, 0, 0, tzinfo=timezone.utc)
    
    # 1. Generate 1m data for Trend Alignment (Uptrend)
    # We need at least 750 bars for 15m EMA50 warmup (15 * 50 = 750)
    # Let's generate 800 bars of steady uptrend.
    candles_1m = []
    price = 15000.0
    
    # Start 1000 minutes before the pattern
    start_time = datetime(2026, 1, 12, 10, 0, 0, tzinfo=timezone.utc)
    setup_start_time = start_time - timedelta(minutes=1000)
    
    for i in range(1000):
        t = setup_start_time + timedelta(minutes=i)
        # Steady uptrend: +0.5 per minute
        price += 0.5
        open_p = price
        close_p = price + 0.2
        high = close_p + 0.1
        low = open_p - 0.1
        candles_1m.append(create_candle(t, open_p, high, low, close_p, interval="1m"))
        
    current_time = start_time
    price = candles_1m[-1]["close"]
    
    # Phase 1: Consolidation / Resistance at 16000
    # 30 bars ranging 15990-16000 (increased from 10 to satisfy level_lookback=20)
    for i in range(30):
        t = current_time + timedelta(minutes=i)
        candles_1m.append(create_candle(t, 15995, 16000, 15990, 15995))
        
    current_time += timedelta(minutes=30)
    
    # Phase 2: BREAKOUT Candle (Bar 11)
    # Needs body > 65%
    # Open 15995, Close 16020. Range 25. Body 25. Ratio 1.0.
    breakout_bar = create_candle(current_time, 15995, 16020, 15995, 16020)
    candles_1m.append(breakout_bar)
    logger.info(f"Breakout Bar at {current_time}: High {breakout_bar['high']}")
    
    current_time += timedelta(minutes=1)
    
    # Phase 3: Retest (Pullback to ~16000)
    # 2 bars dropping
    for i in range(2):
        t = current_time + timedelta(minutes=i)
        candles_1m.append(create_candle(t, 16015 - i*5, 16015 - i*5 + 2, 16010 - i*5, 16010 - i*5))
        
    current_time += timedelta(minutes=2)
    
    # Phase 4: REJECTION Candle (Bar 14)
    # Needs to wick below 16000 and close strong.
    # Level is approx 16000 (from consolidation highs).
    # Open 16002, Low 15998 (pierce level), Close 16010, High 16012.
    # Range: 16012 - 15998 = 14
    # Body: 16010 - 16002 = 8. Ratio: 8/14 = 0.57 (> 0.55 required)
    # Wick (Lower): 16002 - 15998 = 4. Ratio: 4/14 = 0.28 (~0.35 required?)
    # Let's make the wick more pronounced.
    # Open 16005, Low 15998, Close 16018, High 16018.
    # Range: 20. Body: 13 (0.65). Lower Wick: 7 (0.35). Perfect.
    rejection_bar = create_candle(current_time, 16005, 16018, 15998, 16018)
    candles_1m.append(rejection_bar)
    logger.info(f"Rejection Bar at {current_time}")
    
    current_time += timedelta(minutes=1)
    
    # Phase 5: Follow through (Profit)
    # Target is ~16077 (Entry 16018 + 60)
    # We need to reach it.
    for i in range(40):
        t = current_time + timedelta(minutes=i)
        # Price increases 2.0 per minute -> 80 points in 40 mins -> 16098
        candles_1m.append(create_candle(t, 16018 + i*2, 16020 + i*2, 16015 + i*2, 16020 + i*2))

    # Aggregate 1m to 15m
    logger.info("Aggregating 1m to 15m...")
    candles_15m = []
    current_bucket = []
    bucket_start = None
    
    for c in candles_1m:
        # Align to 15m boundaries
        ts = c["end"] # Using end time as reference
        # Bucket start is floor(ts, 15m)
        minute = ts.minute
        minute_floor = (minute // 15) * 15
        b_start = ts.replace(minute=minute_floor, second=0, microsecond=0)
        
        if bucket_start is None:
            bucket_start = b_start
            
        if b_start > bucket_start:
            # Close previous bucket
            if current_bucket:
                high = max(x["high"] for x in current_bucket)
                low = min(x["low"] for x in current_bucket)
                open_p = current_bucket[0]["open"]
                close_p = current_bucket[-1]["close"]
                volume = sum(x["volume"] for x in current_bucket)
                # Timestamp for 15m bar usually marks the end or start?
                # Strategy expects 'end' for updating trend.
                # If 1m bar end is 10:01, it belongs to 10:00-10:15 bucket.
                # The bucket ends at 10:15.
                b_end = bucket_start + timedelta(minutes=15)
                
                candles_15m.append({
                    "timestamp": b_end,
                    "start": bucket_start,
                    "end": b_end,
                    "open": open_p,
                    "high": high,
                    "low": low,
                    "close": close_p,
                    "volume": volume,
                    "interval": "15m",
                    "symbol": "MNQ"
                })
            current_bucket = []
            bucket_start = b_start
            
        current_bucket.append(c)
        
    # Flush last bucket
    if current_bucket:
        high = max(x["high"] for x in current_bucket)
        low = min(x["low"] for x in current_bucket)
        open_p = current_bucket[0]["open"]
        close_p = current_bucket[-1]["close"]
        volume = sum(x["volume"] for x in current_bucket)
        b_end = bucket_start + timedelta(minutes=15)
        candles_15m.append({
            "timestamp": b_end,
            "start": bucket_start,
            "end": b_end,
            "open": open_p,
            "high": high,
            "low": low,
            "close": close_p,
            "volume": volume,
            "interval": "15m",
            "symbol": "MNQ"
        })

    candles = {
        "1m": candles_1m,
        "15m": candles_15m
    }
    
    logger.info(f"Created {len(candles_1m)} 1m bars and {len(candles_15m)} 15m bars.")

    strategy = BRRStrategy(name="test_brr", symbol="MNQ", history_limit=20)
    
    # Force state to avoid waiting for warmup if possible, 
    # but the strategy needs to calculate indicators.
    # The 1000 1m bars should be enough for 15m EMA50.
    
    engine = CandleReplayEngine(strategy, candles)
    logger.info("Starting replay...")
    results = await engine.replay()
    
    print("\nResults:")
    print(f"Trades: {len(results['trades'])}")
    for trade in results['trades']:
        print(f"Trade: {trade.side} Entry: {trade.entry_price} Exit: {trade.exit_price} PnL: {trade.pnl}")
        
    if len(results['trades']) > 0:
        print("SUCCESS: Trades generated.")
    else:
        print("FAILURE: No trades generated.")
        # Debugging hints
        # print("Check log file for details.")

if __name__ == "__main__":
    asyncio.run(run_verification())
