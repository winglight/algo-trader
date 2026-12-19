"""Realized order amounts from the stored execution fields and explicit entry links."""

from decimal import Decimal, InvalidOperation

from ati_shared_sdk.common.pricing_defaults import resolve_index_future_point_value
from src.orders.models import OrderRecord


def _number(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return None
    return number if number.is_finite() else None


def _matched_entries(order: OrderRecord) -> dict[int, Decimal]:
    entries: dict[int, Decimal] = {}
    for link in order.entry_order_links or ():
        quantity = _number(link.get("quantity"))
        order_id = str(link.get("order_id", ""))
        if not order_id.isascii() or not order_id.isdecimal() or len(order_id) > 20 or quantity is None or quantity <= 0:
            return {}
        entry_id = int(order_id)
        entries[entry_id] = entries.get(entry_id, Decimal(0)) + quantity
    return entries


def _price(order: OrderRecord) -> Decimal | None:
    return _number(order.avg_fill_price if order.avg_fill_price is not None else order.fill_price)


def _same_instrument(exit_order: OrderRecord, entry: OrderRecord) -> bool:
    if exit_order.symbol != entry.symbol:
        return False
    for field in ("contract_fingerprint", "instrument_id", "local_symbol"):
        a, b = getattr(exit_order, field), getattr(entry, field)
        if a and b:
            return a == b
    return str(exit_order.sec_type or "").upper() in {"STK", "ETF"}


def _linked_close_pnl(order: OrderRecord, links: dict[int, Decimal], entries: dict[int, OrderRecord]) -> Decimal | None:
    quantity = _number(order.filled_quantity)
    price, commission = _price(order), _number(order.commission)
    sec_type = str(order.sec_type or "").upper()
    multiplier = _number(resolve_index_future_point_value(order.symbol)) if sec_type in {"FUT", "FUTURE"} else (
        Decimal(1) if sec_type in {"STK", "ETF"} else None
    )
    if (not quantity or quantity != sum(links.values()) or price is None or commission is None
            or not multiplier or not order.account or not order.adapter_id or order.side is None):
        return None
    amount = -abs(commission)
    for entry_id, matched in links.items():
        entry = entries.get(entry_id)
        if (entry is None or entry.adapter_id != order.adapter_id or entry.account != order.account
                or entry.side is None or entry.side == order.side or not _same_instrument(order, entry)):
            return None
        entry_price, entry_qty, entry_fee = _price(entry), _number(entry.filled_quantity), _number(entry.commission)
        if entry_price is None or entry_qty is None or entry_qty < matched or entry_fee is None:
            return None
        delta = price - entry_price if getattr(entry.side, "value", entry.side) == "BUY" else entry_price - price
        amount += delta * matched * multiplier - abs(entry_fee) * matched / entry_qty
    return amount


async def apply_order_amounts(repository, records: list[OrderRecord], payloads: list[dict]) -> None:
    links_by_id = {record.id: _matched_entries(record) for record, payload in zip(records, payloads, strict=True)
                   if payload.get("position_effect") in {"CLOSE", "REDUCE"} and record.filled_quantity}
    entries = {record.id: record for record in records}
    missing = {entry_id for links in links_by_id.values() for entry_id in links} - entries.keys()
    if missing:
        entries.update((row.id, row) for row in await repository.read_order_entries(missing))
    for record, payload in zip(records, payloads, strict=True):
        reported = _number(record.realized_pnl if record.realized_pnl is not None else record.pnl)
        links = links_by_id.get(record.id)
        amount = _linked_close_pnl(record, links, entries) if links else None
        if amount is None:
            amount = reported
        if amount is None and payload.get("position_effect") == "OPEN" and (record.filled_quantity or 0) > 0:
            amount = Decimal(0)
        value = float(amount) if amount is not None else None
        payload.update(pnl=value, realized_pnl=value, pnl_source="order_execution", pnl_estimated=False)
