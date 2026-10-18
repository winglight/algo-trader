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
from algo_trader_broker_sdk.errors import BrokerError
from algo_trader_broker_sdk.options import OptionHistoryRequest, QuoteSubscription
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.economics import quote_value
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import EconomicLeg, ExecutionTarget, OptionExecutionSpec, Quote
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery, UnderlyingSubscription
from .workspace_views import load_workspace, workspace_view


LOGGER = logging.getLogger(__name__)
MARKET_CLEANUP_TIMEOUT_SECONDS = 3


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


async def frozen_market(service, basket_id, subject, plan_id, draft_version=None):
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
        frozen=OptionExecutionSpec.model_validate(plan['spec'])
        await service.guard.guard(frozen.execution_target)
        return frozen,service.proposals.market
    frozen=OptionExecutionSpec.model_validate(plan['spec']) if plan is not None else None
    legs=list(frozen.legs) if frozen is not None else [EconomicLeg.model_validate(value) for value in basket['origin']['selection']['legs']]
    target=await current_analysis_target(service)
    resolved=await resolve_legs(service,legs,target)
    spec=AnalysisMarketContext(execution_target=target,legs=legs,
        bindings=[AnalysisBinding(contract_id=leg.contract.contract_id,
            provider_contract_id=resolved[leg.contract.contract_id].binding.broker_contract_id,
            local_symbol=resolved[leg.contract.contract_id].binding.local_symbol,
            exchange=resolved[leg.contract.contract_id].binding.exchange,generation=target.expected_generation) for leg in legs],
        entry_policy=AnalysisQuotePolicy(trade_date=frozen.entry_policy.trade_date if frozen is not None else datetime.now(ZoneInfo('America/New_York')).date().isoformat(),
            max_quote_age_ms=frozen.entry_policy.max_quote_age_ms if frozen is not None else 3000,
            max_leg_skew_ms=frozen.entry_policy.max_leg_skew_ms if frozen is not None else 1000),
        plan_version=frozen.plan_version if frozen is not None else 0)
    return spec,service.proposals.market


async def native_bindings(service, market, spec):
    from ati_shared_sdk.common.options.quote_bindings import frozen_quote_bindings
    bindings = await frozen_quote_bindings(market, spec)
    await service.guard.guard(spec.execution_target)
    return bindings


async def history_page(service, basket_id, subject, query):
    spec, market = await frozen_market(service, basket_id, subject, query.plan_id, query.draft_version)
    if query.history_date is not None:
        now = datetime.now(ZoneInfo("America/New_York"))
        start = datetime.combine(query.history_date, datetime.min.time(), tzinfo=now.tzinfo).replace(hour=9,minute=30)
        require(start < now, "CHART_WINDOW_INVALID", "History must start before the current New York time.")
        time_from, time_to = utc_string(start), utc_string(min(start.replace(hour=16,minute=15),now))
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
    try:
        bindings = await native_bindings(service, market, spec)
        from ati_shared_sdk.common.options.market_reads import select_option_feed
        feed = select_option_feed(await market.capabilities(spec.execution_target), history=True)
        request = OptionHistoryRequest(**dataclass_to_payload(market_scope(spec.execution_target)), bindings=bindings,
            feed=feed, purpose="RESEARCH", max_age_ms=spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms, data_kind="BAR", time_from=time_from, time_to=time_to,
            timeframe=query.timeframe, adjustment="raw", cursor=native_cursor, limit=query.limit)
        page = await market.history(spec.execution_target, request)
    except BrokerError as exc:
        raise OptionDomainError(exc.code, str(exc), status=502) from exc
    await service.guard.guard(spec.execution_target)
    next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, native=page.next_cursor))).decode() if page.next_cursor is not None else None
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
        timeframe=query.timeframe, bars=[dataclass_to_payload(bar) for bar in page.bars], next_cursor=next_cursor,
        acquisition_complete=page.complete, coverage=page.coverage, source=page.source, observed_at=page.observed_at,
        price_basis="NATIVE_TRADE_OHLC_RAW", display_only=True,
        underlying=underlying, underlying_error=underlying_error)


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
        try:
            underlying_source = await market.stream_underlying_quotes(UnderlyingSubscription(context=spec.execution_target,
                underlying=spec.legs[0].contract.underlying,
                owner_id="underlying_" + digest([subject, basket_id, plan_id, str(uuid4())])), pubsub=service.market_pubsub)
        except (OptionDomainError, BrokerError) as exc:
            underlying_error = exc.code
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
            now = datetime.now(timezone.utc)
            wake_at = quote_expiry_deadline(latest.values(), underlying, now,
                max_age_ms=spec.entry_policy.max_quote_age_ms, deadline=deadline)
            done, _ = await asyncio.wait(tasks, timeout=max(0, (wake_at-now).total_seconds()),
                                         return_when=asyncio.FIRST_COMPLETED)
            if datetime.now(timezone.utc) >= deadline:
                return
            workspace_changed = False
            if change_pending is not None and change_pending in done:
                hints = change_pending.result()
                change_pending = None
                workspace_changed = any(topic == 'runtime.resync' or topic == 'options.workspace' and owner in {'*', digest([subject, basket_id])}
                                        for topic, owner in hints)
                if workspace_changed:
                    await refresh_workspace()
                elif pending not in done and (underlying_pending is None or underlying_pending not in done):
                    continue
            # Check the execution fence only on pushed inputs. Quote expiration
            # is a local, one-shot display transition and causes no HTTP/DB read.
            if workspace_changed or pending in done or underlying_pending is not None and underlying_pending in done:
                await service.guard.guard(spec.execution_target)
            if underlying_pending is not None and underlying_pending in done:
                try:
                    underlying = underlying_pending.result()
                except (OptionDomainError, BrokerError, StopAsyncIteration) as exc:
                    underlying_error = getattr(exc, "code", "UNDERLYING_STREAM_ENDED")
                    await underlying_source.aclose()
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
            frame.update(workspace=workspace_view(workspace_source, latest.values(), now=datetime.now(timezone.utc),
                feed=feed) if workspace_source is not None else None, workspace_error=workspace_error)
            age = (datetime.now(timezone.utc) - utc_datetime(underlying.as_of)).total_seconds() * 1000 if underlying is not None else None
            fresh = age is not None and 0 <= age <= spec.entry_policy.max_quote_age_ms and underlying_error is None
            frame.update(underlying_quote=underlying.model_dump(mode="json") if fresh else None,
                underlying_status="OBSERVED" if fresh else underlying_error or ("STALE" if underlying is not None else "WAITING"))
            sequence += 1
            yield f"id: {sequence}\nevent: market_quote\ndata: " + canonical_bytes(frame).decode() + "\n\n"
            if not follow and len(latest) == len(spec.legs) and (underlying is not None or underlying_error is not None):
                return
    except (OptionDomainError, BrokerError, StopAsyncIteration) as exc:
        yield "event: market_error\ndata: " + canonical_bytes(dict(code=getattr(exc, "code", "OPTION_STREAM_ENDED"),
            message=str(exc) or "Quote stream ended; restart to refresh.")).decode() + "\n\n"
    finally:
        await _close_market_resources([
            ('workspace_changes', change_pending, changes),
            ('option_quotes', pending, source),
            ('underlying_quotes', underlying_pending, underlying_source),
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
