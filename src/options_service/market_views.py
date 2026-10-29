"""Owner-scoped charts from frozen contracts and the existing Market transport."""
import asyncio
import base64
import logging
import anyio
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerError, is_transport_failure
from algo_trader_broker_sdk.options import OptionHistoryRequest, QuoteSubscription
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.economics import quote_value
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import EconomicLeg, ExecutionTarget, OptionExecutionSpec, Quote
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.plan_streams import subscription_transport_failed
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery, UnderlyingSubscription
from .workspace_views import load_workspace, workspace_view


LOGGER = logging.getLogger(__name__)
MARKET_CLEANUP_TIMEOUT_SECONDS = 3
MARKET_RETRY_BASE_SECONDS = 1
MARKET_RETRY_MAX_SECONDS = 8


async def _close_market_resource(name, pending, source):
    # Starlette's disconnect runs inside an already-cancelled AnyIO scope.
    # Each resource gets its own shield and deadline so a slow/failed source
    # cannot leave the other source's independent lease heartbeat running.
    if pending is not None:
        pending.cancel()
        try:
            with anyio.move_on_after(MARKET_CLEANUP_TIMEOUT_SECONDS, shield=True) as closing:
                await asyncio.gather(pending, return_exceptions=True)
            if closing.cancel_called:
                LOGGER.warning('Market pending cleanup exceeded deadline', extra={'source': name})
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning('Market pending cleanup failed', extra={'source': name, 'error_type': type(exc).__name__})
    close = getattr(source, 'aclose', None) if source is not None else None
    if callable(close):
        try:
            with anyio.move_on_after(MARKET_CLEANUP_TIMEOUT_SECONDS, shield=True) as closing:
                await close()
            if closing.cancel_called:
                LOGGER.warning('Market source cleanup exceeded deadline', extra={'source': name})
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning('Market source cleanup failed', extra={'source': name, 'error_type': type(exc).__name__})


async def _close_market_resources(resources):
    with anyio.CancelScope(shield=True):
        async with anyio.create_task_group() as group:
            for name, pending, source in resources:
                group.start_soon(_close_market_resource, name, pending, source)


async def _underlying_quote_events(service, market, spec, owner_id, *, follow):
    """Recover only a disconnected source, retaining the option subscription.

    Permission, identity and protocol failures remain explicit terminal states.
    Reconnection is driven by a failed lease/transport, never by an idle quote.
    """
    source, failures = None, 0
    try:
        while True:
            try:
                if failures:
                    await service.guard.guard(spec.execution_target)
                source = await market.stream_underlying_quotes(UnderlyingSubscription(
                    context=spec.execution_target, underlying=spec.legs[0].contract.underlying,
                    owner_id=owner_id), pubsub=service.market_pubsub)
                while True:
                    quote = await anext(source)
                    failures = 0
                    yield quote, None
            except Exception as exc:
                retryable = (isinstance(exc, StopAsyncIteration) or subscription_transport_failed(exc) or is_transport_failure(exc)
                    or getattr(exc, 'code', None) == 'UNDERLYING_LEASE_LOST')
                if not retryable and not isinstance(exc, (OptionDomainError, BrokerError)):
                    raise
                await _close_market_resource('underlying_quotes', None, source)
                source = None
                yield None, dict(code=getattr(exc, 'code', 'UNDERLYING_STREAM_ENDED'),
                    message=getattr(exc, 'message', str(exc)) or 'Underlying quote stream ended.', retryable=retryable and follow)
                if not follow or not retryable:
                    return
                await asyncio.sleep(min(MARKET_RETRY_MAX_SECONDS, MARKET_RETRY_BASE_SECONDS * 2 ** min(failures, 3)))
                failures += 1
    finally:
        await _close_market_resource('underlying_quotes', None, source)


async def _workspace_calendar(service, market, spec):
    """One bounded, scoped provider read; never infer sessions from weekday/time."""
    try:
        async with asyncio.timeout(5):
            from .analysis_context import current_analysis_target, execution_bindings
            # A saved plan has no transport scope. Resolve only the read's
            # temporary context; an active round retains its actual scope.
            target=getattr(spec,'execution_target',None)
            if target is None:
                target=await current_analysis_target(service)
            bindings = spec.bindings if isinstance(spec,OptionExecutionSpec) else (await execution_bindings(service,spec.legs,target))[0]
            query = OptionMarketCalendarQuery(context=target, legs=spec.legs,
                bindings=bindings, trade_date=datetime.now(ZoneInfo('America/New_York')).date().isoformat())
            await service.guard.guard(target)
            evidence = await market.calendar(query)
            await service.guard.guard(target)
            require(evidence.query == query, 'CALENDAR_SCOPE_CHANGED', 'Calendar returned another workspace scope.')
            return evidence.model_dump(mode='json')
    except Exception as exc:
        LOGGER.warning('Workspace calendar unavailable', extra={'error_type': type(exc).__name__})
        return dict(error=getattr(exc, 'code', 'CALENDAR_TIMEOUT' if isinstance(exc, TimeoutError) else 'CALENDAR_UNAVAILABLE'))


def workspace_market_session(evidence, spec, now):
    unknown = dict(status='UNKNOWN', is_open=None, as_of=utc_string(now), display_only=True)
    if not evidence or evidence.get('error'):
        return dict(unknown, reason=evidence.get('error') if evidence else 'CALENDAR_WAITING')
    calendar = evidence['calendar']
    if (calendar['trade_date'] != now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
            or now < utc_datetime(calendar['observed_at'])
            or any(not utc_datetime(source['valid_from']) <= now < utc_datetime(source['valid_until']) for source in calendar['sources'])):
        return dict(unknown, reason='CALENDAR_EXPIRED')
    sessions = calendar['sessions']
    if {row['canonical_id'] for row in sessions} != {leg.contract.contract_id for leg in spec.legs}:
        return dict(unknown, reason='CALENDAR_SCOPE_CHANGED')
    rows = []
    for row in sessions:
        if row['is_trading_day'] is False:
            state = 'CLOSED'
        elif row['reason_codes'] or not row['session_open_at'] or not row['session_close_at']:
            return dict(unknown, reason='CALENDAR_SESSION_UNKNOWN')
        else:
            state = 'PREOPEN' if now < utc_datetime(row['session_open_at']) else 'OPEN' if now < utc_datetime(row['session_close_at']) else 'CLOSED'
        rows.append(dict(contract_id=row['canonical_id'], status=state, is_open=state == 'OPEN',
            session_open_at=row['session_open_at'], session_close_at=row['session_close_at']))
    states = {row['status'] for row in rows}
    fresh = now < utc_datetime(evidence['expires_at'])
    # Closing boundaries are retained calendar facts, like auto-archive's
    # session_closed. An expired capability TTL must not reopen a closed row.
    # Current/open session eligibility still requires unexpired evidence.
    if not fresh and states != {'CLOSED'}:
        return dict(unknown, reason='CALENDAR_EXPIRED')
    return dict(status=next(iter(states)) if len(states) == 1 else 'PARTIAL_SESSION',
        is_open=all(row['is_open'] for row in rows), as_of=utc_string(now),
        source_observed_at=calendar['observed_at'], expires_at=evidence['expires_at'],
        evidence_current=fresh, trade_date=calendar['trade_date'], sessions=rows, display_only=True)


class AnalysisBinding(EvidenceModel):
    contract_id: str
    provider_contract_id: str
    local_symbol: str
    exchange: str | None
    generation: int


class AnalysisQuotePolicy(EvidenceModel):
    trade_date: str
    max_quote_age_ms: int = 3000
    max_leg_skew_ms: int = 1000


class AnalysisMarketContext(EvidenceModel):
    """Read-only accepted contracts. Never fabricate an executable trade plan."""
    execution_target: ExecutionTarget
    legs: list[EconomicLeg]
    bindings: list[AnalysisBinding]
    entry_policy: AnalysisQuotePolicy
    plan_version: int = 0


class ChartHistoryQuery(EvidenceModel):
    plan_id: Identifier | None = None
    draft_version: int | None = Field(default=None, ge=1)
    history_date: date | None = None
    time_from: str | None = None
    time_to: str | None = None
    timeframe: str = Field(default="1Min", pattern=r"^(1|5|15|30)Min$")
    cursor: str | None = Field(default=None, max_length=8192)
    limit: int = Field(default=200, ge=1, le=500)

    @model_validator(mode="after")
    def window(self):
        require((self.plan_id is None) != (self.draft_version is None), "CHART_CONTEXT_REQUIRED", "Choose a confirmed plan or the current saved draft.")
        require((self.time_from is None) == (self.time_to is None), "CHART_WINDOW_INVALID", "Use both history window bounds.")
        require(self.history_date is None or self.time_from is None, "CHART_WINDOW_INVALID", "Choose a New York history date or explicit time bounds.")
        if self.time_from is not None:
            require(timedelta(0) < utc_datetime(self.time_to) - utc_datetime(self.time_from) <= timedelta(days=1),
                    "CHART_WINDOW_INVALID", "Chart history is bounded to one day.")
        return self


async def frozen_market(service, basket_id, subject, plan_id, draft_version=None, *, qualify=True):
    basket = await service.repository.read(basket_id, subject)
    require((plan_id is None) != (draft_version is None), "CHART_CONTEXT_REQUIRED", "Choose a confirmed plan or the current saved draft.")
    if draft_version is not None:
        plan = basket["draft"]
        require(basket["resource_version"] == draft_version and (plan is not None or basket.get("origin") and not basket["plan"]),
                "CHART_DRAFT_CHANGED", "Refresh the saved analysis draft.")
    else:
        plan = basket["plan"]
        require(plan is not None and plan["plan_id"] == plan_id, "CHART_PLAN_CHANGED", "Refresh the confirmed workspace plan.")
    require(service.proposals is not None, 'OPTION_MARKET_UNAVAILABLE', 'Local Market is unavailable.')
    from .analysis_context import current_analysis_target, resolve_legs
    if basket.get('status') == 'RUNNING':
        require(plan is not None,'CHART_CONTEXT_REQUIRED','Active rounds require their frozen plan.')
        current=await service.repository.workspace_round(basket_id,subject,plan_id)
        if current is not None and current['state'] not in {'CLOSED','CANCELED','BLOCKED'}:
            entry=OptionEntryRequest.model_validate(current['entry_request'])
            await service.guard.guard(entry.context)
            return entry.spec,service.proposals.market
    from .plan_binding import plan_spec
    frozen=plan_spec(plan['spec']) if plan is not None else None
    legs=list(frozen.legs) if frozen is not None else [EconomicLeg.model_validate(value) for value in basket['origin']['selection']['legs']]
    target=await current_analysis_target(service)
    resolved=await resolve_legs(service,legs,target) if qualify else None
    spec=AnalysisMarketContext(execution_target=target,legs=legs,
        bindings=[AnalysisBinding(contract_id=leg.contract.contract_id,
            provider_contract_id=resolved[leg.contract.contract_id].binding.broker_contract_id,
            local_symbol=resolved[leg.contract.contract_id].binding.local_symbol,
            exchange=resolved[leg.contract.contract_id].binding.exchange,generation=target.expected_generation) for leg in legs] if resolved is not None else [],
        entry_policy=AnalysisQuotePolicy(trade_date=frozen.entry_policy.trade_date if frozen is not None else datetime.now(ZoneInfo('America/New_York')).date().isoformat(),
            max_quote_age_ms=frozen.entry_policy.max_quote_age_ms if frozen is not None else 3000,
            max_leg_skew_ms=frozen.entry_policy.max_leg_skew_ms if frozen is not None else 1000),
        plan_version=frozen.plan_version if frozen is not None else 0)
    return spec,service.proposals.market


async def native_bindings(service, market, spec):
    if isinstance(spec,AnalysisMarketContext) and not spec.bindings:
        from .analysis_context import resolve_legs
        resolved=await resolve_legs(service,spec.legs,spec.execution_target)
        await service.guard.guard(spec.execution_target)
        return tuple(resolved[leg.contract.contract_id].binding for leg in spec.legs)
    from ati_shared_sdk.common.options.quote_bindings import frozen_quote_bindings
    bindings = await frozen_quote_bindings(market, spec)
    await service.guard.guard(spec.execution_target)
    return bindings


async def history_page(service, basket_id, subject, query):
    # Authorize owner/current account first. Option qualification belongs only
    # to its own branch; an option catalog outage must not hide stock ETH bars.
    spec, market = await frozen_market(service, basket_id, subject, query.plan_id, query.draft_version,qualify=False)
    if query.history_date is not None:
        now = datetime.now(ZoneInfo("America/New_York"))
        start = datetime.combine(query.history_date, datetime.min.time(), tzinfo=now.tzinfo).replace(hour=4)
        require(start < now, "CHART_WINDOW_INVALID", "History must start before the current New York time.")
        time_from, time_to = utc_string(start), utc_string(min(start.replace(hour=20),now))
    elif query.time_from is None:
        start = datetime.fromisoformat(spec.entry_policy.trade_date).replace(tzinfo=ZoneInfo("America/New_York"))
        now = datetime.now(start.tzinfo)
        if start.date() > now.date():
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        time_from, time_to = utc_string(start), utc_string(min(start + timedelta(days=1), now))
    else:
        time_from, time_to = query.time_from, query.time_to
    scope = digest([subject, basket_id, query.plan_id, query.draft_version, digest(spec.model_dump(mode="json")),
        time_from, time_to, query.timeframe, query.limit])
    native_cursor = None
    if query.cursor is not None:
        try:
            cursor = strict_json_loads(base64.b64decode(query.cursor, altchars=b"-_", validate=True))
            require(isinstance(cursor, dict) and set(cursor) == {"scope", "native"} and cursor["scope"] == scope
                    and isinstance(cursor["native"], str) and 0 < len(cursor["native"]) <= 4096,
                    "QUERY_CURSOR_INVALID", "Cursor belongs to another chart window or plan.")
            native_cursor = cursor["native"]
        except (ValueError, TypeError):
            raise OptionDomainError("QUERY_CURSOR_INVALID", "Invalid chart cursor.") from None
    page,option_error=None,None
    try:
        bindings = await native_bindings(service, market, spec)
        from ati_shared_sdk.common.options.market_reads import select_option_feed
        feed = select_option_feed(await market.capabilities(spec.execution_target), history=True)
        request = OptionHistoryRequest(**dataclass_to_payload(market_scope(spec.execution_target)), bindings=bindings,
            feed=feed, purpose="RESEARCH", max_age_ms=spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms, data_kind="BAR", time_from=time_from, time_to=time_to,
            timeframe=query.timeframe, adjustment="raw", cursor=native_cursor, limit=query.limit)
        page = await market.history(spec.execution_target, request)
    except (BrokerError,OptionDomainError) as exc:
        # Stock ETH rights are independent of paid option-history rights.
        # Preserve an explicit option error while still reading the stock chart.
        if exc.code not in {'OPTION_RESOURCE_DENIED','OPTION_HISTORY_UNAVAILABLE','OPTION_HISTORY_UNSUPPORTED',
                'OPTIONS_HISTORY_UNAVAILABLE','DATA_ENTITLEMENT_DENIED','OPTION_FEED_REQUIRED',
                'BROKER_OPTIONS_TRANSPORT_UNAVAILABLE','OPTION_CATALOG_BUSY','OPTION_MARKET_TRANSPORT_UNAVAILABLE'}:
            if isinstance(exc,BrokerError):raise OptionDomainError(exc.code,str(exc),status=502) from exc
            raise
        option_error=dict(code=exc.code,message=str(exc))
    await service.guard.guard(spec.execution_target)
    next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, native=page.next_cursor))).decode() if page is not None and page.next_cursor is not None else None
    underlying = None
    underlying_error = None
    if query.cursor is None:
        try:
            underlying = await market.underlying_history(UnderlyingHistoryQuery(context=spec.execution_target,
                underlying=spec.legs[0].contract.underlying, time_from=time_from, time_to=time_to, timeframe=query.timeframe))
            underlying = underlying.model_dump(mode="json")
        except (OptionDomainError, BrokerError) as exc:
            underlying_error = dict(code=exc.code, message=str(exc))
    await service.guard.guard(spec.execution_target)
    return dict(basket_id=basket_id, plan_id=query.plan_id, draft_version=query.draft_version, plan_version=spec.plan_version,
        execution_target=spec.execution_target.model_dump(mode="json"), time_from=time_from, time_to=time_to,
        timeframe=query.timeframe, bars=[dataclass_to_payload(bar) for bar in page.bars] if page is not None else [], next_cursor=next_cursor,
        acquisition_complete=page.complete if page is not None else False, coverage=page.coverage if page is not None else 'UNAVAILABLE',
        source=page.source if page is not None else None, observed_at=page.observed_at if page is not None else utc_string(datetime.now(timezone.utc)),
        price_basis="NATIVE_TRADE_OHLC_RAW", display_only=True,
        underlying=underlying, underlying_error=underlying_error,option_error=option_error)


def quote_frame(spec, feed, latest, now):
    quotes = list(latest.values())
    valuation = quote_value(spec.legs, quotes, now=now, purpose="LIQUIDATION",
        max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
        allowed_sources=frozenset({(spec.execution_target.broker, feed)}), execution_target=spec.execution_target)
    return dict(quotes=[quote.model_dump(mode="json") for quote in quotes], feed=feed,
        observed_at=utc_string(now), quote_as_of=utc_string(valuation.as_of) if valuation.as_of else None,
        net_liquidation=decimal_string(valuation.value) if valuation.value is not None else None,
        quality_reasons=list(valuation.reasons), warnings=list(valuation.warnings), display_only=True)


async def quote_events(service, basket_id, subject, plan_id, spec, market, expires_at, *, follow=True, draft_version=None):
    source, pending, underlying_source, underlying_pending = None, None, None, None
    changes, change_pending = None, None
    calendar_pending, calendar = None, None
    try:
        require(service.market_pubsub is not None, "OPTION_STREAM_UNAVAILABLE", "Quote subscriptions require Local Redis transport.")
        signals = getattr(getattr(service.repository, 'events', None), 'signals', None)
        require(not follow or signals is not None, 'EVENT_TRANSPORT_UNAVAILABLE', 'Workspace changes require committed notifications.')
        if signals is not None:
            changes = await signals.open()
        bindings = await native_bindings(service, market, spec)
        from ati_shared_sdk.common.options.market_reads import select_option_feed
        feed = select_option_feed(await market.capabilities(spec.execution_target), service.proposals.feed)
        source = await market.stream_quotes(spec.execution_target, QuoteSubscription(
            **dataclass_to_payload(market_scope(spec.execution_target)), bindings=bindings, feed=feed,
            purpose="RESEARCH", max_age_ms=spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
            owner_id="workspace_" + digest([subject, basket_id, plan_id, str(uuid4())]), lease_seconds=15), pubsub=service.market_pubsub)
        underlying, underlying_error = None, None
        underlying_source = _underlying_quote_events(service, market, spec,
            "underlying_" + digest([subject, basket_id, plan_id, str(uuid4())]), follow=follow)
        if callable(getattr(market, 'calendar', None)):
            calendar_pending = asyncio.create_task(_workspace_calendar(service, market, spec))
        latest, sequence = {}, 0
        workspace_source, workspace_error = None, None
        async def refresh_workspace():
            nonlocal workspace_source, workspace_error
            try:
                if draft_version is None:
                    workspace_source = await load_workspace(service, basket_id, subject, plan_id)
                else:
                    await frozen_market(service, basket_id, subject, None, draft_version)
                workspace_error = None
            except OptionDomainError as exc:
                if exc.code in {'CHART_PLAN_CHANGED', 'CHART_DRAFT_CHANGED'}:
                    raise
                workspace_source, workspace_error = None, dict(code=exc.code, message=str(exc))
        await refresh_workspace()
        deadline = expires_at if follow else min(expires_at, datetime.now(timezone.utc) + timedelta(seconds=5))
        while datetime.now(timezone.utc) < deadline:
            if pending is None:
                pending = asyncio.create_task(anext(source))
            if underlying_source is not None and underlying_pending is None:
                underlying_pending = asyncio.create_task(anext(underlying_source))
            if changes is not None and change_pending is None:
                change_pending = asyncio.create_task(changes.wait())
            tasks = {pending} | ({underlying_pending} if underlying_pending is not None else set())
            if change_pending is not None:
                tasks.add(change_pending)
            if calendar_pending is not None:
                tasks.add(calendar_pending)
            now = datetime.now(timezone.utc)
            wake_at = quote_expiry_deadline(latest.values(), underlying, now,
                max_age_ms=spec.entry_policy.max_quote_age_ms, deadline=deadline)
            if calendar and not calendar.get('error'):
                boundaries = [calendar['expires_at'], *(row[key] for row in calendar['calendar']['sessions']
                    for key in ('session_open_at', 'session_close_at') if row.get(key))]
                wake_at = min([wake_at, *(utc_datetime(value) for value in boundaries if utc_datetime(value) > now)])
            done, _ = await asyncio.wait(tasks, timeout=max(0, (wake_at-now).total_seconds()),
                                         return_when=asyncio.FIRST_COMPLETED)
            if datetime.now(timezone.utc) >= deadline:
                return
            workspace_changed = False
            calendar_changed = calendar_pending is not None and calendar_pending in done
            if calendar_changed:
                calendar = calendar_pending.result()
                calendar_pending = None
            if change_pending is not None and change_pending in done:
                hints = change_pending.result()
                change_pending = None
                workspace_changed = any(topic == 'runtime.resync' or topic == 'options.workspace' and owner in {'*', digest([subject, basket_id])}
                                        for topic, owner in hints)
                if workspace_changed:
                    await refresh_workspace()
                elif not calendar_changed and pending not in done and (underlying_pending is None or underlying_pending not in done):
                    continue
            # Check the execution fence only on pushed inputs. Quote expiration
            # is a local, one-shot display transition and causes no HTTP/DB read.
            if workspace_changed or pending in done or underlying_pending is not None and underlying_pending in done:
                await service.guard.guard(spec.execution_target)
            if underlying_pending is not None and underlying_pending in done:
                try:
                    observed, underlying_error = underlying_pending.result()
                    if observed is not None:
                        underlying = observed
                except StopAsyncIteration:
                    # The child reports its exact terminal reason before ending.
                    underlying_source = None
                underlying_pending = None
            if pending in done:
                native = pending.result()
                pending = None
                quote = Quote(**dict(contract_id=native.canonical_id, as_of=native.quote_at,
                    **{name:getattr(native, name) for name in Quote.model_fields if name not in {"contract_id", "as_of"}}))
                prior = latest.get(quote.contract_id)
                if prior is None or utc_datetime(quote.as_of) >= utc_datetime(prior.as_of):
                    latest[quote.contract_id] = quote
            frame = quote_frame(spec, feed, latest, datetime.now(timezone.utc))
            frame.update(basket_id=basket_id, plan_id=plan_id, draft_version=draft_version, plan_version=spec.plan_version)
            frame['market_session'] = workspace_market_session(calendar, spec, datetime.now(timezone.utc))
            frame.update(workspace=workspace_view(workspace_source, latest.values(), now=datetime.now(timezone.utc),
                feed=feed) if workspace_source is not None else None, workspace_error=workspace_error)
            age = (datetime.now(timezone.utc) - utc_datetime(underlying.as_of)).total_seconds() * 1000 if underlying is not None else None
            fresh = age is not None and 0 <= age <= spec.entry_policy.max_quote_age_ms and underlying_error is None
            frame.update(underlying_quote=underlying.model_dump(mode="json") if fresh else None,
                underlying_snapshot=underlying.model_dump(mode="json") if underlying is not None else None,
                underlying_status="OBSERVED" if fresh else underlying_error['code'] if underlying_error else ("STALE" if underlying is not None else "WAITING"),
                underlying_error=underlying_error)
            sequence += 1
            yield f"id: {sequence}\nevent: market_quote\ndata: " + canonical_bytes(frame).decode() + "\n\n"
            if not follow and len(latest) == len(spec.legs) and (underlying is not None or underlying_error is not None):
                return
    except Exception as exc:
        retryable = isinstance(exc, StopAsyncIteration) or subscription_transport_failed(exc) or is_transport_failure(exc)
        if not retryable and not isinstance(exc, (OptionDomainError, BrokerError)):
            raise
        yield "event: market_error\ndata: " + canonical_bytes(dict(code=getattr(exc, "code", "OPTION_STREAM_ENDED"),
            message=str(exc) or "Quote stream ended; restart to refresh.", retryable=retryable)).decode() + "\n\n"
    finally:
        await _close_market_resources([
            ('workspace_changes', change_pending, changes),
            ('option_quotes', pending, source),
            ('underlying_quotes', underlying_pending, underlying_source),
            ('market_calendar', calendar_pending, None),
        ])


def quote_expiry_deadline(quotes, underlying, now, *, max_age_ms, deadline):
    """Schedule each observed quote's actual expiry once, then block again."""
    due = [deadline]
    for value in [*(utc_datetime(quote.as_of) for quote in quotes),
                  *([utc_datetime(underlying.as_of)] if underlying is not None else [])]:
        expiry = value + timedelta(milliseconds=max_age_ms, microseconds=1)
        if expiry > now:
            due.append(expiry)
    return min(due)
