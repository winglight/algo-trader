"""Attribute immutable Account fees using explicit native execution references.

Account remains the cash authority. These revisions only restate the cost of an
existing option execution; date-only native fees retain their original date in
the receipt and use the execution's economic time for the cost projection.
"""

import logging
from decimal import Decimal, localcontext

from ati_shared_sdk.common.options.account_evidence import AccountFeeEvidence, account_key
from ati_shared_sdk.common.options.account_fees import AccountFeePage
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, digest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import FeeRevision, Fill

from .options_fills import OptionFillRepository
from .options_ownership import payload, rows
from .options_store import lock_account, row


LOGGER = logging.getLogger(__name__)


def checked_receipt(item, pages=None):
    fee_wire = payload(item["fee_payload"])
    fee = AccountFeeEvidence.model_validate(fee_wire)
    # One native page is retained verbatim with every receipt from it. Only
    # share validation for the exact same original bytes within this snapshot.
    raw_page = item["account_page"]
    page_key = (item["page_hash"], raw_page) if isinstance(raw_page, (str, bytes)) else None
    page = pages.get(page_key) if pages is not None and page_key is not None else None
    if page is None:
        page_wire = payload(raw_page)
        require(digest(page_wire) == item["page_hash"], "ACCOUNT_FEE_CONFLICT", "Retained account fee page changed.")
        model = AccountFeePage.model_validate(page_wire)
        page = account_key(model.execution_target), {(entry.cursor, entry.fee_key): entry.fee for entry in model.fees}
        if pages is not None and page_key is not None:
            pages[page_key] = page
    owner, entries = page
    require(digest(fee_wire) == item["fee_hash"] and owner == item["account_key"] and fee.fee_key == item["fee_key"] and
            entries.get((item["source_cursor"], fee.fee_key)) == fee,
            "ACCOUNT_FEE_CONFLICT", "Retained account fee differs from its authenticated page.")
    return fee


async def allocated_fee_refs(session, key, *, research_round=None):
    """Expose allocations only with their original fee and financial revision."""
    params = {'key': key}
    condition = ''
    if research_round is not None:
        params.update(basket=research_round.basket_id, round=research_round.round_id)
        condition = ''' AND EXISTS (SELECT 1 FROM option_execution_identity e
            JOIN order_fills f ON f.id=e.order_fill_id JOIN option_order_leg l ON l.order_id=f.order_id
            JOIN option_order_group g ON g.group_id=l.group_id
            WHERE e.account_key=r.account_key AND e.fill_id=r.fill_id
                AND g.account_key=:key AND g.basket_id=:basket AND g.round_id=:round)'''
    receipts = await rows(session, """SELECT r.*,v.raw_ref AS revision_ref,v.payload AS revision_payload,
        v.payload_hash AS revision_hash,p.projection_hash,p.projection_payload
        FROM option_account_fee_receipt r
        LEFT JOIN option_fee_revision v ON v.account_key=r.account_key AND v.fill_id=r.fill_id AND v.revision=r.fee_revision
        LEFT JOIN option_fee_component_source p ON p.account_key=v.account_key AND p.fill_id=v.fill_id
            AND p.projection_revision=v.revision AND CONCAT('fee-sources:',p.projection_hash)=v.raw_ref
        WHERE r.account_key=:key AND r.state='APPLIED'"""
        + condition + ' ORDER BY r.fee_key LIMIT 10001', params)
    require(len(receipts) <= 10000, "OWNERSHIP_EVIDENCE_LIMIT", "Fee allocation evidence exceeds the snapshot budget.")
    result = []
    pages = {}
    for item in receipts:
        fee = checked_receipt(item, pages)
        allocation = payload(item["allocation_payload"])
        if "review_request" in allocation:
            from .options_fee_review import checked_review
            await checked_review(session, item, fee, allocation)
        require(digest(allocation) == item["allocation_hash"] and item["fee_key"] in allocation["fee_keys"] and
                item["revision_ref"] == allocation.get("projection_raw_ref", "account-fees:" + item["allocation_hash"]) and
                payload(item["revision_payload"]) == allocation["revision"] and
                item["revision_hash"] == digest(allocation["revision"]),
                "ACCOUNT_FEE_CONFLICT", "Fee allocation differs from the retained financial revision.")
        if "projection_raw_ref" in allocation:
            from .options_fee_components import verify_projection
            verify_projection(item, item["revision_ref"], item["revision_payload"])
        result.append(item["fee_key"])
    require(len(result) == len(set(result)), "ACCOUNT_FEE_CONFLICT", "Fee allocation has duplicate component proofs.")
    return result


class OptionAccountFeeCollector:
    def __init__(self, session_factory, client, guard):
        self.sessions, self.client, self.guard = session_factory, client, guard
        self.fills = OptionFillRepository(session_factory)

    @staticmethod
    async def _cursor(session, key):
        await session.execute("""INSERT INTO option_account_fee_cursor (account_key) VALUES (:key)
            ON DUPLICATE KEY UPDATE account_key=account_key""", {"key": key})
        return await row(session, "SELECT * FROM option_account_fee_cursor WHERE account_key=:key", {"key": key})

    async def ingest(self, target, page, *, after_cursor):
        page = AccountFeePage.model_validate(page.model_dump(mode="json"))
        require(page.execution_target == target and all(item.cursor > after_cursor for item in page.fees) and
                (bool(page.fees) or page.next_cursor == after_cursor),
                "ACCOUNT_FEE_CONFLICT", "Account fee page changed the requested scope or cursor.")
        key, page_wire = account_key(target), page.model_dump(mode="json")
        async with self.sessions() as session:
            await lock_account(session, target)
            cursor = await self._cursor(session, key)
            require(after_cursor <= cursor["consumed_sequence"], "ACCOUNT_FEE_GAP", "Fee collection skipped an unconsumed page.")
            for item in page.fees:
                wire = item.fee.model_dump(mode="json")
                previous = await row(session, "SELECT * FROM option_account_fee_receipt WHERE account_key=:key AND fee_key=:fee",
                    {"key": key, "fee": item.fee_key})
                if previous:
                    require(checked_receipt(previous) == item.fee and previous["source_cursor"] == item.cursor,
                            "ACCOUNT_FEE_CONFLICT", "An immutable native fee changed content or cursor.")
                    continue
                require(item.cursor > cursor["consumed_sequence"], "ACCOUNT_FEE_GAP", "Fee identity was not retained before advancing its cursor.")
                await session.execute("""INSERT INTO option_account_fee_receipt
                    (account_key,fee_key,source_cursor,fee_payload,fee_hash,account_page,page_hash)
                    VALUES (:key,:fee,:cursor,:payload,:hash,:page,:page_hash)""",
                    {"key": key, "fee": item.fee_key, "cursor": item.cursor, "payload": canonical_bytes(wire).decode(),
                     "hash": digest(wire), "page": canonical_bytes(page_wire).decode(), "page_hash": digest(page_wire)})
            await session.execute("UPDATE option_account_fee_cursor SET consumed_sequence=:cursor WHERE account_key=:key",
                {"key": key, "cursor": max(cursor["consumed_sequence"], page.next_cursor)})

    async def _execution(self, session, key, native):
        candidates = await rows(session, """SELECT DISTINCT e.* FROM option_execution_identity e
            LEFT JOIN option_execution_alias a ON a.account_key=e.account_key
                AND a.contract_id=e.contract_id AND a.financial_execution_id=e.broker_execution_id
            WHERE e.account_key=:key AND (e.broker_execution_id=:native OR a.match_candidate=:native)
            ORDER BY e.revision DESC LIMIT 201""", {"key": key, "native": native})
        require(bool(candidates), "ACCOUNT_FEE_EXECUTION_PENDING", "The referenced option execution has not arrived.")
        require(len(candidates) <= 200 and len({item["fill_id"] for item in candidates}) == 1,
                "ACCOUNT_FEE_EXECUTION_AMBIGUOUS", "A fee requires one exact financial execution.")
        identity = candidates[0]
        wire = payload(identity["payload"])
        fill = Fill.model_validate(wire)
        require(digest(wire) == identity["payload_hash"] and
                (fill.fill_id, fill.broker_execution_id, fill.contract_id) ==
                (identity["fill_id"], identity["broker_execution_id"], identity["contract_id"]),
                "ACCOUNT_FEE_CONFLICT", "The original execution identity changed.")
        if fill.broker_execution_id != native:
            alias_key = digest([key, native, fill.contract_id])
            alias = await row(session, "SELECT * FROM option_execution_alias WHERE alias_key=:id", {"id": alias_key})
            require(alias is not None, "ACCOUNT_FEE_CONFLICT", "The execution has no retained native alias.")
            proof = payload(alias["proof_payload"])
            require(alias["account_key"] == key and alias["financial_execution_id"] == fill.broker_execution_id and
                    alias["proof_hash"] == digest(proof) and alias["identity_hash"] == digest([
                        alias_key, proof, fill.broker_execution_id, alias["financial_effective_at"]]) and
                    (proof["group_id"], proof["leg_id"], proof["contract_id"], proof["side"]) ==
                    (fill.order_group_id, fill.leg_id, fill.contract_id, fill.side),
                    "ACCOUNT_FEE_CONFLICT", "Native alias differs from the execution's retained ownership.")
        await self.fills._view(session, key, identity["order_fill_id"])
        return fill

    async def apply(self, target, fee_key):
        key = account_key(target)
        async with self.sessions() as session:
            account = await lock_account(session, target)
            item = await row(session, "SELECT * FROM option_account_fee_receipt WHERE account_key=:key AND fee_key=:fee",
                {"key": key, "fee": fee_key})
            require(item is not None, "ACCOUNT_FEE_NOT_FOUND", "Account fee receipt is missing.")
            fee = checked_receipt(item)
            if item["state"] == "APPLIED":
                return False
            require(fee.broker_execution_id is not None,
                    "ACCOUNT_FEE_REFERENCE_REQUIRED", "Only an explicitly referenced native execution fee can be attributed.")
            fill = await self._execution(session, key, fee.broker_execution_id)
            await self.post(session, target, account, item, fee, fill)
            return True

    async def post(self, session, target, account, item, fee, fill, *, review=None):
        key, fee_key = account_key(target), item["fee_key"]
        components = await rows(session, """SELECT * FROM option_account_fee_receipt
            WHERE account_key=:key AND fill_id=:fill AND state='APPLIED' ORDER BY fee_revision LIMIT 10001""",
            {"key": key, "fill": fill.fill_id})
        require(len(components) < 10000, "ACCOUNT_FEE_LIMIT", "Execution fee components exceed the reconciliation budget.")
        latest = await row(session, "SELECT * FROM option_fee_revision WHERE account_key=:key AND fill_id=:fill ORDER BY revision DESC LIMIT 1",
            {"key": key, "fill": fill.fill_id})
        require(fee.broker_execution_id is not None or review is not None,
                "ACCOUNT_FEE_REFERENCE_REQUIRED", "Unreferenced account fees require explicit review.")
        if latest:
            if not components:
                require(review is not None, "ACCOUNT_FEE_SOURCE_CONFLICT",
                        "Adding an account adjustment to native commissions requires explicit review.")
            else:
                prior = components[-1]
                previous_allocation = payload(prior["allocation_payload"])
                if "projection_raw_ref" in previous_allocation:
                    await allocated_fee_refs(session, key)
                else:
                    require(digest(previous_allocation) == prior["allocation_hash"] and prior["fee_revision"] == latest["revision"] and
                            latest["raw_ref"] == "account-fees:" + prior["allocation_hash"] and
                            payload(latest["payload"]) == previous_allocation["revision"] and
                            latest["payload_hash"] == digest(previous_allocation["revision"]),
                            "ACCOUNT_FEE_SOURCE_CONFLICT", "The current fee projection is not owned by these Account components.")
        else:
            require(not components, "ACCOUNT_FEE_CONFLICT", "Applied fee components lost their financial revision.")
        native_fees = [checked_receipt(component) for component in components] + [fee]
        with localcontext() as context:
            context.prec = 160
            cash = decimal_string(sum((Decimal(value.fee_cash) for value in native_fees), Decimal(0)))
        revision = FeeRevision(fill_id=fill.fill_id, revision=(latest["revision"] + 1 if latest else 1),
            fee_cash=cash, currency="USD", status="PROVISIONAL", effective_at=fill.effective_at)
        source_ref = "account-fees:" + digest(dict(fee_keys=sorted([component["fee_key"] for component in components] + [fee_key]),
            fees=[value.model_dump(mode="json") for value in native_fees], review=None if review is None else review.model_dump(mode="json")))
        projected = await self.fills.record_fee_in_transaction(session, target, account, fee=revision,
            raw_ref=source_ref, fee_source="ACCOUNT")
        revision = FeeRevision.model_validate(projected["projected_fee"])
        allocation = dict(account_key=key, fill=fill.model_dump(mode="json"),
            fee_keys=sorted([component["fee_key"] for component in components] + [fee_key]),
            revision=revision.model_dump(mode="json"), time_basis="EXECUTION_COST_RESTATEMENT")
        if review is not None:
            allocation["review_request"] = review.model_dump(mode="json")
        if projected is not None:
            allocation["projection_raw_ref"] = projected["projection_raw_ref"]
        allocation_hash = digest(allocation)
        await session.execute("""UPDATE option_account_fee_receipt SET state='APPLIED',reason=NULL,
            fill_id=:fill,fee_revision=:revision,allocation_payload=:payload,allocation_hash=:hash,attributed_at=UTC_TIMESTAMP(6)
            WHERE account_key=:key AND fee_key=:fee""", {"key": key, "fee": fee_key, "fill": fill.fill_id,
            "revision": revision.revision, "payload": canonical_bytes(allocation).decode(), "hash": allocation_hash})
        return revision, allocation_hash

    async def collect(self, target, *, limit=100):
        require(type(limit) is int and 1 <= limit <= 100, "PAGE_INVALID", "Fee collection uses a bounded batch.")
        require(self.client is not None and self.guard is not None, "ACCOUNT_FEE_UNAVAILABLE", "Account transport and context guard are required.")
        await self.guard.guard(target)
        key = account_key(target)
        async with self.sessions() as session:
            await lock_account(session, target)
            cursor = await self._cursor(session, key)
        page = await self.client.fees(target, after_cursor=cursor["consumed_sequence"], limit=limit)
        require(len(page.fees) <= limit, "ACCOUNT_FEE_CONFLICT", "Account exceeded the requested fee page.")
        await self.guard.guard(target)
        await self.ingest(target, page, after_cursor=cursor["consumed_sequence"])
        async with self.sessions() as session:
            await lock_account(session, target)
            async def pending(after):
                return await rows(session, """SELECT fee_key,source_cursor FROM option_account_fee_receipt
                    WHERE account_key=:key AND state='PENDING' AND source_cursor>:after ORDER BY source_cursor LIMIT :limit""",
                    {"key": key, "after": after, "limit": limit})
            candidates = await pending(cursor["replay_sequence"])
            if not candidates:
                candidates = await pending(0)
        applied = 0
        for candidate in candidates:
            try:
                applied += int(await self.apply(target, candidate["fee_key"]))
            except OptionDomainError as exc:
                async with self.sessions() as session:
                    await lock_account(session, target)
                    await session.execute("UPDATE option_account_fee_receipt SET reason=:reason WHERE account_key=:key AND fee_key=:fee AND state='PENDING'",
                        {"key": key, "fee": candidate["fee_key"], "reason": exc.code})
                LOGGER.debug("Account fee %s remains unallocated: %s", candidate["fee_key"], exc.code)
        async with self.sessions() as session:
            await lock_account(session, target)
            await session.execute("UPDATE option_account_fee_cursor SET replay_sequence=:cursor WHERE account_key=:key",
                {"key": key, "cursor": candidates[-1]["source_cursor"] if candidates else 0})
        return applied
