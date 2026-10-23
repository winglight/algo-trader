"""Read-only control guidance from retained or explicitly refreshed evidence."""
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.entry_client import OptionEntryPrepared
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest

TERMINAL = {"CLOSED", "CANCELED", "BLOCKED"}


def control_view(current):
    common = dict(context=current["entry_request"]["context"], expected_version=current["resource_version"])
    protection = current.get("protection") or (current.get("preparation") or {}).get("protection") or {}
    session = protection.get("session") or {}
    active = current["state"] not in TERMINAL and session.get("status") != "CLOSED"
    requests, groups = {}, []
    if active and not current.get("cancel_requested"):
        requests["cancel"] = common
    if active and current.get("preparation") and current["state"] not in {"PREPARING", "OPEN_REQUESTED"} and session.get("status") != "CLOSED":
        version = session.get("resource_version")
        if version:
            requests["close"] = {**common, "expected_protection_version": version}
            requests["tighten"] = {**common, "expected_protection_version": version}
            if session.get("status") == "ARMED" and not protection.get("active_close_intent_id") and not protection.get("recovery") and not protection.get("residual_exit"):
                requests["revise-prices"] = {**common, "expected_protection_version": version}
        if not protection.get("residual_exit"):
            for value in (protection.get("orders_evidence") or {}).get("groups", []):
                group = value["order_group"]
                if group["action"] not in {"OPEN", "CLOSE"} or group["status"] not in {"ACKNOWLEDGED", "PARTIALLY_FILLED"} or value.get("reprice_request"):
                    continue
                quoted = (protection.get("market_evidence") or {}).get("snapshot_hash")
                if not quoted:
                    for name in ("entry_authorization", "close_authorization"):
                        command = (protection.get(name) or {}).get("command") or {}
                        if (command.get("order_group") or {}).get("order_group_id") == group["order_group_id"]:
                            quoted = command.get("quote_snapshot_hash")
                if quoted:
                    groups.append(dict(group_id=group["order_group_id"], action=group["action"], status=group["status"],
                        signed_limit=group["signed_limit"], groups=group["groups"],
                        request={**common, "group_id": group["order_group_id"],
                            "expected_group_version": value["resource_version"], "quote_snapshot_hash": quoted}))
    review = protection.get('overnight_review')
    if active and session.get('status') == 'ARMED' and review and review['allowed']:
        requests['carry'] = {**common, 'expected_protection_version': session.get('resource_version'), 'review_hash': review['review_hash']}
    return {'confirmed_exit_policy': (protection.get("spec") or {}).get("exit_policy"), 'exit_policy': protection.get('exit_policy_override') or (protection.get('spec') or {}).get('exit_policy'),
        'leg_stops': protection.get('leg_stops', {}), 'underlying_stop': protection.get('underlying_stop'),
        'overnight_review': review, 'overnight_approval': protection.get('overnight_approval'),
        'effective_due_at': protection.get('effective_due_at'), "requests": requests, "reprice_groups": groups,
        "writer_available": active and current.get("preparation") is not None,
        "protection_version": session.get("resource_version"), "effective_stop_value": session.get("effective_stop_value"),
        "lease_expires_at": session.get("lease_expires_at"),
        "cancel_pending": bool(current.get("cancel_requested")),
        "observed_at": (protection.get("market_evidence") or {}).get("observed_at")}


async def read_round(service, round_id, subject, *, fresh=False):
    current = await service.repository.round(round_id, subject)
    if fresh and current.get("preparation") and current["state"] not in TERMINAL:
        require(service.protection is not None, "PROTECTION_UNAVAILABLE", "Current Guardian controls are unavailable.")
        entry = OptionEntryRequest.model_validate(current["entry_request"])
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        await service.guard.guard(entry.context)
        details = await service.protection.get(prepared.protection.session.protection_session_id, entry.context)
        require(details.spec == entry.spec and details.session.round_id == round_id and details.session.execution_target == entry.context
                and details.session.protection_session_id == prepared.protection.session.protection_session_id,
                "PROTECTION_SCOPE_CHANGED", "Control evidence belongs to another round.")
        await service.guard.guard(entry.context)
        current = {**current, "protection": details.model_dump(mode="json")}
    return {**current, "control_context": control_view(current)}


async def round_detail(service, round_id, subject):
    current = await read_round(service, round_id, subject)
    from .repository import row, checked
    async with service.repository.sessions() as session:
        saved = await row(session, 'SELECT payload,payload_hash,last_error FROM option_local_performance WHERE round_id=:id', dict(id=round_id))
    if saved and saved['payload']:
        value = checked(saved['payload'], saved['payload_hash'])
        if value['round_version']==current['resource_version'] and not saved['last_error']:
            require(value['round_id']==round_id and value['execution_target']==current['entry_request']['context'],
                'PERFORMANCE_SCOPE_CHANGED','Retained financial summary belongs to another round or account.')
            current['performance'] = value
    return current


async def review_carry(service, round_id, subject):
    current = await service.repository.round(round_id, subject)
    entry = OptionEntryRequest.model_validate(current['entry_request'])
    require(current.get('preparation') is not None, 'ROUND_CONTROL_UNAVAILABLE', 'A protected holding is required.')
    prepared = OptionEntryPrepared.model_validate(current['preparation']).check(entry)
    await service.guard.guard(entry.context)
    details = await service.protection.review_overnight(prepared.protection.session.protection_session_id, entry.context)
    current = {**current, 'protection': details.model_dump(mode='json')}
    return {**current, 'control_context': control_view(current)}
