"""Explicit user attribution of retained, unreferenced Account fees."""

from datetime import timezone

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.fee_allocation import FeeAllocationRequest, FeeAllocationReceipt, PendingFeeQuery, PendingFeePage
from ati_shared_sdk.common.options.models import Fill

from .options_account_fees import checked_receipt
from .options_ownership import payload, rows
from .options_store import lock_account, row


async def checked_review(session, item, fee, allocation):
    request = FeeAllocationRequest.model_validate(allocation["review_request"])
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
        and (account_key(receipt.request.context), receipt.request.command_id) == (saved["account_key"], saved["command_id"]),
        "ACCOUNT_FEE_CONFLICT", "Fee review request changed account or content.")
    return receipt


class OptionFeeReviewService:
    def __init__(self, collector):
        self.collector = collector

    async def guard(self, target):
        require(self.collector is not None and self.collector.guard is not None,
                "ACCOUNT_FEE_UNAVAILABLE", "Fee review needs the current account guard.")
        await self.collector.guard.guard(target)

    async def query(self, query):
        query = PendingFeeQuery.model_validate(query.model_dump(mode="json"))
        await self.guard(query.context)
        async with self.collector.sessions() as session:
            await lock_account(session, query.context)
            records = await rows(session, """SELECT * FROM option_account_fee_receipt
                WHERE account_key=:key AND state='PENDING' AND source_cursor>:after
                ORDER BY source_cursor LIMIT :limit""",
                {"key": account_key(query.context), "after": query.after_cursor, "limit": query.limit + 1})
            fees = [dict(cursor=item["source_cursor"], fee_key=item["fee_key"], fee_hash=item["fee_hash"],
                fee=checked_receipt(item).model_dump(mode="json"), reason=item["reason"]) for item in records[:query.limit]]
        await self.guard(query.context)
        return PendingFeePage(query=query, fees=fees, has_more=len(records) > query.limit,
            next_cursor=fees[-1]["cursor"] if fees else query.after_cursor)

    async def command(self, session, request):
        saved = await row(session, "SELECT * FROM option_account_fee_review WHERE account_key=:key AND command_id=:id",
            {"key": account_key(request.context), "id": request.command_id})
        if saved is None:
            return None
        receipt = retained(saved)
        require(receipt.request == request, "IDEMPOTENCY_CONFLICT", "Fee review command already has another request.")
        return receipt

    async def allocate(self, request):
        request = FeeAllocationRequest.model_validate(request.model_dump(mode="json"))
        await self.guard(request.context)
        target, key = request.context, account_key(request.context)
        async with self.collector.sessions() as session:
            account = await lock_account(session, target)
            previous = await self.command(session, request)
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
