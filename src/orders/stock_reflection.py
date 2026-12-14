"""Account-reflected cash orders keep their position risk until a proven exit."""

from datetime import datetime, timezone
from decimal import Decimal

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import Reservation
from ati_shared_sdk.common.options.stock_control import StockExecutionEvidence, StockReflectionEvidence, StockTerminalQuery

from .options_store import lock_account, row
from .stock_control import CashControlRepository


class CashReflectionRepository(CashControlRepository):
    async def _fills(self, session, command):
        result = await session.execute("""
            SELECT *, JSON_VALUE(adapter_metadata, '$.extensions.accounting.executionEvidence.currency') AS execution_currency
            FROM order_fills WHERE order_id=:order ORDER BY id LIMIT 10001""",
            {"order": command.original.intent.order_id})
        rows = list(result.mappings().all())
        require(0 < len(rows) <= 10000, "EXPOSURE_FILLS_INCOMPLETE", "Reflection requires all retained executions.")
        # The original order and its authorized command retain execution identity.
        original_order = await row(session, "SELECT adapter_id FROM orders WHERE id=:order",
            {"order": command.original.intent.order_id})
        require(original_order is not None and original_order["adapter_id"] and
                command.original.expected_adapter_id in {None, original_order["adapter_id"]},
                "EXPOSURE_FILLS_INVALID", "Original order adapter identity is required.")
        adapter = original_order["adapter_id"]
        fills = []
        for item in rows:
            require(item["adapter_id"] == adapter and item["adapter_execution_id"] and
                    item["quantity"] is not None and item["price"] is not None,
                    "EXPOSURE_FILLS_INVALID", "Cash executions require retained native identities and quantities.")
            # The execution's contract carries the trade currency before a
            # separate commission arrives, and the two currencies can differ.
            currency = item["execution_currency"] or item["currency"]
            require(currency == "USD", "EXPOSURE_FILLS_INVALID", "Cash executions require verified USD currency.")
            fills.append(StockExecutionEvidence(fill_id=item["id"], broker_execution_id=item["adapter_execution_id"],
                quantity=decimal_string(Decimal(str(item["quantity"]))), price=decimal_string(Decimal(str(item["price"]))),
                currency=currency))
        return fills

    async def _proof(self, session, stored):
        require(stored is not None, "EXPOSURE_TERMINAL_INVALID", "Orders has no retained reflection proof.")
        wire = strict_json_loads(stored["evidence_payload"])
        require(digest(wire) == stored["payload_hash"], "CONTENT_HASH_CONFLICT", "Retained reflection proof changed.")
        evidence = StockReflectionEvidence.model_validate(wire)
        require((stored["account_key"], stored["order_id"], stored["evidence_hash"]) ==
                (account_key(evidence.query.context), evidence.query.order_id, evidence.query.evidence_ref),
                "EXPOSURE_TERMINAL_INVALID", "Reflection proof changed its original scope.")
        await self._original(session, evidence.native_evidence.command)
        require(await self._fills(session, evidence.native_evidence.command) == evidence.fills,
                "EXPOSURE_FILLS_INVALID", "Retained executions changed after reflection preparation.")
        return evidence

    async def prepare_reflection(self, native):
        command, target = native.command, native.command.context
        key, order_id = account_key(target), command.original.intent.order_id
        async with self.sessions() as session:
            await lock_account(session, target)
            await self._original(session, command)
            stored = await row(session, "SELECT * FROM order_cash_reflection WHERE account_key=:key AND order_id=:order",
                {"key": key, "order": order_id})
            if stored:
                previous = await self._proof(session, stored)
                prior_state, state = previous.native_evidence.state, native.state
                require(previous.native_evidence.command.original == command.original and
                        (prior_state.broker_order_id, prior_state.status, prior_state.filled_quantity) ==
                        (state.broker_order_id, state.status, state.filled_quantity),
                        "EXPOSURE_TERMINAL_INVALID", "Native callback contradicts the retained reflection.")
                return previous.query
            fills = await self._fills(session, command)
            identity = digest(dict(native=native.model_dump(mode="json"), fills=[item.model_dump(mode="json") for item in fills]))
            query = StockTerminalQuery(context=target, order_id=order_id,
                reservation_id=command.original.intent.reservation_id, evidence_ref=identity)
            evidence = StockReflectionEvidence(query=query, native_evidence=native, fills=fills,
                order_payload_hash=command.original.intent.order_payload_hash, checked_at=utc_string(datetime.now(timezone.utc)))
            wire = evidence.model_dump(mode="json")
            await session.execute("""INSERT INTO order_cash_reflection
                (account_key,order_id,evidence_hash,evidence_payload,payload_hash)
                VALUES (:key,:order,:evidence,:payload,:hash)""", {"key": key, "order": order_id,
                "evidence": identity, "payload": canonical_bytes(wire).decode(), "hash": digest(wire)})
            return query

    async def reflection(self, query):
        async with self.sessions() as session:
            await lock_account(session, query.context)
            stored = await row(session, "SELECT * FROM order_cash_reflection WHERE account_key=:key AND order_id=:order",
                {"key": account_key(query.context), "order": query.order_id})
            evidence = await self._proof(session, stored)
            require(evidence.query == query, "EXPOSURE_TERMINAL_INVALID", "Reflection query differs from retained proof.")
            return StockReflectionEvidence.model_validate({**evidence.model_dump(mode="json"),
                "checked_at": utc_string(datetime.now(timezone.utc))})

    async def reflected(self, target, order_id):
        async with self.sessions() as session:
            await lock_account(session, target)
            stored = await row(session, "SELECT * FROM order_cash_reflection WHERE account_key=:key AND order_id=:order",
                {"key": account_key(target), "order": order_id})
            if stored is None or stored["receipt"] is None:
                return None
            evidence = await self._proof(session, stored)
            receipt = Reservation.model_validate(strict_json_loads(stored["receipt"]))
            original = await self._original(session, evidence.native_evidence.command)
            require(digest(receipt.model_dump(mode="json")) == stored["receipt_hash"] and receipt.status == "REFLECTED"
                    and receipt.execution_target == evidence.native_evidence.command.original.context
                    and receipt.reservation_id == evidence.query.reservation_id
                    and receipt.bound_legacy_order_id == str(order_id) and receipt.bound_order_group_id is None
                    and receipt.remaining_bp_cash in {"0", receipt.held_bp_cash} and receipt.claim_hash == original["receipt"].claim_hash
                    and receipt.held_risk_cash == original["receipt"].held_risk_cash,
                    "EXPOSURE_TERMINAL_INVALID", "Stored reflection receipt changed.")
            return receipt

    async def complete_reflection(self, query, receipt):
        receipt = Reservation.model_validate(receipt.model_dump(mode="json"))
        async with self.sessions() as session:
            await lock_account(session, query.context)
            stored = await row(session, "SELECT * FROM order_cash_reflection WHERE account_key=:key AND order_id=:order",
                {"key": account_key(query.context), "order": query.order_id})
            evidence = await self._proof(session, stored)
            original = await self._original(session, evidence.native_evidence.command)
            require(evidence.query == query and receipt.execution_target == evidence.native_evidence.command.original.context and
                    receipt.reservation_id == query.reservation_id and receipt.status == "REFLECTED" and
                    receipt.bound_legacy_order_id == str(query.order_id) and receipt.bound_order_group_id is None and
                    receipt.claim_hash == original["receipt"].claim_hash and receipt.remaining_bp_cash in {"0", receipt.held_bp_cash} and
                    receipt.held_risk_cash == original["receipt"].held_risk_cash,
                    "EXPOSURE_TERMINAL_INVALID", "Risk must retain this position's original risk after cash reflection.")
            wire = receipt.model_dump(mode="json")
            if stored["receipt"] is not None:
                require(digest(wire) == stored["receipt_hash"], "EXPOSURE_TERMINAL_INVALID", "Reflection receipt cannot change.")
                return
            await session.execute("""UPDATE order_cash_reflection SET receipt=:receipt,receipt_hash=:hash,completed_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND order_id=:order""", {"key": account_key(query.context), "order": query.order_id,
                "receipt": canonical_bytes(wire).decode(), "hash": digest(wire)})
            state = evidence.native_evidence.state
            from .cash_reduction import CashReductionRepository
            await CashReductionRepository(self.dispatch).settle(session, query.context, query.order_id,
                Decimal(state.filled_quantity), query.evidence_ref)
            from .delivery_close import DeliveryCloseRepository
            await DeliveryCloseRepository(self.dispatch).settle(session, query.context, query.order_id,
                Decimal(state.filled_quantity), query.evidence_ref)
            await session.execute("UPDATE orders SET status=:status,filled_quantity=:filled,remaining_quantity=0 WHERE id=:order",
                {"order": query.order_id, "filled": Decimal(state.filled_quantity),
                 "status": "Filled" if state.status == "FILLED" else "Rejected" if state.status == "REJECTED" else "Cancelled"})
