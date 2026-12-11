"""Validate the current book for a directly confirmed option opening."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerCapabilityError, BrokerConnectionError, BrokerContractError
from algo_trader_broker_sdk.options import OptionMarketSnapshot, SnapshotRequest
from algo_trader_broker_sdk.options_calendar import OptionCalendar, OptionCalendarQuery
from ati_shared_sdk.common.broker.options_validation import validate_read_response
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, utc_datetime, utc_string
from ati_shared_sdk.common.options.entry_preflight import EntryPreflightError, EntryPreflightEvidence
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exit_evaluator import ExitState, evaluate_exit
from ati_shared_sdk.common.options.market_reads import select_option_feed


async def ibkr_order_cutoff(adapter, scope, bindings, timeout, *, closing=False, allow_early=False):
    now = datetime.now(timezone.utc)
    query = OptionCalendarQuery(**dataclass_to_payload(scope), bindings=bindings,
        trade_date=now.astimezone(ZoneInfo('America/New_York')).date().isoformat())
    unavailable = 'EXIT_SESSION_UNAVAILABLE' if closing else 'ENTRY_SESSION_UNAVAILABLE'
    try:
        async with asyncio.timeout(timeout):
            calendar = await adapter.option_calendar(query)
        require(isinstance(calendar, OptionCalendar), unavailable, '无法核实券商的交易时段。')
        validate_read_response(query, calendar)
        now = datetime.now(timezone.utc)
        require(utc_datetime(calendar.observed_at) <= now < utc_datetime(calendar.expires_at),
                unavailable, '券商交易时段已过期，请重新核对。')
        cutoff_field = 'broker_close_cutoff_at' if closing else 'broker_entry_cutoff_at'
        trading_day = all(session.is_trading_day for session in calendar.sessions)
        start = cutoff = None
        if trading_day:
            require(all(session.session_open_at and session.session_close_at and getattr(session, cutoff_field)
                        and not session.reason_codes for session in calendar.sessions),
                    unavailable, '券商未提供全部合约的有效交易时段。')
            start = max(utc_datetime(session.session_open_at) for session in calendar.sessions)
            cutoff = min(utc_datetime(getattr(session, field)) for session in calendar.sessions
                         for field in (cutoff_field, 'session_close_at'))
            if start <= now < cutoff:
                return cutoff, None
            if allow_early and len(calendar.sessions) == 1:
                early = calendar.sessions[0].early_session
                if early is not None:
                    early_open, early_close = map(utc_datetime, (early.open_at, early.close_at))
                    if now < early_open:
                        start, cutoff = early_open, early_close
                    elif now < early_close:
                        return early_close, True
    except (TimeoutError, OptionDomainError, BrokerCapabilityError, BrokerConnectionError, BrokerContractError) as exc:
        raise OptionDomainError(unavailable, '未能核实 IBKR 委托交易时段，请重新核对。') from exc
    if closing:
        raise OptionDomainError('EXIT_SESSION_CLOSED', '当前 IBKR 委托交易时段未开放，平仓未发送。')
    raise EntryPreflightError('ENTRY_SESSION_CLOSED', '当前 IBKR 委托交易时段未开放，开仓未发送。',
        EntryPreflightEvidence(reason='SESSION_CLOSED', checked_at=utc_string(now),
            session_open_at=utc_string(start) if start else None, session_close_at=utc_string(cutoff) if cutoff else None))


async def direct_open_quote_deadline(adapter, scope, capabilities, spec, bindings, *, signed_limit=None):
    policy = spec.entry_policy
    bindings = tuple(bindings)
    max_age_ms = min(policy.max_quote_age_ms, 1000)
    timeout = min(0.8, max_age_ms / 1000)
    try:
        # Protection reads require executable BBO without waiting for models or Greeks.
        query = SnapshotRequest(**dataclass_to_payload(scope), bindings=bindings,
            feed=select_option_feed(capabilities), purpose='PROTECTION',
            max_age_ms=max_age_ms, max_leg_skew_ms=policy.max_leg_skew_ms)
        async with asyncio.timeout(timeout):
            cached = getattr(adapter, 'option_cached_executable_snapshot', None)
            snapshot = await cached(query) if cached is not None else None
            if snapshot is None:
                snapshot = await adapter.option_snapshot(query)
        require(isinstance(snapshot, OptionMarketSnapshot), 'ENTRY_QUOTE_UNAVAILABLE', '开仓前的盘口回报格式无效。')
        validate_read_response(query, snapshot)
    except (TimeoutError, OptionDomainError, BrokerCapabilityError, BrokerConnectionError, BrokerContractError) as exc:
        raise OptionDomainError('ENTRY_QUOTE_UNAVAILABLE', '开仓前未取得当前可执行行情，请重新核对。') from exc

    now = datetime.now(timezone.utc)
    observed = utc_datetime(snapshot.observed_at)
    require(snapshot.complete and not snapshot.missing_contract_ids and snapshot.quotes and observed <= now,
        'ENTRY_QUOTE_UNAVAILABLE', '开仓前的逐腿盘口尚未核实，请重新核对。')
    clocks = [utc_datetime(quote.quote_at) for quote in snapshot.quotes]
    deadline = min(clocks) + timedelta(milliseconds=max_age_ms)
    require(max(clocks) <= observed and now < deadline and snapshot.max_leg_skew_ms <= policy.max_leg_skew_ms
        and max(clocks) - min(clocks) <= timedelta(milliseconds=policy.max_leg_skew_ms),
        'ENTRY_QUOTE_UNAVAILABLE', '开仓前的逐腿盘口已过期或时间不同步，请重新核对。')

    quotes = {quote.canonical_id:quote for quote in snapshot.quotes}
    leg_quotes = {}
    liquidation, entry = Decimal(0), Decimal(0)
    with localcontext() as arithmetic:
        arithmetic.prec = 160
        for leg in spec.legs:
            quote = quotes[leg.contract.contract_id]
            require(quote.quality == 'EXECUTABLE' and quote.provider == spec.execution_target.broker
                and quote.entitlement_scope == scope.account
                and utc_datetime(quote.quote_at) <= utc_datetime(quote.received_at) <= observed
                and quote.bid is not None and quote.ask is not None,
                'ENTRY_QUOTE_UNAVAILABLE', '开仓需要同一券商的实时可执行双边报价，请重新核对。')
            bid, ask = decimal_value(quote.bid), decimal_value(quote.ask)
            require(0 <= bid <= ask and ask > 0, 'ENTRY_QUOTE_UNAVAILABLE', '开仓前的双边报价无效。')
            leg_quotes[leg.leg_id] = dict(bid=quote.bid, ask=quote.ask)
            liquidation += leg.ratio * (bid if leg.ratio > 0 else ask)
            entry += leg.ratio * (ask if leg.ratio > 0 else bid)

    exit_policy = spec.exit_policy
    decision = evaluate_exit(exit_policy, ExitState(decimal_value(exit_policy.initial_stop_value)), now=now,
        liquidation_value=decimal_string(liquidation), actual_entry_signed_premium=decimal_string(entry), leg_quotes=leg_quotes)
    require(decision.action != 'RECONCILE', 'ENTRY_QUOTE_UNAVAILABLE', '开仓前尚无法核验已确认的保护规则。')
    if decision.action == 'CLOSE' and not (decision.reason == 'TAKE_PROFIT' and exit_policy.profit_gate is not None):
        triggers = []
        if decision.triggered_legs:
            for leg in exit_policy.rule.leg_prices:
                if leg.leg_id in decision.triggered_legs:
                    side = 'BID' if decimal_value(leg.take_profit) > decimal_value(leg.entry) else 'ASK'
                    threshold = (decimal_string(decision.state.leg_stops[leg.leg_id])
                                 if decision.reason == 'STOP' else leg.take_profit)
                    triggers.append(dict(leg_id=leg.leg_id, price_side=side,
                        price=leg_quotes[leg.leg_id][side.lower()], threshold=threshold))
        elif decision.reason in {'STOP', 'TAKE_PROFIT'}:
            threshold = decimal_string(decision.state.effective_stop) if decision.reason == 'STOP' else exit_policy.take_profit_value
            triggers.append(dict(price_side='NET', price=decimal_string(liquidation), threshold=threshold))
        evidence = EntryPreflightEvidence(reason=decision.reason, checked_at=utc_string(now),
            observed_at=snapshot.observed_at, feed=query.feed, triggers=triggers,
            quotes=[dict(leg_id=leg.leg_id, quote_at=quotes[leg.contract.contract_id].quote_at, **leg_quotes[leg.leg_id])
                    for leg in spec.legs])
        raise EntryPreflightError('ENTRY_PROTECTION_ALREADY_TRIGGERED',
            '当前可执行盘口已触发本组合的退出保护，开仓委托未发送。', evidence)
    if signed_limit is not None and len(spec.legs) == 1:
        # Debit and credit use the same signed ordering. The persisted exact
        # order is allowed at the current executable price or a better limit.
        require(decimal_value(signed_limit) <= entry, 'ENTRY_LIMIT_AWAY_FROM_BOOK',
            f'当前可执行价 {decimal_string(entry)} 优于已确认限价 {signed_limit}，开仓未发送，请重新核对。')
    return deadline
