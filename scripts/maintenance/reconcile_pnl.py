from __future__ import annotations

import asyncio
import csv
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ati_shared_sdk.database import create_async_engine, create_session_factory
from src.orders.repository import OrderRepository
from src.orders.models import OrderRecord, OrderStatus


@dataclass
class Lot:
    side: str
    price: float
    qty: float


def _is_open(notes: str | None) -> bool | None:
    if notes is None:
        return None
    t = notes.lower()
    for key in ("open", "开仓", "enter", "建立"):
        if key in t:
            return True
    for key in ("close", "平仓", "exit", "了结"):
        if key in t:
            return False
    return None


def _parse_side(action: str | None, side: str | None) -> str | None:
    a = (action or "").strip().upper()
    s = (side or "").strip().upper()
    if s in {"LONG", "SHORT"}:
        return s
    if a == "BUY":
        return "LONG"
    if a == "SELL":
        return "SHORT"
    return None


def _realized_pnl_for_match(open_side: str, open_price: float, close_price: float, qty: float) -> float:
    if open_side == "LONG":
        return (close_price - open_price) * qty
    return (open_price - close_price) * qty


def _f(v: Any) -> float:
    try:
        return float(v)
    except Exception:
        return 0.0


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if value in (None, ""):
        return None
    t = str(value).strip()
    if not t:
        return None
    t = t.replace(" ", "T", 1)
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    return d


async def _load_filled_orders(repo: OrderRepository, *, strategy: str | None) -> list[OrderRecord]:
    from src.orders.models import OrderQuery

    q = OrderQuery(strategy=strategy)
    q.statuses = [OrderStatus.FILLED]
    q.offset = 0
    q.limit = 100000
    items = await repo.list(q)
    items = [o for o in items if o.status == OrderStatus.FILLED]
    items.sort(key=lambda x: (_dt(x.executed_at) or _dt(x.created_at) or datetime.now(timezone.utc)))
    return items


def _group_key(order: OrderRecord) -> tuple[str | None, str | None]:
    symbol = getattr(order, "symbol", None)
    strategy = getattr(order, "strategy", None)
    return strategy, symbol


def _compute_group_ledger(orders: Iterable[OrderRecord]) -> dict[str, Any]:
    lots: list[Lot] = []
    realized = 0.0
    order_rows: list[dict[str, Any]] = []
    for o in orders:
        side = _parse_side(getattr(o, "action", None), getattr(o, "side", None))
        qty = _f(getattr(o, "filled_quantity", None) or getattr(o, "quantity", None))
        price = _f(getattr(o, "fill_price", None) or getattr(o, "avg_fill_price", None) or getattr(o, "price", None))
        role = _is_open(getattr(o, "notes", None))
        if role is None and side is not None:
            role = True if getattr(o, "action", None) in ("BUY", "Buy") and side == "LONG" else None
            if role is None and getattr(o, "action", None) in ("SELL", "Sell") and side == "SHORT":
                role = True
            if role is None:
                if getattr(o, "action", None) in ("SELL", "Sell") and side == "LONG":
                    role = False
                elif getattr(o, "action", None) in ("BUY", "Buy") and side == "SHORT":
                    role = False
        if side is None or qty <= 0 or price <= 0:
            continue
        if role is True:
            lots.append(Lot(side=side, price=price, qty=qty))
            order_rows.append(
                {
                    "order_id": getattr(o, "id", None),
                    "ib_order_id": getattr(o, "ib_order_id", None),
                    "executed_at": getattr(o, "executed_at", None),
                    "role": "OPEN",
                    "expected_realized": None,
                    "stored_pnl": getattr(o, "pnl", None) or getattr(o, "realized_pnl", None),
                }
            )
            continue
        if role is False:
            remaining = qty
            i = 0
            order_realized = 0.0
            while remaining > 0 and i < len(lots):
                lot = lots[i]
                if lot.side == side:
                    i += 1
                    continue
                match_qty = min(remaining, lot.qty)
                pnl_piece = _realized_pnl_for_match(lot.side, lot.price, price, match_qty)
                realized += pnl_piece
                order_realized += pnl_piece
                lot.qty -= match_qty
                remaining -= match_qty
                if lot.qty <= 0:
                    lots.pop(i)
                else:
                    i += 1
            order_rows.append(
                {
                    "order_id": getattr(o, "id", None),
                    "ib_order_id": getattr(o, "ib_order_id", None),
                    "executed_at": getattr(o, "executed_at", None),
                    "role": "CLOSE",
                    "expected_realized": order_realized,
                    "stored_pnl": getattr(o, "pnl", None) or getattr(o, "realized_pnl", None),
                }
            )
            continue
    return {"realized": realized, "orders": order_rows}


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


async def reconcile(strategy: str | None = None) -> dict[str, Any]:
    from dotenv import load_dotenv
    from ati_shared_sdk.database.settings import DatabaseSettings

    load_dotenv()
    settings = DatabaseSettings.from_env()
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)
    repo = OrderRepository(session_factory)

    orders = await _load_filled_orders(repo, strategy=strategy)
    groups: dict[tuple[str | None, str | None], list[OrderRecord]] = {}
    for o in orders:
        k = _group_key(o)
        groups.setdefault(k, []).append(o)

    rows: list[dict[str, Any]] = []
    large_diffs: list[dict[str, Any]] = []
    abs_diff_sum = 0.0
    abs_expected_sum = 0.0

    for (strategy_id, symbol), items in groups.items():
        ledger = _compute_group_ledger(items)
        realized_expected = float(ledger.get("realized", 0.0))
        stored_sum = 0.0
        for o in items:
            if getattr(o, "pnl", None) is not None:
                stored_sum += _f(getattr(o, "pnl", None))
            elif getattr(o, "realized_pnl", None) is not None:
                stored_sum += _f(getattr(o, "realized_pnl", None))
        diff = realized_expected - stored_sum
        abs_diff_sum += abs(diff)
        abs_expected_sum += abs(realized_expected)
        rows.append(
            {
                "strategy": strategy_id or "",
                "symbol": symbol or "",
                "realized_expected": realized_expected,
                "stored_sum": stored_sum,
                "diff": diff,
                "diff_ratio": (diff / realized_expected) if realized_expected else None,
            }
        )
        if abs(realized_expected) > 0 and abs(diff / realized_expected) >= 0.05:
            large_diffs.append(rows[-1])

        detail_csv = Path("reports") / f"pnl_reconciliation_details_{strategy_id or 'NA'}_{symbol or 'NA'}.csv"
        try:
            with detail_csv.open("w", newline="") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=[
                        "order_id",
                        "ib_order_id",
                        "executed_at",
                        "role",
                        "expected_realized",
                        "stored_pnl",
                        "diff",
                        "diff_ratio",
                    ],
                )
                writer.writeheader()
                for r in ledger.get("orders", []) or []:
                    stored = r.get("stored_pnl")
                    expected = r.get("expected_realized")
                    diff_o = (expected - stored) if (expected is not None and stored is not None) else None
                    ratio_o = (diff_o / expected) if (diff_o is not None and expected) else None
                    writer.writerow(
                        {
                            **r,
                            "diff": diff_o,
                            "diff_ratio": ratio_o,
                        }
                    )
        except Exception:
            pass

    report_dir = Path("reports")
    _ensure_dir(report_dir)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    csv_path = report_dir / f"pnl_reconciliation_{timestamp}.csv"
    with csv_path.open("w", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["strategy", "symbol", "realized_expected", "stored_sum", "diff", "diff_ratio"],
        )
        writer.writeheader()
        for r in rows:
            writer.writerow(r)

    summary = {
        "groups": len(groups),
        "error_rate": (abs_diff_sum / abs_expected_sum) if abs_expected_sum else None,
        "large_diff_groups": len(large_diffs),
        "csv": str(csv_path),
    }

    await engine.dispose()
    return summary


def _print_summary(summary: dict[str, Any]) -> None:
    print(
        f"[summary] groups={summary.get('groups')} error_rate={summary.get('error_rate')} large_diff_groups={summary.get('large_diff_groups')} csv={summary.get('csv')}"
    )


async def main() -> None:
    strategy = os.environ.get("RECONCILE_STRATEGY")
    summary = await reconcile(strategy=strategy)
    _print_summary(summary)


if __name__ == "__main__":
    asyncio.run(main())
