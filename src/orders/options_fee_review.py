"""Explicit user attribution of retained, unreferenced Account fees."""

import asyncio
from datetime import timezone

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.fee_allocation import FeeAllocationRequest, LegacyFeeAllocationRequest, FeeAllocationReceipt, PendingFeeQuery, PendingFeePage
from ati_shared_sdk.common.options.models import Fill

from .options_account_fees import checked_receipt
from .options_ownership import payload, rows
from .options_store import lock_account, row
from .options_retained_authority import retained_command


async def checked_review(session, item, fee, allocation):
    wire = allocation["review_request"]
    request = (LegacyFeeAllocationRequest if "context" in wire else FeeAllocationRequest).model_validate(wire)
    saved = await row(session, "SELECT * FROM option_account_fee_review WHERE account_key=:key AND command_id=:id",
        {"key": item["account_key"], "id": request.command_id})
    require(saved is not None, "ACCOUNT_FEE_CONFLICT", "Reviewed attribution lost its command receipt.")
    receipt = retained(saved)
    require(receipt.request == request and receipt.fee == fee and receipt.allocation_hash == item["allocation_hash"]
        and receipt.revision.model_dump(mode="json") == allocation["revision"],
        "ACCOUNT_FEE_CONFLICT", "Reviewed attribution differs from its financial revision.")


def retained(saved):
    wire = payload(saved["receipt"])
    require(digest(wire) == saved["receipt_hash"], "ACCOUNT_FEE_CONFLICT", "Fee review receipt changed.")
    receipt = FeeAllocationReceipt.model_validate(wire)
    require(digest(receipt.request.model_dump(mode="json")) == saved["request_hash"]
        and receipt.request.command_id == saved["command_id"]
        and (not hasattr(receipt.request, "context") or account_key(receipt.request.context) == saved["account_key"]),
        "ACCOUNT_FEE_CONFLICT", "Fee review request changed account or content.")
    return receipt


class OptionFeeReviewService:
    def __init__(self, collector):
        self.collector = collector
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()

    async def _schema_state(self):
        async with self.collector.sessions() as session:
            return await row(session, """SELECT
                EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE()
                    AND table_name='option_account_fee_review') AS base_present,
                EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE()
                    AND table_name='option_fee_review_command') AS command_present,
                EXISTS(SELECT 1 FROM information_schema.statistics WHERE table_schema=DATABASE()
                    AND table_name='option_account_fee_review'
                    AND index_name='idx_option_fee_review_command') AS index_present""", {})

    async def ensure_schema(self):
        """Singleflight, additive initialization of the authorized fee capability.

        Never bootstrap all Options tables or block base Orders startup. Every
        retry first reads actual schema, including after an unknown DDL outcome.
        """
        if self._schema_ready:
            return
        async with self._schema_lock:
            if self._schema_ready:
                return
            try:
                state = await self._schema_state()
                if not state or not state["base_present"]:
                    raise OptionDomainError("ACCOUNT_FEE_SCHEMA_UNAVAILABLE",
                        "Install the canonical Options fee schema before reviewing fees.", status=503)
                async with self.collector.sessions() as session:
                    if not state["command_present"]:
                        await session.execute("""CREATE TABLE IF NOT EXISTS option_fee_review_command (
                            command_id VARCHAR(128) COLLATE utf8mb4_bin PRIMARY KEY,
                            request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL
                        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
                    if not state["index_present"]:
                        await session.execute("""ALTER TABLE option_account_fee_review
                            ADD INDEX IF NOT EXISTS idx_option_fee_review_command (command_id)""")
                self._schema_ready = True
            except OptionDomainError:
                raise
            except Exception as exc:
                # DDL may have committed before a connection/response failure.
                # Read back; never blindly repeat it or mistake failure for no fees.
                try:
                    state = await self._schema_state()
                    self._schema_ready = bool(state and all(state.get(name) for name in
                        ("base_present", "command_present", "index_present")))
                except Exception:
                    self._schema_ready = False
                if not self._schema_ready:
                    raise OptionDomainError("ACCOUNT_FEE_SCHEMA_UNAVAILABLE",
                        "Fee review storage upgrade is unavailable; retry after the schema upgrade.", status=503) from exc

    async def scope(self, session, basket_id, fill_id=None):
        """Resolve an original financial ledger, never a live execution connection.

        Options has authenticated the local operator and checked basket ownership.
        A selected fill is economic attribution context, not an account selector.
        The old no-fill API remains usable only for an unambiguous retained ledger.
        """
        records = await rows(session, """SELECT g.*, e.payload AS execution_payload, e.payload_hash AS execution_hash,
                e.fill_id AS execution_fill_id, e.broker_execution_id AS execution_native_id,
                e.contract_id AS execution_contract_id, e.order_fill_id AS execution_row_id
            FROM option_order_group g
            JOIN option_execution_identity e ON e.account_key=g.account_key
                AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.order_group_id'))=g.group_id
            WHERE g.basket_id=:basket AND (:fill IS NULL OR e.fill_id=:fill)
                AND NOT EXISTS (SELECT 1 FROM option_execution_identity newer
                    WHERE newer.account_key=e.account_key AND newer.fill_id=e.fill_id AND newer.revision>e.revision)
            ORDER BY g.group_id LIMIT 1001""", {"basket": basket_id, "fill": fill_id})
        require(len(records) <= 1000, "ACCOUNT_FEE_EVIDENCE_LIMIT", "Select a fill to bound retained fee evidence.")
        if not records:
            require(fill_id is None, "ACCOUNT_FEE_EXECUTION_PENDING", "Select an actual retained execution in this basket.")
            return None
        targets = {}
        for record in records:
            command = retained_command(payload(record["request"]))
            group = command.order_group
            target = group.execution_target
            require(command.payload_hash == record["payload_hash"] and group.basket_id == basket_id
                and group.order_group_id == record["group_id"] and account_key(target) == record["account_key"],
                "ACCOUNT_FEE_CONFLICT", "Retained execution attribution changed.")
            wire = payload(record["execution_payload"])
            fill = Fill.model_validate(wire)
            require(digest(wire) == record["execution_hash"] and fill.order_group_id == record["group_id"]
                and (fill.fill_id, fill.broker_execution_id, fill.contract_id) ==
                (record["execution_fill_id"], record["execution_native_id"], record["execution_contract_id"]),
                "ACCOUNT_FEE_CONFLICT", "Retained financial execution changed.")
            await self.collector.fills._view(session, record["account_key"], record["execution_row_id"])
            targets[record["account_key"]] = target
        require(len(targets) == 1, "ACCOUNT_FEE_FILL_REQUIRED",
                "This basket has executions in more than one historical ledger. Select a fill to review its fees.")
        return next(iter(targets.values()))

    async def query(self, query):
        query = PendingFeeQuery.model_validate(query.model_dump(mode="json"))
        await self.ensure_schema()
        async with self.collector.sessions() as session:
            target = await self.scope(session, query.basket_id, query.fill_id)
            if target is None:
                return PendingFeePage(query=query, fees=[], has_more=False, next_cursor=query.after_cursor)
            await lock_account(session, target)
            records = await rows(session, """SELECT * FROM option_account_fee_receipt
                WHERE account_key=:key AND state='PENDING' AND source_cursor>:after
                ORDER BY source_cursor LIMIT :limit""",
                {"key": account_key(target), "after": query.after_cursor, "limit": query.limit + 1})
            fees = [dict(cursor=item["source_cursor"], fee_key=item["fee_key"], fee_hash=item["fee_hash"],
                fee=checked_receipt(item).model_dump(mode="json"), reason=item["reason"]) for item in records[:query.limit]]
        return PendingFeePage(query=query, fees=fees, has_more=len(records) > query.limit,
            next_cursor=fees[-1]["cursor"] if fees else query.after_cursor)

    async def command(self, session, request, key):
        # Serialize the economic command across historical ledgers. Account locks
        # still come first; this guard is metadata, not an execution-account gate.
        request_hash = digest(request.model_dump(mode="json"))
        await session.execute("""INSERT INTO option_fee_review_command (command_id,request_hash)
            VALUES (:id,:hash) ON DUPLICATE KEY UPDATE command_id=command_id""",
            {"id": request.command_id, "hash": request_hash})
        command = await row(session, "SELECT * FROM option_fee_review_command WHERE command_id=:id FOR UPDATE",
            {"id": request.command_id})
        require(command["request_hash"] == request_hash, "IDEMPOTENCY_CONFLICT", "Fee review command already has another request.")
        saved = await rows(session, "SELECT * FROM option_account_fee_review WHERE command_id=:id FOR UPDATE",
            {"id": request.command_id})
        require(len(saved) <= 1, "IDEMPOTENCY_CONFLICT", "Fee review command has conflicting retained receipts.")
        if not saved:
            return None
        receipt = retained(saved[0])
        require(saved[0]["account_key"] == key
            and FeeAllocationRequest.model_validate(receipt.request.model_dump(mode="json")) == request,
            "IDEMPOTENCY_CONFLICT", "Fee review command already has another request.")
        return receipt

    async def allocate(self, request):
        request = FeeAllocationRequest.model_validate(request.model_dump(mode="json"))
        await self.ensure_schema()
        async with self.collector.sessions() as session:
            target = await self.scope(session, request.basket_id, request.fill_id)
            key = account_key(target)
            account = await lock_account(session, target)
            previous = await self.command(session, request, key)
            if previous is not None:
                return previous
            item = await row(session, "SELECT * FROM option_account_fee_receipt WHERE account_key=:key AND fee_key=:fee",
                {"key": key, "fee": request.fee_key})
            require(item is not None, "ACCOUNT_FEE_NOT_FOUND", "Collect the selected Account fee before reviewing it.")
            fee = checked_receipt(item)
            require(item["fee_hash"] == request.fee_hash, "ACCOUNT_FEE_CONFLICT", "The reviewed fee differs from its original source.")
            if item["state"] != "PENDING":
                raise OptionDomainError("ACCOUNT_FEE_ALREADY_ALLOCATED", "The fee has already been attributed.", status=409)
            require(fee.broker_execution_id is None, "ACCOUNT_FEE_REFERENCE_CONFLICT", "Native execution references must use their own attribution.")
            identity = await row(session, """SELECT * FROM option_execution_identity
                WHERE account_key=:key AND fill_id=:fill ORDER BY revision DESC LIMIT 1""", {"key": key, "fill": request.fill_id})
            require(identity is not None, "ACCOUNT_FEE_EXECUTION_PENDING", "Select an actual retained option execution.")
            wire = payload(identity["payload"])
            fill = Fill.model_validate(wire)
            require(digest(wire) == identity["payload_hash"] and fill.fill_id == request.fill_id
                and (fill.broker_execution_id, fill.contract_id) == (identity["broker_execution_id"], identity["contract_id"]),
                "ACCOUNT_FEE_CONFLICT", "Selected financial execution changed.")
            await self.collector.fills._view(session, key, identity["order_fill_id"])
            group = await row(session, "SELECT basket_id FROM option_order_group WHERE account_key=:key AND group_id=:id",
                {"key": key, "id": fill.order_group_id})
            require(group is not None and group["basket_id"] == request.basket_id,
                    "ACCOUNT_FEE_BASKET_CONFLICT", "Selected execution belongs to another basket.")
            latest = await row(session, "SELECT revision FROM option_fee_revision WHERE account_key=:key AND fill_id=:fill ORDER BY revision DESC LIMIT 1",
                {"key": key, "fill": fill.fill_id})
            if (latest["revision"] if latest else 0) != request.expected_fee_revision:
                raise OptionDomainError("ACCOUNT_FEE_REVISION_CONFLICT", "Execution fees changed; review the current revision.", status=409)
            revision, allocation_hash = await self.collector.post(session, target, account, item, fee, fill, review=request)
            now = (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"].replace(tzinfo=timezone.utc)
            receipt = FeeAllocationReceipt(request=request, fee=fee, revision=revision,
                allocation_hash=allocation_hash, allocated_at=utc_string(now))
            wire = receipt.model_dump(mode="json")
            await session.execute("""INSERT INTO option_account_fee_review
                (account_key,command_id,request_hash,receipt,receipt_hash) VALUES (:key,:id,:request,:receipt,:hash)""",
                {"key": key, "id": request.command_id, "request": digest(request.model_dump(mode="json")),
                 "receipt": canonical_bytes(wire).decode(), "hash": digest(wire)})
            return receipt

