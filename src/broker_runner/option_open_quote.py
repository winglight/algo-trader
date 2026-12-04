"""Validate the current book for a directly confirmed option opening."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerCapabilityError, BrokerConnectionError, BrokerContractError
from algo_trader_broker_sdk.options import OptionMarketSnapshot, SnapshotRequest
from ati_shared_sdk.common.broker.options_validation import validate_read_response
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exit_evaluator import ExitState, evaluate_exit
from ati_shared_sdk.common.options.market_reads import select_option_feed


async def direct_open_quote_deadline(adapter, scope, capabilities, spec, bindings):
    policy = spec.entry_policy
    try:
        # Protection reads require executable BBO without waiting for models or Greeks.
        query = SnapshotRequest(**dataclass_to_payload(scope), bindings=tuple(bindings),
            feed=select_option_feed(capabilities), purpose='PROTECTION',
            max_age_ms=policy.max_quote_age_ms, max_leg_skew_ms=policy.max_leg_skew_ms)
        async with asyncio.timeout(policy.max_quote_age_ms / 1000):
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
    deadline = min(clocks) + timedelta(milliseconds=policy.max_quote_age_ms)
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
    require(decision.action != 'CLOSE' or (decision.reason == 'TAKE_PROFIT' and exit_policy.profit_gate is not None),
        'ENTRY_PROTECTION_ALREADY_TRIGGERED', '当前可执行盘口已触发本组合的退出保护，开仓委托未发送。')
    return deadline
