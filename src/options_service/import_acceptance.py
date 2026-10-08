"""One accept transaction: immutable origin, draft baskets, receipt and outbox."""

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.exchange import SelectionEnvelope
from ati_shared_sdk.common.options.models import ImportReceipt

from .repository import checked, row, wire


def binding_identity(value):
    return {key: value[key] for key in ("canonical_id", "broker_contract_id", "local_symbol", "exchange",
        "account_scope", "environment", "adapter_id", "adapter_version", "metadata_version")}


async def accept_import(service, identity, request, subject, command_id):
    from algo_trader_broker_sdk import dataclass_to_payload
    body = {"import_id": identity, **request.model_dump(mode="json")}
    async with service.sessions() as session:
        current = await service.read(session, identity, subject)
        prior = await service.previous(session, subject, command_id, "ACCEPT", body, reserve=False)
    if prior is not None:
        return prior
    bundle = service.verifier.verify(SelectionEnvelope.model_validate(current["envelope"]))
    require(current["context"] == request.context.model_dump(mode="json"), "EXECUTION_TARGET_CHANGED", "Acceptance context differs from the import.")
    await service.guard.guard(request.context)
    selected = {item.selection_id: item for item in bundle.selections}
    require(set(request.item_ids) <= selected.keys(), "IMPORT_ITEMS_INVALID", "Selections must belong to this signed bundle.")
    review = current["review"]
    require(review is not None and review["review_version"] == request.review_version and review["review_hash"] == request.review_hash,
            "IMPORT_REVIEW_CHANGED", "Acceptance must name the retained review.")
    reviewed = {item["selection_id"]: item for item in review["items"]}
    blocked = {}
    for selection_id in request.item_ids:
        item = reviewed[selection_id]
        if item["status"] == "BLOCKED":
            blocked[selection_id] = item["reason_codes"]
            continue
        qualified = await service.qualify(selected[selection_id], request.context)
        actual = [dataclass_to_payload(result.binding) for result in qualified.results if result.binding is not None]
        if not all(result.status == "EXACT" for result in qualified.results) or {
            value["canonical_id"]: binding_identity(value) for value in actual} != {
            value["canonical_id"]: binding_identity(value) for value in item["bindings"]}:
            blocked[selection_id] = ["CONTRACT_BINDING_CHANGED"]
    await service.guard.guard(request.context)
    async with service.sessions() as session:
        prior = await service.previous(session, subject, command_id, "ACCEPT", body)
        if prior is not None:
            return prior
        latest = await service.read(session, identity, subject, lock=True)
        service.repository.version(latest, request.expected_version)
        require(latest["review"] == review, "IMPORT_REVIEW_CHANGED", "The review changed during acceptance.")
        now = await service.repository.now(session)
        require(now < utc_datetime(review["expires_at"]), "IMPORT_REVIEW_EXPIRED", "Refresh the local review before accepting.")
        results = []
        for selection_id in request.item_ids:
            selection, item = selected[selection_id], reviewed[selection_id]
            result = dict(selection_id=selection_id, selection_hash=selection.content_hash, basket_id=None,
                status="BLOCKED", reason_codes=blocked.get(selection_id, []), review_hash=review["review_hash"])
            if selection_id not in blocked:
                source = digest([bundle.iss, selection_id])
                previous = await row(session, "SELECT * FROM option_local_origin WHERE source_key=:id FOR UPDATE", {"id": source})
                if previous is not None:
                    retained = checked(previous["payload"], previous["payload_hash"])
                    if retained["selection"]["content_hash"] != selection.content_hash:
                        result["reason_codes"] = ["ORIGIN_HASH_CONFLICT"]
                    elif retained["subject"] != subject or retained["context"] != current["context"]:
                        result["reason_codes"] = ["ORIGIN_ALREADY_BOUND"]
                    else:
                        result.update(status="ACCEPTED_AS_DRAFT", basket_id=previous["basket_id"])
                else:
                    basket_id = "basket_" + source
                    await session.execute("""INSERT INTO option_local_basket
                        (basket_id,subject,account_key,context,context_hash) VALUES (:id,:subject,:key,:context,:hash)
                        ON DUPLICATE KEY UPDATE basket_id=basket_id""", dict(id=basket_id, subject=subject,
                        key=account_key(request.context), context=wire(current["context"]), hash=digest(current["context"])))
                    basket = await service.repository.basket(session, basket_id, subject, lock=True)
                    require(checked(basket["context"], basket["context_hash"]) == current["context"], "ORIGIN_ALREADY_BOUND", "Source basket binds another target.")
                    origin = dict(issuer=bundle.iss, import_id=identity, bundle_id=bundle.bundle_id, subject=subject,
                        context=current["context"], selection=selection.model_dump(mode="json", by_alias=True),
                        bindings=item["bindings"], review_hash=review["review_hash"])
                    await session.execute("""INSERT INTO option_local_origin (source_key,basket_id,payload,payload_hash)
                        VALUES (:source,:basket,:payload,:hash)""", dict(source=source, basket=basket_id, payload=wire(origin), hash=digest(origin)))
                    result.update(status="ACCEPTED_AS_DRAFT", basket_id=basket_id)
            results.append(result)
        revision = latest["receipt_revision"] + 1
        receipt = dict(schema="option.import-receipt/v1", receipt_id="receipt_" + service.identity(subject, command_id),
            bundle_id=bundle.bundle_id, instance_id=bundle.instance_id, environment=bundle.environment, revision=revision,
            content_hash="0" * 64, created_at=utc_string(now), results=results)
        receipt["content_hash"] = content_hash("ImportReceipt", receipt)
        receipt = ImportReceipt.model_validate(receipt).model_dump(mode="json", by_alias=True)
        latest.update(last_receipt=receipt, receipt_revision=revision,
            status="ACCEPTED" if all(item["status"] == "ACCEPTED_AS_DRAFT" for item in results) else "REVIEWED")
        await service.save(session, latest)
        await session.execute("""INSERT INTO option_local_outbox (event_id,kind,payload,payload_hash)
            VALUES (:id,'IMPORT_RECEIPT',:payload,:hash)""", dict(id=receipt["receipt_id"], payload=wire(receipt), hash=digest(receipt)))
        await service.receipt(session, subject, command_id, "ACCEPT", body, receipt, identity)
        return receipt
