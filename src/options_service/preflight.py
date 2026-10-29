"""Current per-basket observations; no Risk activation, review or order writes."""
import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.models import EconomicLeg
from ati_shared_sdk.common.options.underlying_market import UnderlyingScope

from .account_views import account_capabilities
from .analysis_context import current_analysis_target, execution_bindings
from .workspace_estimates import estimate_quote_check, workspace_quote_limits


async def basket_preflight(service, basket_id, subject, *, feed=None):
    # Authorization precedes every external read, including account discovery.
    basket = await service.repository.read(basket_id, subject)
    checks, blockers = {}, set()

    async def observe(name, operation):
        try:
            value = await asyncio.wait_for(operation(), timeout=30)
            checks.setdefault(name, dict(state='OBSERVED'))
            return value
        except OptionDomainError as exc:
            checks[name] = dict(state='BLOCKED', reason_codes=[exc.code])
            blockers.add(exc.code)
        except Exception:
            # Transport bodies/URLs may contain private data.
            code = name.upper() + '_UNAVAILABLE'
            checks[name] = dict(state='UNKNOWN', reason_codes=[code])
            blockers.add(code)

    target = await observe('execution_context', lambda: current_analysis_target(service))
    origin = (basket.get('origin') or {}).get('selection') or {}
    spec = (basket.get('draft') or basket.get('plan') or {}).get('spec') or {}
    legs = [EconomicLeg.model_validate(item) for item in spec.get('legs', origin.get('legs', []))]
    expiries = sorted({leg.contract.expiry for leg in legs})
    now = datetime.now(timezone.utc)
    trade_date = now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    for blocked, code in (
        (not legs, 'PLAN_SOURCE_REQUIRED'),
        (any(expiry < trade_date for expiry in expiries), 'CONTRACT_EXPIRED'),
        (basket['status'] == 'ARCHIVED', 'BASKET_ARCHIVED'),
        (not basket.get('draft') and not basket.get('plan'), 'PLAN_DRAFT_REQUIRED'),
        (not basket.get('plan'), 'PLAN_CONFIRMATION_REQUIRED'),
        (not service.new_entry_enabled, 'OPTIONS_NEW_ENTRY_DISABLED'),
        (target is not None and bool(spec) and spec.get('execution_target') != target.model_dump(mode='json'), 'EXECUTION_TARGET_CHANGED'),
    ):
        if blocked:
            blockers.add(code)
    snapshot = calendar = capabilities = None
    if target is not None:
        async def read_limits():
            limits = await service.risk.account_limits(target)
            if limits.context != target:
                raise OptionDomainError('EXECUTION_TARGET_CHANGED', 'Limits belong to another connection.')
            checks['account_limits'] = dict(state='OBSERVED', configured=limits.configured,
                resource_version=limits.resource_version, as_of=limits.as_of)
            if not limits.configured:
                blockers.add('ACCOUNT_LIMITS_REQUIRED')
            return limits

        async def read_capabilities():
            value = await account_capabilities(service)
            if value['execution_target'] != target.model_dump(mode='json'):
                raise OptionDomainError('EXECUTION_TARGET_CHANGED', 'Capabilities belong to another connection.')
            checks['capabilities'] = dict(state='OBSERVED', feed=value['feed'],
                capability_scope='ADAPTER_ONLY', funding_model_state='NOT_EVALUATED',
                start_eligibility='NOT_EVALUATED',
                account_state=value['account']['state'], adapter_state=value['adapter']['state'],
                account_expires_at=value['account']['expires_at'], adapter_expires_at=value['adapter']['expires_at'])
            # Account permission metadata is displayed, never an admission veto.
            for source in ('adapter',):
                if value[source]['state'] != 'CURRENT':
                    blockers.add(value[source]['error_code'] or 'CAPABILITY_EVIDENCE_UNAVAILABLE')
            shape = spec.get('structure') or origin.get('structure')
            rows = [row for row in value['structures'] if row['structure'] == shape and row['route'] == 'NATIVE']
            if not rows:
                blockers.add('STRUCTURE_NOT_RELEASED')
            for row in rows:
                blockers.update(row['reason_codes'])
            return value

        async def read_admission():
            value = await service.risk.account_readiness(target)
            if value.context != target:
                raise OptionDomainError('EXECUTION_TARGET_CHANGED','Risk readiness belongs to another account.')
            checks['account_admission'] = dict(state='OBSERVED',**value.model_dump(mode='json'))
            blockers.update(value.reason_codes)
            return value

        _, capabilities, _ = await asyncio.gather(observe('account_limits', read_limits), observe('capabilities', read_capabilities),
            observe('account_admission', read_admission))
        if legs and 'CONTRACT_EXPIRED' not in blockers:
            async def read_calendar():
                bindings, _ = await execution_bindings(service, legs, target)
                query = OptionMarketQuery(context=target, legs=legs, bindings=bindings, purpose='ENTRY',
                    feed=feed if feed is not None else service.proposals.feed, **workspace_quote_limits(basket))
                value = await service.proposals.market.calendar(OptionMarketCalendarQuery(
                    context=target, legs=legs, bindings=bindings, trade_date=trade_date))
                return query, value

            observed_calendar = await observe('calendar', read_calendar)
            if observed_calendar is not None:
                query, calendar = observed_calendar
                blockers.update(calendar.reason_codes)
                sessions = calendar.calendar.get('sessions', [])
                clock = datetime.now(timezone.utc)
                session_open = (not calendar.reason_codes and clock < utc_datetime(calendar.expires_at)
                    and bool(sessions) and all(utc_datetime(s['session_open_at']) <= clock < utc_datetime(s['session_close_at'])
                        for s in sessions))
                if session_open:
                    snapshot = await observe('market', lambda: service.proposals.market.snapshot(query))
                else:
                    # The underlying can trade outside the option session. Its
                    # latest price must never be presented as an option quote.
                    blockers.add('MARKET_SESSION_CLOSED')
                    checks['market'] = dict(state='SKIPPED', reason_codes=['MARKET_SESSION_CLOSED'],
                        quote_basis='SESSION_CLOSED', live_quote_requested=False)
                    underlying = await observe('underlying', lambda: service.proposals.market.underlying_snapshot(
                        UnderlyingScope(context=target, underlying=legs[0].contract.underlying)))
                    if underlying is not None:
                        checks['underlying'].update(**underlying.model_dump(mode='json'), execution_authority=False)

    if target is not None:
        await observe('execution_context_final', lambda: service.guard.guard(target))
        current_target = await observe('execution_context_current', lambda: service.guard.current())
        if current_target != target:
            blockers.add('EXECUTION_TARGET_CHANGED')
    latest = await service.repository.read(basket_id, subject)
    if latest['resource_version'] != basket['resource_version']:
        blockers.add('RESOURCE_VERSION_CONFLICT')
    # Slow dependent reads must not extend quote/capability lifetimes.
    now = datetime.now(timezone.utc)
    if snapshot is not None:
        checks['market'].update(observed_at=snapshot.observed_at, expires_at=snapshot.expires_at,
            feed=snapshot.feed, quote_count=len(snapshot.quotes), snapshot_hash=snapshot.snapshot_hash,
            reference_pricing_declared=any(q.reference_pricing_allowed is True for q in snapshot.quotes),
            quotes=[dict(contract_id=q.contract_id, provider=q.provider, feed=q.feed, quality=q.quality,
                source_as_of=q.as_of, received_at=q.received_at,
                source_age_ms=int((now-utc_datetime(q.as_of)).total_seconds()*1000),
                greeks={key:getattr(q,key) for key in ('delta','gamma','vega_per_vol_point','theta_per_day',
                    'iv_decimal','greeks_source','greeks_as_of')},
                reference_pricing_allowed=q.reference_pricing_allowed) for q in snapshot.quotes])
        try:
            checks['market'].update(estimate_quote_check(snapshot, query, now))
            # Entry uses these same shared Greek requirements. Report absent
            # inputs before start; never manufacture them or renew their clock.
            from ati_shared_sdk.common.options.economics import portfolio_greeks
            portfolio_greeks(legs,{leg.leg_id:int(spec.get('groups',1))*leg.ratio for leg in legs},snapshot.quotes,
                now=now,max_age_ms=query.max_age_ms,max_leg_skew_ms=query.max_leg_skew_ms)
            checks['market']['greeks_state']='CURRENT'

        except OptionDomainError as exc:
            blockers.add(exc.code)
            blockers.update(snapshot.quality_reasons)
            checks['market'].update(state='BLOCKED', reason_codes=sorted(set(snapshot.quality_reasons) | {exc.code}))
    if capabilities is not None:
        for source in ('adapter',):
            expires = capabilities[source]['expires_at']
            if expires is not None and now >= utc_datetime(expires):
                blockers.add('CAPABILITY_EXPIRED')
    if calendar is not None:
        checks['calendar'].update(expires_at=calendar.expires_at, entry_deadline=calendar.entry_deadline,
            due_at=calendar.due_at, reason_codes=calendar.reason_codes)
        if now >= utc_datetime(calendar.expires_at):
            blockers.add('CALENDAR_EXPIRED')
        sessions = calendar.calendar.get('sessions', [])
        if not sessions or any(not utc_datetime(item['session_open_at']) <= now < utc_datetime(item['session_close_at']) for item in sessions):
            blockers.add('MARKET_SESSION_CLOSED')
        if calendar.entry_deadline is None or now >= utc_datetime(calendar.entry_deadline):
            blockers.add('ENTRY_WINDOW_CLOSED')
    report = dict(schema='option.basket-preflight/v1', basket_id=basket_id,
        resource_version=basket['resource_version'], status=basket['status'],
        selection_id=origin.get('selection_id'), strategy_id=origin.get('strategy_id'),
        strategy_version=origin.get('strategy_version'), structure=spec.get('structure') or origin.get('structure'),
        expiries=expiries, leg_count=len(legs), trade_date=trade_date,
        execution_target=target.model_dump(mode='json') if target is not None else None,
        as_of=utc_string(now), atomic_snapshot=False, state='BLOCKED' if blockers else 'REVIEW_REQUIRED',
        reason_codes=sorted(blockers), checks=checks, execution_authority=False,
        funding_model_state='NOT_EVALUATED', start_eligibility='NOT_EVALUATED',
        unverified=['FUNDING_MODEL_SCOPE', 'ACCOUNT_FUNDS_RECONCILIATION', 'RISK_PLAN_REVIEW', 'ENTRY_AUTHORIZATION',
            'GUARDIAN_SEND_READINESS', 'BROKER_ACCEPTANCE'])
    report['content_hash'] = digest(report)
    return report

