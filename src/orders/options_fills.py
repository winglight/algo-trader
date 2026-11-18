"""Exact, revision-aware option effects in the existing order_fills authority.

Only correlated leg executions enter this repository. Runner/raw-inbox handling
must retain unmatched or parent-summary events before invoking it. There are no
broker calls and no order-submission authority here.
"""

from decimal import Decimal
from typing import Callable
from ati_shared_sdk.common.change_workers import notify_committed

from algo_trader_broker_sdk.metadata import empty_adapter_metadata
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, digest, strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.execution_identity import option_execution_key
from ati_shared_sdk.common.options.models import ExecutionTarget, FeeRevision, Fill

from .options_store import lock_account, row
from .options_ownership import project_ownership


def _json(value):
    return strict_json_loads(value) if isinstance(value, (str, bytes)) else value


def _reference(value):
    require(type(value) is str and 0 < len(value) <= 128 and value == value.strip(),
            "RAW_EVIDENCE_REQUIRED", "A bounded raw evidence reference is required.")


class OptionFillRepository:
    def __init__(self, session_factory: Callable):
        self.sessions = session_factory

    _row = staticmethod(row)
    _lock = staticmethod(lock_account)

    async def _outbox(self, session, account, kind, payload):
        sequence = account["account_sequence"] + 1
        require(sequence <= 2**53 - 1, "SEQUENCE_EXHAUSTED", "Account event sequence exhausted.")
        event_id = digest([account["account_key"], kind, payload["fill_id"], payload["revision"]])
        await session.execute("""INSERT INTO option_fill_outbox
            (event_id,account_key,account_sequence,event_kind,payload,created_at)
            VALUES (:event,:key,:sequence,:kind,:payload,UTC_TIMESTAMP(6))""",
            {"event": event_id, "key": account["account_key"], "sequence": sequence, "kind": kind,
             "payload": canonical_bytes(payload).decode()})
        await session.execute("""UPDATE option_order_account SET account_sequence=:sequence,updated_at=UTC_TIMESTAMP(6)
            WHERE account_key=:key""", {"key": account["account_key"], "sequence": sequence})

        account["account_sequence"] = sequence
        notify_committed(session, 'orders.options.facts', account['account_key'])

    async def _check_leg(self, session, target, order_id, fill):
        row = await self._row(session, "SELECT * FROM orders WHERE id=:id FOR UPDATE", {"id": order_id})
        require(row is not None and row["asset_class"] == "US_OPTION" and row["sec_type"] == "OPT",
                "FILL_UNCORRELATED", "Only an existing, correlated option leg order can own an execution.")
        require(bool(row["adapter_id"]) and row["execution_target_id"] == account_key(target) and
                row["account"] == target.account_id and row["instrument_id"] == fill.contract_id,
                "FILL_IDENTITY_CONFLICT", "Order account or economic contract differs from execution.")
        metadata = _json(row["adapter_metadata"])
        binding = metadata.get("extensions", {}).get("options_v9", {})
        require(binding.get("order_group_id") == fill.order_group_id and binding.get("leg_id") == fill.leg_id and
                binding.get("multiplier") == fill.multiplier and row["side"] == fill.side,
                "FILL_UNCORRELATED", "Execution requires exact group, leg, multiplier and side correlation.")
        return row

    async def record_fill(self, target: ExecutionTarget, *, order_id: int, fill: Fill, raw_ref: str) -> dict:
        async with self.sessions() as session:
            account = await self._lock(session, target)
            return await self.record_fill_in_transaction(session, target, account, order_id=order_id, fill=fill, raw_ref=raw_ref)

    async def record_fill_in_transaction(self, session, target: ExecutionTarget, account, *, order_id: int, fill: Fill, raw_ref: str) -> dict:
        """Caller owns the stable account lock and commits the event inbox atomically."""
        _reference(raw_ref)
        # Production financial storage must not accept fixture-domain samples.
        require(fill.source == target.broker, "FILL_SOURCE_MISMATCH", "Native execution source must match the financial account.")
        key = account_key(target)
        execution = option_execution_key(target, fill.broker_execution_id, fill.contract_id)
        if target.broker == 'IBKR':
            external = await self._row(session, """SELECT execution_key FROM option_external_close_execution
                WHERE account_key=:account AND execution_key=:execution""", {"account": key, "execution": execution})
            require(external is None, "FILL_IDENTITY_CONFLICT", "This broker execution already belongs to an external close.")
        owner = await self._row(session, "SELECT * FROM option_order_effect_owner WHERE execution_key=:key", {"key": execution})
        require(owner is None or (owner["account_key"], owner["fill_id"], owner["group_id"], owner["leg_id"]) ==
                (key, fill.fill_id, fill.order_group_id, fill.leg_id), "FEE_IDENTITY_CONFLICT", "Execution differs from its retained fee attribution.")
        payload = fill.model_dump(mode="json")
        payload_hash = digest(payload)
        order = await self._check_leg(session, target, order_id, fill)
        identity = await self._row(session, """SELECT * FROM option_execution_identity
            WHERE account_key=:key AND fill_id=:fill ORDER BY revision DESC LIMIT 1""", {"key": key, "fill": fill.fill_id})
        if identity:
            require((identity["broker_execution_id"], identity["contract_id"]) == (fill.broker_execution_id, fill.contract_id),
                    "FILL_IDENTITY_CONFLICT", "A domain fill ID cannot refer to another native execution.")
        current = await self._row(session, "SELECT * FROM order_fills WHERE adapter_id=:adapter AND adapter_execution_id=:execution FOR UPDATE",
            {"adapter": order["adapter_id"], "execution": execution})
        if current is not None:
            require(current["order_id"] == order_id, "FILL_IDENTITY_CONFLICT", "An execution cannot move to another order.")
            latest = await self._row(session, "SELECT * FROM option_execution_identity WHERE order_fill_id=:id ORDER BY revision DESC LIMIT 1",
                {"id": current["id"]})
            require(latest is not None, "FILL_AUTHORITY_CONFLICT", "Existing option fill has no exact revision provenance.")
            previous = Fill.model_validate(_json(latest["payload"]))
            require((previous.fill_id, previous.order_group_id, previous.leg_id, previous.contract_id, previous.side, previous.multiplier) ==
                    (fill.fill_id, fill.order_group_id, fill.leg_id, fill.contract_id, fill.side, fill.multiplier),
                    "FILL_IDENTITY_CONFLICT", "Execution revisions cannot change attribution or economic identity.")
        else:
            latest = None
            metadata = empty_adapter_metadata()
            metadata["extensions"]["options_v9"] = {"account_key": key, "fill_id": fill.fill_id,
                "order_group_id": fill.order_group_id, "leg_id": fill.leg_id, "contract_id": fill.contract_id,
                "raw_execution_id": fill.broker_execution_id}
            result = await session.execute("""INSERT INTO order_fills
                (order_id,adapter_id,adapter_execution_id,adapter_metadata,fill_time,currency,
                 quantity_decimal,price_decimal,price_multiplier_decimal,source_hash)
                VALUES (:order,:adapter,:execution,:metadata,:time,'USD',:quantity,:price,:multiplier,:hash)""",
                {"order": order_id, "adapter": order["adapter_id"], "execution": execution,
                 "metadata": canonical_bytes(metadata).decode(), "time": utc_datetime(fill.effective_at).replace(tzinfo=None),
                 "quantity": Decimal(0 if fill.is_bust else fill.contracts), "price": Decimal(fill.price),
                 "multiplier": Decimal(fill.multiplier), "hash": payload_hash})
            current = {"id": result.lastrowid, "order_id": order_id}
        prior = await self._row(session, "SELECT payload_hash FROM option_execution_identity WHERE order_fill_id=:id AND revision=:revision",
            {"id": current["id"], "revision": fill.revision})
        if prior:
            require(prior["payload_hash"] == payload_hash, "FILL_REVISION_CONFLICT", "A native execution revision cannot change contents.")
            return await self._view(session, key, current["id"])
        await session.execute("""INSERT INTO option_execution_identity
            (account_key,broker_execution_id,contract_id,revision,fill_id,order_fill_id,payload_hash,payload,raw_ref,observed_at)
            VALUES (:key,:native,:contract,:revision,:fill,:id,:hash,:payload,:raw,UTC_TIMESTAMP(6))""",
            {"key": key, "native": fill.broker_execution_id, "contract": fill.contract_id, "revision": fill.revision,
             "fill": fill.fill_id, "id": current["id"], "hash": payload_hash, "payload": canonical_bytes(payload).decode(), "raw": raw_ref})
        if latest is None or fill.revision > latest["revision"]:
            await session.execute("""UPDATE order_fills SET quantity_decimal=:quantity,price_decimal=:price,
                price_multiplier_decimal=:multiplier,fill_time=:time,source_hash=:hash WHERE id=:id""",
                {"id": current["id"], "quantity": Decimal(0 if fill.is_bust else fill.contracts), "price": Decimal(fill.price),
                 "multiplier": Decimal(fill.multiplier), "time": utc_datetime(fill.effective_at).replace(tzinfo=None), "hash": payload_hash})
        # Commissions may arrive before executions. They attach to this one
        # financial fill and never insert a synthetic quantity or fill.
        await session.execute("""UPDATE option_fee_revision SET order_fill_id=:id
            WHERE account_key=:key AND fill_id=:fill AND order_fill_id IS NULL""",
            {"id": current["id"], "key": key, "fill": fill.fill_id})
        await self._project_fee(session, key, fill.fill_id, current["id"])
        await self._outbox(session, account, "FILL_REVISION", payload)
        await project_ownership(session, target)
        return await self._view(session, key, current["id"])

    async def _project_fee(self, session, key, fill_id, row_id):
        latest = await self._row(session, "SELECT * FROM option_fee_revision WHERE account_key=:key AND fill_id=:fill ORDER BY revision DESC LIMIT 1",
            {"key": key, "fill": fill_id})
        if latest:
            require(latest["order_fill_id"] == row_id, "FEE_IDENTITY_CONFLICT", "Fee is already linked to another fill.")
            await session.execute("UPDATE order_fills SET commission_decimal=:fee,commission_currency='USD' WHERE id=:id",
                {"fee": latest["fee_cash"], "id": row_id})

    async def record_fee(self, target: ExecutionTarget, *, fee: FeeRevision, raw_ref: str) -> dict:
        async with self.sessions() as session:
            account = await self._lock(session, target)
            return await self.record_fee_in_transaction(session, target, account, fee=fee, raw_ref=raw_ref)

    async def record_fee_in_transaction(self, session, target: ExecutionTarget, account, *, fee: FeeRevision, raw_ref: str, fee_source="BROKER") -> dict:
        """Caller owns the stable account lock and commits the event inbox atomically."""
        _reference(raw_ref)
        require(fee_source in {"BROKER", "ACCOUNT"}, "FEE_SOURCE_INVALID", "Fee source is service-owned.")
        from .options_fee_components import project
        fee, raw_ref = await project(session, account_key(target), fee, raw_ref, fee_source)
        key, payload = account_key(target), fee.model_dump(mode="json")
        payload_hash = digest(payload)
        identity = await self._row(session, "SELECT order_fill_id FROM option_execution_identity WHERE account_key=:key AND fill_id=:fill LIMIT 1",
            {"key": key, "fill": fee.fill_id})
        row_id = identity["order_fill_id"] if identity else None
        prior = await self._row(session, "SELECT * FROM option_fee_revision WHERE account_key=:key AND fill_id=:fill AND revision=:revision",
            {"key": key, "fill": fee.fill_id, "revision": fee.revision})
        if prior:
            require(prior["payload_hash"] == payload_hash, "FEE_REVISION_CONFLICT", "A fee revision cannot change contents.")
        else:
            await session.execute("""INSERT INTO option_fee_revision
                (account_key,fill_id,revision,order_fill_id,fee_cash,currency,status,payload_hash,payload,raw_ref,observed_at)
                VALUES (:key,:fill,:revision,:id,:cash,'USD',:status,:hash,:payload,:raw,UTC_TIMESTAMP(6))""",
                {"key": key, "fill": fee.fill_id, "revision": fee.revision, "id": row_id, "cash": Decimal(fee.fee_cash),
                 "status": fee.status, "hash": payload_hash, "payload": canonical_bytes(payload).decode(), "raw": raw_ref})
            if row_id is not None:
                await self._project_fee(session, key, fee.fill_id, row_id)
            await self._outbox(session, account, "FEE_REVISION", payload)
            await project_ownership(session, target)
        result = {"fill_id": fee.fill_id, "revision": fee.revision, "linked": row_id is not None, "order_fill_id": row_id}
        if fee_source == "ACCOUNT":
            result.update(projected_fee=fee.model_dump(mode="json"), projection_raw_ref=raw_ref)
        return result

    async def _view(self, session, key, row_id):
        row = await self._row(session, "SELECT * FROM order_fills WHERE id=:id", {"id": row_id})
        latest = await self._row(session, """SELECT * FROM option_execution_identity
            WHERE account_key=:key AND order_fill_id=:id ORDER BY revision DESC LIMIT 1""", {"key": key, "id": row_id})
        require(row is not None and latest is not None, "FILL_NOT_FOUND", "Exact option fill was not found.")
        fee = await self._row(session, "SELECT payload FROM option_fee_revision WHERE order_fill_id=:id ORDER BY revision DESC LIMIT 1", {"id": row_id})
        current_fill = Fill.model_validate(_json(latest["payload"]))
        current_fee = FeeRevision.model_validate(_json(fee["payload"])) if fee else None
        require(row["quantity_decimal"] == Decimal(0 if current_fill.is_bust else current_fill.contracts) and
                row["price_decimal"] == Decimal(current_fill.price) and row["price_multiplier_decimal"] == Decimal(current_fill.multiplier) and
                row["commission_decimal"] == (Decimal(current_fee.fee_cash) if current_fee else None),
                "FILL_AUTHORITY_CONFLICT", "Current exact fill differs from its immutable revision history.")
        return {"order_fill_id": row_id, "adapter_execution_id": row["adapter_execution_id"],
            "fill": _json(latest["payload"]), "fee": _json(fee["payload"]) if fee else None,
            "quantity_decimal": decimal_string(row["quantity_decimal"]), "price_decimal": decimal_string(row["price_decimal"]),
            "price_multiplier_decimal": decimal_string(row["price_multiplier_decimal"]),
            "commission_decimal": decimal_string(row["commission_decimal"]) if row["commission_decimal"] is not None else None}

    async def get_fill(self, target: ExecutionTarget, fill_id: str) -> dict | None:
        async with self.sessions() as session:
            # Keep the fill/fee/history read coherent even if the deployment
            # changes the database's default transaction isolation level.
            account = await self._row(session, "SELECT account_key FROM option_order_account WHERE account_key=:key FOR UPDATE",
                {"key": account_key(target)})
            if account is None:
                return None
            row = await self._row(session, "SELECT order_fill_id FROM option_execution_identity WHERE account_key=:key AND fill_id=:fill LIMIT 1",
                {"key": account_key(target), "fill": fill_id})
            return None if row is None else await self._view(session, account_key(target), row["order_fill_id"])
