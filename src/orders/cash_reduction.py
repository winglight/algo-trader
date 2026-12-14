"""Reserve exact admitted cash-entry executions before a closing order sends."""

from datetime import datetime, timezone
from decimal import Decimal, localcontext

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.cash_reduction import CashCloseLot, CashReductionAllocation, CashReductionEvidence, CashReductionQuery
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import Reservation

from .options_store import lock_account, row
from .stock_reflection import CashReflectionRepository


class CashReductionRepository:
    def __init__(self, dispatch):
        self.dispatch, self.sessions = dispatch, dispatch.sessions
        self.reflections = CashReflectionRepository(dispatch)

    async def _entry(self, session, target, order_id, *, side="BUY"):
        stored = await row(session, "SELECT * FROM order_cash_reflection WHERE account_key=:key AND order_id=:order",
            {"key": account_key(target), "order": order_id})
        entry = await self.reflections._proof(session, stored)
        require(stored["receipt"] is not None, "CASH_OWNERSHIP_UNREFLECTED", "Opening executions must be independently reflected by Account.")
        receipt = Reservation.model_validate(strict_json_loads(stored["receipt"]))
        original = await self.reflections._original(session, entry.native_evidence.command)
        require(digest(receipt.model_dump(mode="json")) == stored["receipt_hash"]
                and receipt.status == "REFLECTED" and receipt.reservation_id == entry.query.reservation_id
                and receipt.bound_legacy_order_id == str(order_id) and receipt.claim_hash == original["receipt"].claim_hash
                and account_key(receipt.execution_target) == account_key(target)
                and entry.native_evidence.state.query.side == side,
                "CASH_OWNERSHIP_INVALID", "Execution must retain its original reflected order and Risk receipt.")
        return entry, original["request"].claim

    @staticmethod
    def _read(stored):
        require(stored is not None, "CASH_OWNERSHIP_MISSING", "Closing allocation is missing.")
        allocation = CashReductionAllocation.model_validate(strict_json_loads(stored["payload"]))
        require(allocation.reduction_ref == stored["reduction_ref"] and account_key(allocation.context) == stored["account_key"]
                and allocation.order_id == stored["order_id"], "CASH_OWNERSHIP_INVALID", "Closing allocation changed.")
        return allocation

    async def prepare(self, target, order, submission, instrument, owner_domain, owner_id, payload_hash):
        links = list(order.entry_order_links or [])
        if not links and submission.parent_order_id:
            links = [{"order_id": submission.parent_order_id, "quantity": submission.quantity}]
        require(0 < len(links) <= 1000, "CASH_OWNERSHIP_MISSING", "A cash close needs explicit original entry orders.")
        requested = {}
        for link in links:
            entry_id, quantity = int(link["order_id"]), decimal_value(str(link["quantity"]))
            require(entry_id > 0 and entry_id not in requested and quantity > 0 and quantity == quantity.to_integral_value(),
                    "CASH_OWNERSHIP_INVALID", "Entry links require unique orders and whole-share quantities.")
            requested[entry_id] = quantity
        with localcontext() as context:
            context.prec = 160
            require(sum(requested.values(), Decimal(0)) == decimal_value(str(submission.quantity)),
                    "CASH_OWNERSHIP_INVALID", "Entry allocations must equal the entire closing order.")
        key = account_key(target)
        async with self.sessions() as session:
            await lock_account(session, target)
            prior = await row(session, "SELECT * FROM order_cash_reduction WHERE account_key=:key AND order_id=:order",
                {"key": key, "order": order.id})
            if prior:
                allocation = self._read(prior)
                require(allocation.order_payload_hash == payload_hash and allocation.context == target,
                        "IDEMPOTENCY_CONFLICT", "Closing order already has an immutable allocation.")
                return allocation
            lots = []
            for entry_id, wanted in sorted(requested.items()):
                entry, claim = await self._entry(session, target, entry_id)
                native = entry.native_evidence.state.query
                require(native.instrument_id == instrument.instrument_id and native.symbol == instrument.symbol
                        and claim.owner_domain == owner_domain and (owner_domain == "MANUAL" or claim.owner_id == owner_id),
                        "CASH_OWNERSHIP_INVALID", "Entry belongs to another instrument or strategy owner.")
                for fill in entry.fills:
                    used = await row(session, "SELECT COALESCE(SUM(active_quantity),0) AS qty FROM order_cash_close_lot WHERE account_key=:key AND fill_id=:fill",
                        {"key": key, "fill": fill.fill_id})
                    available = decimal_value(fill.quantity) - Decimal(used["qty"])
                    require(available >= 0, "CASH_OWNERSHIP_INVALID", "Existing closes exceed their original execution.")
                    take = min(wanted, available)
                    if take:
                        lots.append(CashCloseLot(entry_order_id=entry_id, fill_id=fill.fill_id,
                            quantity=decimal_string(take), entry_reflection_ref=entry.query.evidence_ref))
                        wanted -= take
                    if wanted == 0:
                        break
                require(wanted == 0, "CASH_OWNERSHIP_EXCEEDED", "Owned executions are already closed or reserved by another order.")
            allocation = CashReductionAllocation(context=target, order_id=order.id, order_payload_hash=payload_hash,
                instrument_id=instrument.instrument_id, symbol=instrument.symbol, owner_domain=owner_domain, owner_id=owner_id, lots=lots)
            await session.execute("""INSERT INTO order_cash_reduction (account_key,order_id,reduction_ref,payload,phase)
                VALUES (:key,:order,:ref,:payload,'RESERVED')""", {"key": key, "order": order.id,
                "ref": allocation.reduction_ref, "payload": canonical_bytes(allocation.model_dump(mode="json")).decode()})
            for lot in lots:
                await session.execute("""INSERT INTO order_cash_close_lot
                    (account_key,order_id,entry_order_id,fill_id,quantity,active_quantity,consumed_quantity)
                    VALUES (:key,:order,:entry,:fill,:qty,:qty,0)""", {"key": key, "order": order.id,
                    "entry": lot.entry_order_id, "fill": lot.fill_id, "qty": Decimal(lot.quantity)})
            return allocation

    async def _proof(self, session, query):
        stored = await row(session, "SELECT * FROM order_cash_reduction WHERE account_key=:key AND reduction_ref=:ref",
            {"key": account_key(query.context), "ref": query.reduction_ref})
        allocation = self._read(stored)
        require(stored["phase"] == "RESERVED" and allocation.context == query.context,
                "CASH_OWNERSHIP_INVALID", "Only an active allocation in the current context can authorize a close.")
        entries = {}
        for lot in allocation.lots:
            if lot.entry_order_id not in entries:
                entry, claim = await self._entry(session, query.context, lot.entry_order_id)
                require(claim.owner_domain == allocation.owner_domain and
                        (claim.owner_domain == "MANUAL" or claim.owner_id == allocation.owner_id),
                        "CASH_OWNERSHIP_INVALID", "Closing allocation changed strategy ownership.")
                entries[lot.entry_order_id] = entry
            retained = await row(session, "SELECT * FROM order_cash_close_lot WHERE account_key=:key AND order_id=:order AND fill_id=:fill",
                {"key": account_key(query.context), "order": allocation.order_id, "fill": lot.fill_id})
            total = await row(session, "SELECT COALESCE(SUM(active_quantity),0) AS qty FROM order_cash_close_lot WHERE account_key=:key AND fill_id=:fill",
                {"key": account_key(query.context), "fill": lot.fill_id})
            fill = next((item for item in entries[lot.entry_order_id].fills if item.fill_id == lot.fill_id), None)
            require(retained is not None and retained["entry_order_id"] == lot.entry_order_id
                    and Decimal(retained["quantity"]) == Decimal(retained["active_quantity"]) == decimal_value(lot.quantity)
                    and fill is not None and Decimal(total["qty"]) <= decimal_value(fill.quantity),
                    "CASH_OWNERSHIP_INVALID", "Closing allocations no longer match their owned executions.")
        return CashReductionEvidence(query=query, allocation=allocation, entries=list(entries.values()),
            checked_at=utc_string(datetime.now(timezone.utc)))

    async def proof(self, query):
        async with self.sessions() as session:
            await lock_account(session, query.context)
            return await self._proof(session, query)

    async def settle(self, session, target, order_id, filled, evidence_ref):
        stored = await row(session, "SELECT * FROM order_cash_reduction WHERE account_key=:key AND order_id=:order",
            {"key": account_key(target), "order": order_id})
        if stored is None:
            return
        allocation = self._read(stored)
        require(0 <= filled <= allocation.quantity, "CASH_OWNERSHIP_INVALID", "Terminal close exceeds reserved ownership.")
        if stored["phase"] == "SETTLED":
            require(stored["terminal_ref"] == evidence_ref, "CASH_OWNERSHIP_INVALID", "Closing settlement cannot change.")
            return
        # Validate the retained allocation in its original execution context.
        # The terminal callback may have arrived on a later connection.
        require(account_key(allocation.context) == account_key(target),
                "CASH_OWNERSHIP_INVALID", "Terminal close belongs to another financial account.")
        await self._proof(session, CashReductionQuery(context=allocation.context, reduction_ref=allocation.reduction_ref))
        remaining = filled
        for lot in allocation.lots:
            take = min(remaining, decimal_value(lot.quantity))
            remaining -= take
            await session.execute("UPDATE order_cash_close_lot SET active_quantity=:qty,consumed_quantity=:qty WHERE account_key=:key AND order_id=:order AND fill_id=:fill",
                {"key": account_key(target), "order": order_id, "fill": lot.fill_id, "qty": take})
        await session.execute("UPDATE order_cash_reduction SET phase='SETTLED',terminal_ref=:ref WHERE account_key=:key AND order_id=:order",
            {"key": account_key(target), "order": order_id, "ref": evidence_ref})
