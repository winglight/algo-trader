
import sys
import os
sys.path.insert(0, os.getcwd())

from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy
from src.common.pricing_defaults import resolve_index_future_point_value

def test_qty():
    print(f"MNQ Point Value: {resolve_index_future_point_value('MNQ')}")
    print(f"IF Point Value: {resolve_index_future_point_value('IF')}")
    
    strategy = FiveMinuteMomentumStrategy(symbol="MNQ")
    
    # Simulate config injection
    class Config:
        risk_amount = 80.0
    
    strategy.exit_config = Config()
    
    entry = 16939.77
    buffer = entry * 0.0008 # 13.55
    stop = entry - buffer # 16926.22
    
    qty = strategy._determine_quantity(entry, stop)
    print(f"Entry: {entry}, Stop: {stop}, Dist: {entry-stop}")
    print(f"Calculated Qty for MNQ (Risk 80): {qty}")
    
    # Test with IF
    strategy_if = FiveMinuteMomentumStrategy(symbol="IF")
    strategy_if.exit_config = Config()
    qty_if = strategy_if._determine_quantity(entry, stop)
    print(f"Calculated Qty for IF (Risk 80): {qty_if}")

    # Calculate PnL for Qty
    diff = 53.13
    pnl_mnq = diff * qty * 2.0
    print(f"PnL for MNQ: {pnl_mnq}")
    
    pnl_if = diff * qty_if * 300.0
    print(f"PnL for IF: {pnl_if}")

if __name__ == "__main__":
    test_qty()
