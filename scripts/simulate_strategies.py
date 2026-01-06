import logging
import sys
import os
import math
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List

# Add project root to path
sys.path.append(os.getcwd())

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("Simulation")

try:
    from src.strategies.mean_reversion_strategy import MeanReversionStrategy
    from src.strategies.orb_fvg import OpeningRangeBreakoutStrategy
    from src.strategies.brr_strategy import BRRStrategy
    from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy
except ImportError as e:
    logger.error(f"Import failed: {e}. Please run from project root.")
    sys.exit(1)

def create_candle(
    start_time: datetime,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    volume: float = 1000.0,
    interval: str = "1m"
) -> Dict[str, Any]:
    """Helper to create a candle dictionary."""
    duration = timedelta(minutes=1)
    if interval == "5m":
        duration = timedelta(minutes=5)
    elif interval == "1h":
        duration = timedelta(hours=1)
        
    end_time = start_time + duration
    return {
        "start": start_time,
        "end": end_time,
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "close": close_p,
        "volume": volume,
        "is_closed": True
    }

def simulate_mean_reversion():
    logger.info("=== Simulating MeanReversionStrategy ===")
    strategy = MeanReversionStrategy(name="test_mr")
    base_time = datetime.now(timezone.utc)
    price = 100.0
    for i in range(25):
        c = create_candle(base_time + timedelta(minutes=i), price, price+1, price-1, price, interval="5m")
        strategy.on_candle(c)
    logger.info("Feeding drop...")
    for i in range(25, 35):
        price -= 2.0 
        c = create_candle(base_time + timedelta(minutes=i*5), price+1, price+1, price-1, price, interval="5m")
        strategy.on_candle(c)
    logger.info("Feeding reversal...")
    c = create_candle(base_time + timedelta(minutes=35*5), price, price+2, price, price+1.5, interval="5m")
    strategy.on_candle(c)
    logger.info("Simulation MeanReversion finished.")

def simulate_orb_fvg():
    logger.info("=== Simulating ORBFVGBreakoutStrategy ===")
    strategy = OpeningRangeBreakoutStrategy(
        name="test_orb",
        session_open_time="09:30",
        opening_range_minutes=15,
        symbol="NQ",
        session_timezone="UTC"
    )
    today = datetime.now(timezone.utc).date()
    base_time = datetime.combine(today, datetime.strptime("09:30", "%H:%M").time()).replace(tzinfo=timezone.utc)
    logger.info(f"Starting session at {base_time} (UTC)")
    for i in range(15):
        t = base_time + timedelta(minutes=i)
        p_open = 105
        p_close = 105
        p_high = 110 if i == 0 else 108
        p_low = 100 if i == 1 else 102
        c = create_candle(t, p_open, p_high, p_low, p_close)
        strategy.on_candle(c)
    t_break = base_time + timedelta(minutes=15)
    c_break = create_candle(t_break, 110, 112.5, 110, 112)
    strategy.on_candle(c_break)
    t1 = base_time + timedelta(minutes=16)
    c1 = create_candle(t1, 112, 114, 112, 114) 
    strategy.on_candle(c1)
    t2 = base_time + timedelta(minutes=17)
    c2 = create_candle(t2, 115, 116, 115, 116) 
    strategy.on_candle(c2)
    t3 = base_time + timedelta(minutes=18)
    c3 = create_candle(t3, 116, 118, 116, 118) 
    strategy.on_candle(c3)
    logger.info("Simulation ORB finished.")

def simulate_brr():
    logger.info("=== Simulating BRRStrategy ===")
    strategy = BRRStrategy(
        name="test_brr",
        level_lookback=10,
        retest_window=5,
        rejection_window=5,
        use_fibonacci_confirmation=False
    )
    # Monkey patch to bypass fib check
    strategy._passes_fibonacci = lambda *args: True
    
    strategy._bias_warmup_bars = lambda x: 0
    if "15m" in strategy._trend_trackers:
        strategy._trend_trackers["15m"][21].value = 100.0
        strategy._trend_trackers["15m"][21].ready = True
        strategy._trend_trackers["15m"][50].value = 90.0
        strategy._trend_trackers["15m"][50].ready = True
    
    base_time = datetime.now(timezone.utc).replace(minute=10, second=0)

    # 1. Establish Level
    for i in range(15):
        t = base_time + timedelta(minutes=i)
        c = create_candle(t, 98, 100, 98, 99)
        strategy.on_candle(c)
        
    # 2. Breakout
    logger.info("Feeding breakout...")
    t_break = base_time + timedelta(minutes=15)
    c_break = create_candle(t_break, 100, 102, 100, 101.8)
    strategy.on_candle(c_break)
    
    # 3. Retest
    logger.info("Feeding retest...")
    t_retest = base_time + timedelta(minutes=16)
    c_retest = create_candle(t_retest, 100.05, 100.2, 100.0, 100.05) 
    strategy.on_candle(c_retest)
    
    # 4. Rejection
    logger.info("Feeding rejection...")
    t_reject = base_time + timedelta(minutes=17)
    c_reject = create_candle(t_reject, 100.2, 102.1, 99.0, 102.0) 
    strategy.on_candle(c_reject)
    
    logger.info("Simulation BRR finished.")

def simulate_momentum():
    logger.info("=== Simulating FiveMinuteMomentumStrategy ===")
    strategy = FiveMinuteMomentumStrategy(name="test_mom")
    
    strategy._five_ema_values[21] = 105.0
    strategy._five_ema_values[50] = 103.0
    strategy._five_ema_values[200] = 100.0
    for period, val in strategy._five_ema_values.items():
        if val is not None:
            strategy._ema_5m[period].value = val
            strategy._ema_5m[period].ready = True

    strategy._hourly_bias_value = "long"
    
    for _ in range(50):
        strategy._history["5m"].append({}) 
        strategy._history["1h"].append({}) 
    for x in range(20):
        strategy._rsi_5m.update(60.0) 

    base_time = datetime.now(timezone.utc).replace(minute=10, second=0)
    
    logger.info(f"Bias before touch: {strategy._hourly_bias_value}")
    logger.info("Feeding Touch candle...")
    c_touch = create_candle(base_time, 105.5, 106, 104.5, 105.8)
    strategy.on_candle(c_touch)
    logger.info(f"Bias after touch: {strategy._hourly_bias_value}")
    
    logger.info("Feeding Push candle...")
    t_push = base_time + timedelta(minutes=5)
    c_push = create_candle(t_push, 105.2, 106.5, 105.2, 106.2) 
    strategy.on_candle(c_push)
    
    logger.info("Simulation Momentum finished.")

if __name__ == "__main__":
    try:
        simulate_mean_reversion()
        print("-" * 50)
        simulate_orb_fvg()
        print("-" * 50)
        simulate_brr()
        print("-" * 50)
        simulate_momentum()
    except Exception as e:
        logger.exception("Simulation failed")
