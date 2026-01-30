
import sys
import os

sys.path.insert(0, os.getcwd())

from src.common.pricing_defaults import resolve_index_future_point_value

symbols = ["IF", "IH", "IC", "IM", "MNQ", "NQ", "ES", "MES"]
print("Symbol Point Values:")
for s in symbols:
    pv = resolve_index_future_point_value(s)
    print(f"{s}: {pv}")

# User scenario
entry = 16939.77
exit_price = 16992.90
diff = exit_price - entry
reported_pnl = 7651.19

print(f"\nScenario:")
print(f"Entry: {entry}")
print(f"Exit: {exit_price}")
print(f"Diff: {diff:.2f}")
print(f"Reported PnL: {reported_pnl}")
print(f"Implied Multiplier (Qty * PV): {reported_pnl / diff:.4f}")

# Check against symbols
for s in symbols:
    pv = resolve_index_future_point_value(s) or 1.0
    implied_qty = (reported_pnl / diff) / pv
    print(f"If Symbol={s} (PV={pv}): Implied Qty = {implied_qty:.4f}")

# Check if Qty=1
for s in symbols:
    pv = resolve_index_future_point_value(s) or 1.0
    pnl = diff * 1 * pv
    print(f"If Symbol={s}, Qty=1: PnL = {pnl:.2f}")
