"""Prove an original cash position closed and retain its Risk release receipt."""

from datetime import datetime, timezone
from decimal import Decimal

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.cash_reduction import CashFlatEvidence, CashCloseSettlement
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import Reservation

from .cash_reduction import CashReductionRepository
from .options_store import lock_account, row


class CashFlatRepository(CashReductionRepository):
    async def candidates(self, target, after_id=0, *, through_order_id=None):
        async with self.sessions() as session:
            result = await session.execute("""SELECT DISTINCT l.entry_order_id FROM order_cash_close_lot l
                JOIN order_cash_reduction r ON r.account_key=l.account_key AND r.order_id=l.order_id
                WHERE l.account_key=:key AND l.entry_order_id>:after AND l.consumed_quantity>0 AND r.phase='SETTLED'
                  AND (:through_id IS NULL OR l.entry_order_id<=:through_id)
                  AND NOT EXISTS (SELECT 1 FROM order_cash_risk_release x WHERE x.account_key=l.account_key AND x.order_id=l.entry_order_id)
                ORDER BY l.entry_order_id LIMIT 100""", {"key": account_key(target), "after": after_id, "through_id": through_order_id})
            return [item["entry_order_id"] for item in result.mappings().all()]

    async def _flat(self, session, query):
        entry, _ = await self._entry(session, query.context, query.entry_order_id)
        result = await session.execute("""SELECT DISTINCT r.* FROM order_cash_reduction r
            JOIN order_cash_close_lot l ON r.account_key=l.account_key AND r.order_id=l.order_id
            WHERE r.account_key=:key AND l.entry_order_id=:entry AND l.consumed_quantity>0
            ORDER BY r.order_id LIMIT 10001""", {"key": account_key(query.context), "entry": query.entry_order_id})
        rows = list(result.mappings().all())
        require(0 < len(rows) <= 10000, "CASH_POSITION_NOT_FLAT", "Position has no complete terminal closing coverage.")
        settlements = []
        for stored in rows:
            allocation = self._read(stored)
            closing, claim = await self._entry(session, query.context, allocation.order_id, side="SELL")
            require(stored["phase"] == "SETTLED" and stored["terminal_ref"] == closing.query.evidence_ref
                    and claim.opening_or_reducing == "REDUCING" and claim.reduction_ref == allocation.reduction_ref,
                    "CASH_OWNERSHIP_INVALID", "Close must retain its admitted allocation and terminal settlement.")
            settlement = CashCloseSettlement(allocation=allocation, closing=closing)
            for lot, quantity in settlement.consumed():
                retained = await row(session, "SELECT * FROM order_cash_close_lot WHERE account_key=:key AND order_id=:order AND fill_id=:fill",
                    {"key": account_key(query.context), "order": allocation.order_id, "fill": lot.fill_id})
                require(retained is not None and retained["entry_order_id"] == lot.entry_order_id
                        and Decimal(retained["quantity"]) == Decimal(lot.quantity)
                        and Decimal(retained["active_quantity"]) == Decimal(retained["consumed_quantity"]) == quantity,
                        "CASH_OWNERSHIP_INVALID", "Consumed closing quantities differ from original native fills.")
            settlements.append(settlement)
        return CashFlatEvidence(query=query, entry=entry, settlements=settlements, checked_at=utc_string(datetime.now(timezone.utc)))

    async def flat(self, query):
        async with self.sessions() as session:
            await lock_account(session, query.context)
            return await self._flat(session, query)

    async def record_release(self, proof, receipt):
        receipt = Reservation.model_validate(receipt.model_dump(mode="json"))
        async with self.sessions() as session:
            await lock_account(session, proof.query.context)
            current = await self._flat(session, proof.query)
            require(current.evidence_ref == proof.evidence_ref and receipt.status == "RELEASED"
                    and receipt.execution_target == proof.entry.native_evidence.command.original.context
                    and receipt.reservation_id == proof.entry.query.reservation_id
                    and receipt.claim_hash == proof.entry.native_evidence.command.original.intent.claim_hash
                    and receipt.bound_legacy_order_id == str(proof.query.entry_order_id)
                    and receipt.bound_order_group_id is None and receipt.remaining_bp_cash == "0",
                    "CASH_OWNERSHIP_INVALID", "Risk must release the exact fully closed original entry.")
            args = dict(key=account_key(proof.query.context), order=proof.query.entry_order_id)
            old = await row(session, "SELECT * FROM order_cash_risk_release WHERE account_key=:key AND order_id=:order", args)
            wire = receipt.model_dump(mode="json")
            if old:
                require(old["evidence_ref"] == proof.evidence_ref and old["receipt_hash"] == digest(wire)
                        and strict_json_loads(old["receipt"]) == wire,
                        "CASH_OWNERSHIP_INVALID", "Closed-position receipt cannot change.")
                return
            await session.execute("""INSERT INTO order_cash_risk_release
                (account_key,order_id,evidence_ref,evidence_payload,receipt,receipt_hash)
                VALUES (:key,:order,:ref,:proof,:receipt,:hash)""", {**args, "ref": proof.evidence_ref,
                "proof": canonical_bytes(proof.model_dump(mode="json")).decode(), "receipt": canonical_bytes(wire).decode(), "hash": digest(wire)})
