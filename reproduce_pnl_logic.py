
import sys
import os
sys.path.insert(0, os.getcwd())
from src.common.pricing_defaults import resolve_index_future_point_value

symbol = "MNQ"
point_value = resolve_index_future_point_value(symbol)
print(f"Symbol: {symbol}, Point Value: {point_value}")

symbol = "IF"
point_value = resolve_index_future_point_value(symbol)
print(f"Symbol: {symbol}, Point Value: {point_value}")

entry = 16939.77
exit = 16992.90
qty = 1
diff = exit - entry
pnl_mnq = diff * qty * 2.0
pnl_if = diff * qty * 300.0
print(f"Entry: {entry}, Exit: {exit}, Diff: {diff}")
print(f"PnL (MNQ=2.0, Qty=1): {pnl_mnq}")
print(f"PnL (IF=300.0, Qty=1): {pnl_if}")

# Reverse engineer 7651.19
target_pnl = 7651.19
implied_multiplier = target_pnl / diff
print(f"Implied Multiplier (Qty * PV): {implied_multiplier}")

if 2.0 > 0:
    implied_qty_mnq = implied_multiplier / 2.0
    print(f"Implied Qty if MNQ (PV=2.0): {implied_qty_mnq}")

if 300.0 > 0:
    implied_qty_if = implied_multiplier / 300.0
    print(f"Implied Qty if IF (PV=300.0): {implied_qty_if}")
