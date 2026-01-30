
import sys
import os
sys.path.insert(0, os.getcwd())

from src.common.pricing_defaults import resolve_index_future_point_value
from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy

def test_pnl_logic():
    symbol = "MNQ"
    pv = resolve_index_future_point_value(symbol)
    print(f"Symbol: {symbol}, Point Value: {pv}")
    
    strat = FiveMinuteMomentumStrategy(symbol=symbol)
    qty = strat._determine_quantity(17000.0)
    print(f"Strategy Default Quantity: {strat.default_quantity}")
    print(f"Determined Quantity: {qty}")
    
    entry = 16939.77
    exit = 16992.90
    diff = exit - entry
    pnl = diff * qty * pv
    print(f"Entry: {entry}, Exit: {exit}, Diff: {diff:.2f}")
    print(f"Calculated PnL: {pnl:.2f}")
    
    # Check for IF
    symbol_if = "IF"
    pv_if = resolve_index_future_point_value(symbol_if)
    print(f"Symbol: {symbol_if}, Point Value: {pv_if}")
    pnl_if = diff * 1 * pv_if
    print(f"Calculated PnL (IF, Q=1): {pnl_if:.2f}")

    # Check for NQ
    symbol_nq = "NQ"
    pv_nq = resolve_index_future_point_value(symbol_nq)
    print(f"Symbol: {symbol_nq}, Point Value: {pv_nq}")
    pnl_nq = diff * 1 * pv_nq
    print(f"Calculated PnL (NQ, Q=1): {pnl_nq:.2f}")

if __name__ == "__main__":
    test_pnl_logic()
