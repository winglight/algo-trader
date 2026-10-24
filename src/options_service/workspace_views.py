"""Visible workspace facts, scoped to the latest owned round of a frozen plan."""
from datetime import date, datetime, timezone, timedelta

from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from .retained_preparation import round_preparation_session
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require, OptionDomainError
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
    observed_spec = entry.spec
    same_plan = observed_spec == spec
    same_account = all(getattr(observed_spec.execution_target, key) == getattr(spec.execution_target, key)
        for key in ("broker", "environment", "account_id", "profile_id"))
    active_revision = not same_plan and current['state'] not in {'CLOSED','CANCELED','BLOCKED'} and observed_spec.execution_target==spec.execution_target and observed_spec.legs==spec.legs
    historical = not same_plan and current["state"] == "CLOSED" and same_account
    completed = current["state"] == "CLOSED"
    require(same_plan or historical or active_revision,
            "WORKSPACE_ROUND_PLAN_CHANGED", "The latest round belongs to another plan; inspect that round before continuing.")
    if historical and observed_spec.execution_target != spec.execution_target:
        # The closed round's native terminal receipt survives reconnection.
        # A new plan must not pretend the old connection is still current.
        from ati_shared_sdk.common.options.protection import ProtectionDetails
        closed = ProtectionDetails.model_validate(current.get("protection"))
        require(closed.spec == observed_spec and closed.session.round_id == current["round_id"]
                and closed.session.status == "CLOSED" and closed.terminal_receipt is not None
                and not any(leg.signed_contracts for leg in closed.session.actual_legs),
                "WORKSPACE_ROUND_PLAN_CHANGED", "The prior connection's round needs a retained flat terminal receipt.")
        return dict(spec=spec, current=None, evidence=None, protection=None,
            previous_round=dict(round_id=current["round_id"], round_no=current["round_no"],
                plan_version=observed_spec.plan_version, checked_at=closed.terminal_receipt.checked_at))
    source["spec"] = observed_spec
    if current.get("preparation"):
        current, entry, evidence = await round_orders_evidence(service, current["round_id"], subject)
        require(entry.spec == observed_spec, "WORKSPACE_ROUND_PLAN_CHANGED", "Workspace round plan changed during observation.")
        prepared = round_preparation_session(current, entry)
        require(service.protection is not None, "PROTECTION_UNAVAILABLE", "Current Guardian evidence is unavailable.")
        if not completed:
            await service.guard.guard(entry.context)
        if completed:
            try:
                archive=await service.protection.closed_archive(prepared.protection_session_id,entry.context)
                details=archive.details
                source['archive_basis']=archive.basis
                source['archive_payload_hash']=archive.retained_payload_hash
                source['archive_omitted_observations']=archive.omitted_observation_fields
            except OptionDomainError as exc:
                if exc.code!='PROTECTION_ARCHIVE_REQUIRED':
                    raise
                # A late native fill may reopen Risk after Local's CLOSED
                # observation. Read that active state strictly; never apply
                # historical validation or hide the renewed exposure.
                details=await service.protection.get(prepared.protection_session_id,entry.context)
        else:
            details = await service.protection.get(prepared.protection_session_id, entry.context)
        require(details.spec == observed_spec and details.session.round_id == current["round_id"] and
            details.session.protection_session_id == prepared.protection_session_id and
            details.session.execution_target == entry.context,
            "PROTECTION_SCOPE_CHANGED", "Guardian returned another workspace round.")
        if not completed:
            await service.guard.guard(entry.context)
        source.update(current=current, evidence=evidence, protection=details)
    latest = await service.repository.workspace_round(basket_id, subject, plan_id)
    require(latest is not None and latest["round_id"] == current["round_id"] and latest["resource_version"] == current["resource_version"],
            "WORKSPACE_ROUND_CHANGED", "Workspace round changed during observation; refresh.")
    if not same_plan and not active_revision:
        previous = workspace_view(source, (), now=datetime.now(timezone.utc), feed="provider_native")
        require(previous["stage"] == "archive", "WORKSPACE_ROUND_PLAN_CHANGED",
                "The previous plan still has unresolved round facts; inspect it before continuing.")
        # New confirmation does not re-label historical lots or turn them into
        # the new plan's zero inventory. Keep its completed identity separately.
        return dict(spec=spec, current=None, evidence=None, protection=None,
            previous_round=dict(round_id=current["round_id"], round_no=current["round_no"],
                plan_version=observed_spec.plan_version, checked_at=previous["archive"]["checked_at"]))
    return source


def workspace_view(source, quotes, *, now, feed):
    spec, current, evidence, details = (source[key] for key in ("spec", "current", "evidence", "protection"))
    result = dict(source_state="ORDERS" if evidence is not None else "NOT_PREPARED" if current else "NOT_STARTED",
        round_id=current["round_id"] if current else None, round_state=current["state"] if current else None,
        round_no=current["round_no"] if current else None, observed_at=utc_string(now),
        previous_round=source.get("previous_round"),
        position=None, protection=None, stage="waiting", archive=None, next_action_at=spec.entry_policy.entry_deadline,
        next_action_reason="本轮入场截止" if current else "计划入场截止", display_only=True)
    if spec.entry_policy.schedule:
        from ati_shared_sdk.common.options.schedule import entry_day, entry_window
        day=entry_day(spec,now,review=True)
        last=spec.entry_policy.schedule.valid_to
        if day<=last:
            start,end=entry_window(spec,day)
            if now>=end and current is None:
                day=(date.fromisoformat(day)+timedelta(days=1)).isoformat()
                if day<=last: start,end=entry_window(spec,day)
            deadline=(current or {}).get('entry_request',{}).get('entry_expires_at')
            result.update(next_action_at=deadline or utc_string(start if now<start else end) if day<=last else None,
                next_action_reason='本轮入场截止' if current else '下一开窗（待交易日历核验）' if now<start else '当日开仓截止' if day<=last else '有效期已结束')
        else: result.update(next_action_at=None,next_action_reason='有效期已结束')
    if evidence is not None:
        result["position"] = position_value(spec, evidence, quotes, now=now, feed=feed)
        from .trade_details import trade_details
        result['position']['trade_legs'] = trade_details(spec, evidence)
    if details is not None:
        session = details.session
        actual = {item["leg_id"]: item["signed_contracts"] for item in result["position"]["positions"]}
        observed = {item.leg_id: item.signed_contracts for item in session.actual_legs}
        agrees = all(observed.get(identity, 0) == quantity for identity, quantity in actual.items()) and set(observed) <= set(actual)
        exposed = any(actual.values())
        if exposed or not evidence.protection.ownership.complete:
            result["stage"] = "position"
        if exposed:
            result.update(next_action_at=details.effective_due_at or spec.exit_policy.due_at, next_action_reason="必须退出")
        leased = bool(session.guardian_owner and session.guardian_epoch > 0 and session.lease_expires_at and now < utc_datetime(session.lease_expires_at))
        active = exposed and agrees and evidence.protection.ownership.complete and leased and session.status in {"ARMED", "EXIT_REQUESTED", "EXIT_WORKING"}
        result["protection"] = dict(status=session.status, active=active,
            effective_stop_value=session.effective_stop_value if active else None,
            retained_stop_value=session.effective_stop_value, highwater_value=session.highwater_value,
            resource_version=session.resource_version, lease_expires_at=session.lease_expires_at,
            quantities_agree=agrees, health_reasons=details.health_reasons,
            active_close_group_id=session.active_close_group_id, close_reason=details.close_reason,
            exit_policy=(details.exit_policy_override or spec.exit_policy).model_dump(mode='json'),
            leg_stops=details.leg_stops, underlying_stop=details.underlying_stop,
            effective_due_at=details.effective_due_at or spec.exit_policy.due_at,
            overnight_review=details.overnight_review, overnight_approval=details.overnight_approval)
        if exposed and spec.entry_policy.schedule and spec.exit_policy.overnight == 'REVIEW_DAILY':
            # The native daily due time already includes the configured exit
            # buffer. Review lead is measured from that session's close.
            schedule = spec.entry_policy.schedule
            review_at = utc_datetime(details.effective_due_at or spec.exit_policy.due_at) + timedelta(
                minutes=schedule.close_buffer_minutes-schedule.overnight_review_minutes)
            result['protection']['overnight_review_at'] = utc_string(review_at)
            result['protection']['overnight_review_due'] = now >= review_at
            if now < review_at:
                result.update(next_action_at=utc_string(review_at),next_action_reason='隔夜复核')
        if session.status in {"EXIT_REQUESTED", "EXIT_WORKING", "RECOVERING", "RESIDUAL_EXPOSURE"}:
            result.update(next_action_at=None, next_action_reason="退出处理中" if session.status.startswith("EXIT") else "需核对与恢复")
        elif session.status in {"CLOSED", "FLAT_PENDING_RECONCILE"}:
            result.update(next_action_at=None, next_action_reason="本轮无期权敞口" if session.status == "CLOSED" else "等待平仓对账")
        # The terminal receipt has already verified native terminal orders,
        # option and delivered-asset reconciliation. A fresh owned read must
        # still be flat; a retained CLOSED label alone is insufficient.
        terminal = details.terminal_receipt
        flat = not exposed and not any(item["reserved_close_contracts"] for item in result["position"]["positions"])
        groups_terminal = all(item.order_group.status in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
                              for item in evidence.protection.groups)
        archived = (current["state"] == "CLOSED" and session.status == "CLOSED" and terminal is not None
                    and terminal.request.query == evidence.protection.query and flat and groups_terminal
                    and evidence.protection.ownership.complete and not result["position"]["quality_reasons"])
        if archived:
            result.update(stage="archive", archive=dict(checked_at=terminal.checked_at,
                close_reason=details.close_reason, plan_version=spec.plan_version,basis=source.get('archive_basis'),
                retained_payload_hash=source.get('archive_payload_hash'),omitted_observation_fields=source.get('archive_omitted_observations',[])),
                next_action_at=None, next_action_reason="本轮已完成；下一轮须重新开始")
            result['archive']['no_trade'] = not result['position']['fill_count']
            result['archive']['outcome_label'] = '开仓前取消' if details.close_reason=='CANCELED_BEFORE_OPEN' else '未成交，已结束'
            if result['archive']['no_trade']:
                result.update(next_action_reason='本轮未成交，已结束；下一轮须重新开始')
        elif current["state"] == "CLOSED":
            result.update(stage="position", next_action_at=None, next_action_reason="终态事实待核对")
    return result


async def workspace_page(service, basket_id, subject, plan_id):
    source = await load_workspace(service, basket_id, subject, plan_id)
    details = source["protection"]
    market = details.market_evidence if details is not None else None
    result = workspace_view(source, market.quotes if market is not None else [],
        now=datetime.now(timezone.utc), feed=market.feed if market is not None else service.proposals.feed if service.proposals else "provider_native")
    # The compact account holdings list also reads workspaces that do not have
    # a visible market stream. It needs provider session facts to fold closed
    # markets without guessing from the browser clock or hiding unknown risk.
    from .market_views import _workspace_calendar, workspace_market_session
    provider = getattr(service.proposals, "market", None) if service.proposals else None
    calendar = await _workspace_calendar(service, provider, source["spec"]) if callable(getattr(provider, "calendar", None)) else None
    result["market_session"] = workspace_market_session(calendar, source["spec"], datetime.now(timezone.utc))
    return result
