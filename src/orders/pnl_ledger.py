from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Tuple


@dataclass
class Lot:
    side: str
    price: float
    qty: float


class PositionLedger:
    def __init__(self) -> None:
        self._lots: List[Lot] = []

    def add_open(self, side: str, price: float, qty: float) -> None:
        if not side or qty <= 0 or price <= 0:
            return
        self._lots.append(Lot(side=side.upper(), price=float(price), qty=float(qty)))

    def apply_close(self, side: str, price: float, qty: float) -> float:
        realized = 0.0
        remaining = float(qty)
        i = 0
        close_side = side.upper()
        while remaining > 0 and i < len(self._lots):
            lot = self._lots[i]
            if lot.side == close_side:
                i += 1
                continue
            match_qty = min(remaining, lot.qty)
            if lot.side == "LONG":
                realized += (price - lot.price) * match_qty
            else:
                realized += (lot.price - price) * match_qty
            lot.qty -= match_qty
            remaining -= match_qty
            if lot.qty <= 0:
                self._lots.pop(i)
            else:
                i += 1
        return realized


def compute_realized_for_orders(rows: Iterable[Tuple[str, float, float, bool]]) -> float:
    ledger = PositionLedger()
    total = 0.0
    for side, price, qty, is_open in rows:
        if is_open:
            ledger.add_open(side, price, qty)
        else:
            total += ledger.apply_close(side, price, qty)
    return total

