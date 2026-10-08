"""Owner-scoped, paged views of current Orders facts; no trading mutation."""

import base64

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_client import OptionEntryPrepared
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery


async def round_orders_evidence(service, round_id, subject):
    current = await service.repository.round(round_id, subject)
    entry = OptionEntryRequest.model_validate(current["entry_request"])
    evidence = None
    if current.get("preparation"):
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        query = ProtectionOrdersQuery(context=entry.context,
            protection_session_id=prepared.protection.session.protection_session_id,
            basket_id=current["basket_id"], round_id=round_id,
            plan_hash=content_hash("OptionExecutionSpec", entry.spec.model_dump(mode="json")))
        await service.guard.guard(entry.context)
        evidence = await service.orders.research_snapshot(query)
        await service.guard.guard(entry.context)
        require(evidence.protection.query == query, "EXECUTION_SCOPE_CHANGED", "Orders returned another round.")
    return current, entry, evidence


async def execution_page(service, round_id, subject, *, kind, cursor=None, limit=50):
    current, entry, evidence = await round_orders_evidence(service, round_id, subject)
    scope = digest([subject, round_id, kind])
    items, offset, reconciliation = [], 0, None
    if evidence is not None:
        protection = evidence.protection
        reconciliation = dict(complete=protection.ownership.complete, as_of=protection.ownership.as_of,
            quality_reasons=protection.ownership.quality_reasons,
            financial_sequence=protection.financial_sequence, raw_sequence=protection.raw_sequence)
        if kind == "groups":
            for observed in protection.groups:
                group = observed.order_group
                items.append(dict(group_id=group.order_group_id, intent_id=group.intent_id, command_id=group.command_id,
                    action=group.action, status=group.status, groups=group.groups, signed_limit=group.signed_limit,
                    resource_version=observed.resource_version, progress_reasons=observed.progress_reasons,
                    active_close=observed.active_close, dispatch_attempted=observed.dispatch_attempted,
                    reprice_pending=observed.reprice_request is not None))
            items.sort(key=lambda item: item["group_id"])
        elif kind == "fills":
            fees = {fee.fill_id: fee for fee in evidence.fee_revisions}
            for fill in evidence.fills:
                fee = fees.get(fill.fill_id)
                items.append({**fill.model_dump(mode="json"), "fee_cash": fee.fee_cash if fee else None,
                    "fee_status": fee.status if fee else None, "fee_revision": fee.revision if fee else None})
            items.sort(key=lambda item: (item["effective_at"], item["fill_id"]))
        else:
            items = sorted((lot.model_dump(mode="json") for lot in protection.lots), key=lambda item: item["lot_id"])
        # Observation time changes on every read. Only changed facts invalidate
        # pagination; a new timestamp alone cannot make page two unreachable.
        checkpoint = digest(dict(items=items, financial_sequence=protection.financial_sequence,
            raw_sequence=protection.raw_sequence, complete=protection.ownership.complete,
            quality_reasons=protection.ownership.quality_reasons))
    else:
        checkpoint = digest([round_id, current["resource_version"], "NOT_PREPARED"])
    if cursor:
        try:
            value = strict_json_loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            require(isinstance(value, dict) and set(value) == {"scope", "checkpoint", "offset"}
                and value["scope"] == scope and type(value["offset"]) is int and value["offset"] > 0,
                "EXECUTION_CURSOR_INVALID", "Cursor belongs to another view.")
            if value["checkpoint"] != checkpoint:
                raise OptionDomainError("EXECUTION_PAGE_CHANGED", "Orders facts changed; refresh the first page.", status=409)
            offset = value["offset"]
            require(offset < len(items), "EXECUTION_CURSOR_INVALID", "Cursor exceeds the current view.")
        except (ValueError, TypeError, KeyError):
            require(False, "EXECUTION_CURSOR_INVALID", "Invalid execution cursor.")
    next_cursor = None
    if offset + limit < len(items):
        next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, checkpoint=checkpoint, offset=offset + limit))).decode()
    return dict(round_id=round_id, basket_id=current["basket_id"], execution_target=entry.context.model_dump(mode="json"),
        round_state=current["state"], kind=kind, items=items[offset:offset + limit], next_cursor=next_cursor,
        checkpoint=checkpoint, reconciliation=reconciliation,
        source_state="ORDERS" if reconciliation is not None else "NOT_PREPARED")
