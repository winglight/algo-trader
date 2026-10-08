"""Visible workspace facts, scoped to the latest owned round of a frozen plan."""
from datetime import datetime, timezone

from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.entry_client import OptionEntryPrepared
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.position_value import position_value
from .execution_views import round_orders_evidence


async def load_workspace(service, basket_id, subject, plan_id, spec=None):
    if spec is None:
        basket = await service.repository.read(basket_id, subject)
        require(basket["plan"] is not None and basket["plan"]["plan_id"] == plan_id,
                "CHART_PLAN_CHANGED", "Refresh the confirmed workspace plan.")
        spec = OptionExecutionSpec.model_validate(basket["plan"]["spec"])
    current = await service.repository.workspace_round(basket_id, subject, plan_id)
    source = dict(spec=spec, current=current, evidence=None, protection=None)
    if current is None:
        return source
    entry = OptionEntryRequest.model_validate(current["entry_request"])
    require(entry.spec == spec, "WORKSPACE_ROUND_PLAN_CHANGED", "The latest round belongs to another plan; inspect that round before continuing.")
    if current.get("preparation"):
        current, entry, evidence = await round_orders_evidence(service, current["round_id"], subject)
        require(entry.spec == spec, "WORKSPACE_ROUND_PLAN_CHANGED", "Workspace round plan changed during observation.")
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        require(service.protection is not None, "PROTECTION_UNAVAILABLE", "Current Guardian evidence is unavailable.")
        await service.guard.guard(entry.context)
        details = await service.protection.get(prepared.protection.session.protection_session_id, entry.context)
        require(details.spec == spec and details.session.round_id == current["round_id"] and
            details.session.protection_session_id == prepared.protection.session.protection_session_id and
            details.session.execution_target == entry.context,
            "PROTECTION_SCOPE_CHANGED", "Guardian returned another workspace round.")
        await service.guard.guard(entry.context)
        source.update(current=current, evidence=evidence, protection=details)
    latest = await service.repository.workspace_round(basket_id, subject, plan_id)
    require(latest is not None and latest["round_id"] == current["round_id"],
            "WORKSPACE_ROUND_CHANGED", "Workspace round changed during observation; refresh.")
    return source


def workspace_view(source, quotes, *, now, feed):
    spec, current, evidence, details = (source[key] for key in ("spec", "current", "evidence", "protection"))
    result = dict(source_state="ORDERS" if evidence is not None else "NOT_PREPARED" if current else "NOT_STARTED",
        round_id=current["round_id"] if current else None, round_state=current["state"] if current else None,
        round_no=current["round_no"] if current else None, observed_at=utc_string(now),
        position=None, protection=None, next_action_at=spec.entry_policy.entry_deadline,
        next_action_reason="本轮入场截止" if current else "计划入场截止", display_only=True)
    if evidence is not None:
        result["position"] = position_value(spec, evidence, quotes, now=now, feed=feed)
    if details is not None:
        session = details.session
        actual = {item["leg_id"]: item["signed_contracts"] for item in result["position"]["positions"]}
        observed = {item.leg_id: item.signed_contracts for item in session.actual_legs}
        agrees = all(observed.get(identity, 0) == quantity for identity, quantity in actual.items()) and set(observed) <= set(actual)
        exposed = any(actual.values())
        if exposed:
            result.update(next_action_at=spec.exit_policy.due_at, next_action_reason="必须退出")
        leased = bool(session.guardian_owner and session.guardian_epoch > 0 and session.lease_expires_at and now < utc_datetime(session.lease_expires_at))
        active = exposed and agrees and evidence.protection.ownership.complete and leased and session.status in {"ARMED", "EXIT_REQUESTED", "EXIT_WORKING"}
        result["protection"] = dict(status=session.status, active=active,
            effective_stop_value=session.effective_stop_value if active else None,
            retained_stop_value=session.effective_stop_value, highwater_value=session.highwater_value,
            resource_version=session.resource_version, lease_expires_at=session.lease_expires_at,
            quantities_agree=agrees, health_reasons=details.health_reasons,
            active_close_group_id=session.active_close_group_id, close_reason=details.close_reason)
        if session.status in {"EXIT_REQUESTED", "EXIT_WORKING", "RECOVERING", "RESIDUAL_EXPOSURE"}:
            result.update(next_action_at=None, next_action_reason="退出处理中" if session.status.startswith("EXIT") else "需核对与恢复")
        elif session.status in {"CLOSED", "FLAT_PENDING_RECONCILE"}:
            result.update(next_action_at=None, next_action_reason="本轮无期权敞口" if session.status == "CLOSED" else "等待平仓对账")
    return result


async def workspace_page(service, basket_id, subject, plan_id):
    source = await load_workspace(service, basket_id, subject, plan_id)
    details = source["protection"]
    market = details.market_evidence if details is not None else None
    return workspace_view(source, market.quotes if market is not None else [],
        now=datetime.now(timezone.utc), feed=market.feed if market is not None else service.proposals.feed if service.proposals else "provider_native")
