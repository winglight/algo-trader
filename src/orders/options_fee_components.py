"""Project retained native commissions and explicitly attributed account fee components."""

from decimal import Decimal, localcontext

from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, digest, strict_json_loads
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import FeeRevision
from .options_store import row


def checked(value):
    wire = strict_json_loads(value["payload"])
    require(digest(wire) == value["payload_hash"], "FEE_REVISION_CONFLICT", "Retained fee source changed.")
    return FeeRevision.model_validate(wire)


async def project(session, key, fee, raw_ref, kind):
    params = {"key": key, "fill": fee.fill_id}
    latest = await row(session, """SELECT * FROM option_fee_revision WHERE account_key=:key AND fill_id=:fill
        ORDER BY revision DESC LIMIT 1""", params)
    account = await row(session, """SELECT * FROM option_fee_component_source WHERE account_key=:key AND fill_id=:fill
        AND source_kind='ACCOUNT' ORDER BY source_revision DESC LIMIT 1""", params)
    legacy_account = latest is not None and latest["raw_ref"].startswith("account-fees:")
    if account is None and kind == "BROKER" and not legacy_account:
        return fee, raw_ref
    if account is None and latest is not None:
        require(not latest["raw_ref"].startswith("fee-sources:"),
                "ACCOUNT_FEE_SOURCE_CONFLICT", "Combined fee projection lost its source records.")
        original = checked(latest)
        await session.execute("""INSERT INTO option_fee_component_source
            (account_key,fill_id,source_kind,source_revision,payload,payload_hash,raw_ref,projection_revision)
            VALUES (:key,:fill,:kind,:revision,:payload,:hash,:raw,:revision)""",
            {**params, "revision": original.revision, "payload": canonical_bytes(original.model_dump(mode="json")).decode(),
             "hash": latest["payload_hash"], "raw": latest["raw_ref"], "kind": "ACCOUNT" if legacy_account else "BROKER"})
    wire = fee.model_dump(mode="json")
    source = await row(session, """SELECT * FROM option_fee_component_source WHERE account_key=:key AND fill_id=:fill
        AND source_kind=:kind AND source_revision=:revision""", {**params, "kind": kind, "revision": fee.revision})
    if source:
        require(checked(source) == fee, "FEE_REVISION_CONFLICT", "A fee source revision cannot change contents.")
        return checked(latest), latest["raw_ref"]
    # An older native observation is retained but cannot undo the latest base.
    previous = await row(session, """SELECT * FROM option_fee_component_source WHERE account_key=:key AND fill_id=:fill
        AND source_kind=:kind ORDER BY source_revision DESC LIMIT 1""", {**params, "kind": kind})
    if previous and fee.revision < previous["source_revision"]:
        historical = await row(session, """SELECT * FROM option_fee_revision WHERE account_key=:key AND fill_id=:fill
            AND revision=:revision""", {**params, "revision": fee.revision})
        if historical and not historical["raw_ref"].startswith("fee-sources:"):
            require(checked(historical) == fee, "FEE_REVISION_CONFLICT", "Historical native fee changed.")
    await session.execute("""INSERT INTO option_fee_component_source
        (account_key,fill_id,source_kind,source_revision,payload,payload_hash,raw_ref)
        VALUES (:key,:fill,:kind,:revision,:payload,:hash,:raw)""",
        {**params, "kind": kind, "revision": fee.revision, "payload": canonical_bytes(wire).decode(),
         "hash": digest(wire), "raw": raw_ref})
    if previous and fee.revision < previous["source_revision"]:
        return checked(latest), latest["raw_ref"]
    sources = []
    for source_kind in ("BROKER", "ACCOUNT"):
        value = await row(session, """SELECT * FROM option_fee_component_source WHERE account_key=:key AND fill_id=:fill
            AND source_kind=:kind ORDER BY source_revision DESC LIMIT 1""", {**params, "kind": source_kind})
        if value is None:
            continue
        original = checked(value)
        sources.append(dict(kind=source_kind, fee=original.model_dump(mode="json"), raw_ref=value["raw_ref"]))
    # A corrected execution may restate its economic time. Keep each source's
    # original time in proof and use the current execution cost restatement.
    with localcontext() as context:
        context.prec = 160
        cash = decimal_string(sum((Decimal(item["fee"]["fee_cash"]) for item in sources), Decimal(0)))
    result = FeeRevision(fill_id=fee.fill_id, revision=(latest["revision"] if latest else 0) + 1, fee_cash=cash,
        currency="USD", status="PROVISIONAL", effective_at=fee.effective_at)
    proof = dict(account_key=key, sources=sources, revision=result.model_dump(mode="json"))
    proof_hash = digest(proof)
    await session.execute("""UPDATE option_fee_component_source SET projection_revision=:financial,
        projection_hash=:hash,projection_payload=:proof WHERE account_key=:key AND fill_id=:fill
        AND source_kind=:kind AND source_revision=:revision""",
        {**params, "kind": kind, "revision": fee.revision, "financial": result.revision,
         "hash": proof_hash, "proof": canonical_bytes(proof).decode()})
    return result, "fee-sources:" + proof_hash


async def check_projection(session, key, revision):
    source = await row(session, """SELECT projection_hash,projection_payload FROM option_fee_component_source
        WHERE account_key=:key AND fill_id=:fill AND projection_revision=:revision AND projection_payload IS NOT NULL""",
        {"key": key, "fill": revision["fill_id"], "revision": revision["revision"]})
    verify_projection(source, revision["raw_ref"], revision["payload"])


def verify_projection(source, raw_ref, revision_payload):
    require(source is not None and source["projection_payload"] is not None, "ACCOUNT_FEE_CONFLICT",
            "Fee projection lost its source proof.")
    proof = strict_json_loads(source["projection_payload"])
    require(digest(proof) == source["projection_hash"] and raw_ref == "fee-sources:" + source["projection_hash"]
            and proof["revision"] == strict_json_loads(revision_payload),
            "ACCOUNT_FEE_CONFLICT", "Fee projection differs from its retained sources.")
