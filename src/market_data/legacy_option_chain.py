"""Adapt native research observations to the public Market Data chain response."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import (
    OptionContract, OptionContractKey, OptionContractQuery, QualificationRequest, SnapshotRequest, option_contract_id,
)
from ati_shared_sdk.common.options.canonical import decimal_string, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_reads import market_scope, select_option_feed
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage, UnderlyingHistoryQuery, UnderlyingScope, UnderlyingSnapshot
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery
from pydantic import ValidationError

from .service import _calculate_dte_days, _normalize_option_rights, _select_option_expirations


CHAIN_READ_SECONDS = 32.0
QUOTE_BATCH_SIZE = 8
QUOTE_WORKERS = 2
CONTEXT_ERRORS = {'EXECUTION_TARGET_CHANGED', 'BROKER_OPTIONS_RESPONSE_INVALID', 'CONTRACT_SCOPE_MISMATCH'}
NO_STOCK_REFERENCE = {'UNDERLYING_QUOTE_MISSING', 'UNDERLYING_DATA_INVALID', 'UNDERLYING_REFERENCE_UNAVAILABLE',
                      'UNDERLYING_REFERENCE_BUSY', 'UNDERLYING_REFERENCE_STALE'}


def _numeric_fields(**values):
    return {key: float(value) if isinstance(value, str) else value for key, value in values.items() if value is not None}


def _snapshot(quote, right):
    prices = _numeric_fields(bid=quote.bid, ask=quote.ask, bidSize=quote.bid_size, askSize=quote.ask_size,
        last=quote.last_trade_price, volume=quote.volume, impliedVolatility=quote.iv_decimal,
        **{'callOpenInterest' if right == 'C' else 'putOpenInterest': quote.oi})
    greeks = _numeric_fields(delta=quote.delta, gamma=quote.gamma, vega=quote.vega_per_vol_point,
                             theta=quote.theta_per_day, impliedVol=quote.iv_decimal)
    if not prices and not greeks:
        return {}
    if greeks:
        prices['modelGreeks'] = greeks
    return dict(prices, quote_at=quote.quote_at, received_at=quote.received_at, source=quote.provider,
        feed=quote.feed, quality=quote.quality, greeks_as_of=quote.greeks_as_of,
        open_interest_as_of=quote.oi_date, open_interest_observed_at=quote.oi_observed_at,
        volume_as_of=quote.volume_as_of, last_trade_at=quote.last_trade_at)


def _stock_snapshot(quote):
    prices = _numeric_fields(bid=quote.bid, ask=quote.ask, last=quote.last,
                             bidSize=quote.bid_size, askSize=quote.ask_size)
    return dict(prices, as_of=quote.as_of, observed_at=quote.observed_at, source=quote.source, feed=quote.feed,
                price_quality=quote.price_quality, quote_time_basis=quote.quote_time_basis)


async def _underlying(market, query):
    try:
        quote = UnderlyingSnapshot.model_validate(await market.underlying_snapshot(query))
        require(quote.context == query.context and quote.underlying == query.underlying,
                'CONTRACT_SCOPE_MISMATCH', 'Underlying snapshot changed its requested scope.')
        if any(value is not None and Decimal(value) > 0 for value in (quote.last, quote.bid, quote.ask)):
            return _stock_snapshot(quote)
    except OptionDomainError as error:
        if error.code not in NO_STOCK_REFERENCE:
            raise
    try:
        reference = await market.underlying_research_reference(
            UnderlyingResearchQuery(context=query.context, underlying=query.underlying))
        require(reference.query.context == query.context and reference.query.underlying == query.underlying,
                'CONTRACT_SCOPE_MISMATCH', 'Underlying reference changed its requested scope.')
        return _stock_snapshot(reference.observation)
    except OptionDomainError as error:
        if error.code not in NO_STOCK_REFERENCE:
            raise
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    history = UnderlyingHistoryPage.model_validate(await market.underlying_history(UnderlyingHistoryQuery(
        context=query.context, underlying=query.underlying, timeframe='1Hour',
        time_from=utc_string(end - timedelta(days=7)), time_to=utc_string(end))))
    require(history.context == query.context and history.underlying == query.underlying,
            'CONTRACT_SCOPE_MISMATCH', 'Underlying history changed its requested scope.')
    require(bool(history.bars) and Decimal(history.bars[-1].close) > 0, 'UNDERLYING_QUOTE_MISSING',
            'No native underlying reference price is available.')
    bar = history.bars[-1]
    return dict(close=float(bar.close), as_of=bar.time, observed_at=history.observed_at,
                source=history.source, price_quality='HISTORICAL_CLOSE')


async def _read_quotes(market, scope, provider, feed, scope_fields, bindings, *, deadline):
    snapshots, failures = {}, {}
    batches = iter(bindings[offset:offset + QUOTE_BATCH_SIZE] for offset in range(0, len(bindings), QUOTE_BATCH_SIZE))

    async def load():
        for batch in batches:
            request = SnapshotRequest(**scope_fields, bindings=batch, feed=feed, purpose='RESEARCH',
                                      max_age_ms=30000, max_leg_skew_ms=2000, prefer_closed_reference=True)
            try:
                page = await market.native_read(request, 'option_snapshot')
            except TimeoutError:
                failures.update((binding.canonical_id, 'QUOTE_DEADLINE_EXCEEDED') for binding in batch)
                continue
            except OptionDomainError as error:
                if error.code in CONTEXT_ERRORS:
                    raise
                failures.update((binding.canonical_id, error.code) for binding in batch)
                continue
            expected = {binding.canonical_id for binding in batch}
            require({quote.canonical_id for quote in page.quotes} <= expected and all(
                (quote.provider, quote.feed, quote.entitlement_scope) == (provider, feed, scope.account)
                for quote in page.quotes), 'CONTRACT_SCOPE_MISMATCH', 'Option snapshot changed its requested scope.')
            snapshots.update((quote.canonical_id, quote) for quote in page.quotes)
            failures.update((cid, 'QUOTE_MISSING') for cid in expected - snapshots.keys())

    workers = []
    try:
        async with asyncio.timeout_at(deadline):
            workers = [asyncio.create_task(load()) for _ in range(QUOTE_WORKERS)]
            await asyncio.gather(*workers)
    except TimeoutError:
        for binding in bindings:
            if binding.canonical_id not in snapshots:
                failures.setdefault(binding.canonical_id, 'QUOTE_DEADLINE_EXCEEDED')
    except OptionDomainError as error:
        if error.code in CONTEXT_ERRORS:
            raise
        for binding in bindings:
            if binding.canonical_id not in snapshots:
                failures.setdefault(binding.canonical_id, error.code)
    finally:
        for worker in workers:
            if not worker.done():
                worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    return snapshots, failures


def _exact_contracts(symbol, selectors):
    require(1 <= len(selectors) <= 8, 'MARKET_REQUEST_INVALID', 'Specify one to eight option contracts.')
    contracts = []
    try:
        for selector in selectors:
            expiry, strike, right = selector.split('|')
            strike = Decimal(strike)
            if not strike.is_finite() or not 0 < strike <= 100000:
                raise ValueError('Invalid strike')
            key = OptionContractKey(symbol, date.fromisoformat(expiry).isoformat(), right, decimal_string(strike),
                                    'USD', 100, 'AMERICAN', 'PHYSICAL', 'STANDARD_100_SHARES')
            contracts.append(OptionContract(option_contract_id(key), key, None, None, None, 'UNKNOWN'))
    except (ValueError, BrokerContractError, InvalidOperation) as error:
        raise OptionDomainError('MARKET_REQUEST_INVALID', 'Use expiry|strike|C or expiry|strike|P for each contract.') from error
    require(len({item.canonical_id for item in contracts}) == len(contracts),
            'MARKET_REQUEST_INVALID', 'Remove duplicate option contracts.')
    return tuple(contracts)


async def _catalog_pages(query, *, start, end, center, width, right=None):
    cursor, seen = None, set()
    contracts, bindings = {}, {}
    unverified = 0
    while True:
        page = await query(expiry_from=start, expiry_to=end, right=right, limit=200, cursor=cursor,
                           strike_min=decimal_string(max(Decimal('0.001'), center - width)),
                           strike_max=decimal_string(center + width))
        for item in page.contracts:
            contracts[item.canonical_id] = item
        for binding in page.bindings or ():
            bindings[binding.canonical_id] = binding
        unverified += page.unverified_candidates or 0
        cursor = page.next_cursor
        if not cursor:
            return tuple(contracts.values()), bindings, unverified
        require(cursor not in seen and len(seen) < 5, 'OPTION_CATALOG_UNAVAILABLE',
                'The option catalog did not finish within the bounded query.')
        seen.add(cursor)


async def _nearby_contracts(market, scope_fields, symbol, center, *, target_dte_days, min_dte_days,
                            max_dte_days, strike_count, right):
    async def query(*, right=None, cursor=None, strike_min=None, strike_max=None, **kwargs):
        return await market.native_read(OptionContractQuery(**scope_fields, underlying=symbol, right=right,
            cursor=cursor, strike_min=strike_min, strike_max=strike_max, **kwargs), 'list_option_contracts')

    today = datetime.now(UTC).date()
    start = today + timedelta(days=min_dte_days)
    end = today + timedelta(days=max(min_dte_days, max_dte_days))
    target = today + timedelta(days=target_dte_days)
    directory = await query(expiry_from=start.isoformat(), expiry_to=end.isoformat(), limit=1, expirations_only=True)
    expirations = directory.listed_expirations or ()
    rights = _normalize_option_rights(right)
    side = rights[0] if len(rights) == 1 else None

    if directory.listed_expirations is None:
        # Some adapters only support physical contract pages. Discover expiries
        # using bounded near-ATM reads before widening the date range.
        width = max(Decimal(4), center * Decimal('0.0075'))
        windows = ((max(start, target - timedelta(days=7)), min(end, target + timedelta(days=7))),
                   (max(start, target - timedelta(days=21)), min(end, target + timedelta(days=21))), (start, end))
        for lower, upper in dict.fromkeys(windows):
            if lower > upper:
                continue
            listed, _, _ = await _catalog_pages(query, start=lower.isoformat(), end=upper.isoformat(),
                                                center=center, width=width, right=side)
            expirations = sorted({item.key.expiry for item in listed})
            if expirations:
                break

    selected = _select_option_expirations(expirations, target_dte_days=target_dte_days,
                                          min_dte_days=min_dte_days, max_dte_days=max(min_dte_days, max_dte_days))
    require(bool(selected), 'OPTION_CATALOG_UNAVAILABLE', 'No option expiry matched the selected DTE window.')
    expiry = selected[0]
    if directory.listed_expirations is not None:
        page = await query(expiry_from=expiry, expiry_to=expiry, right=side, strike_center=decimal_string(center),
                           strike_page=0, limit=(2 * strike_count + 1) * len(rights))
        contracts, bindings, unverified = page.contracts, {
            item.canonical_id: item for item in page.bindings or ()
        }, page.unverified_candidates or 0
    else:
        contracts, bindings, unverified = await _catalog_pages(query, start=expiry, end=expiry,
            center=center, width=max(Decimal(8), center * Decimal('0.035')), right=side)
        strikes = sorted({Decimal(item.key.strike) for item in contracts}, key=lambda strike: (abs(strike - center), strike))
        nearest = set(strikes[:2 * strike_count + 1])
        contracts = tuple(item for item in contracts if Decimal(item.key.strike) in nearest)

    require(all(item.key.underlying == symbol and item.key.expiry == expiry and item.key.right in rights
                for item in contracts), 'CONTRACT_SCOPE_MISMATCH', 'Option catalog changed its requested scope.')
    return contracts, bindings, unverified, expirations, selected


async def _qualify(market, scope_fields, missing, *, deadline):
    bindings, errors = {}, {}
    if not missing:
        return bindings, errors
    try:
        async with asyncio.timeout_at(deadline):
            result = await market.native_read(QualificationRequest(**scope_fields, contracts=missing),
                                              'qualify_option_contracts')
        require({item.canonical_id for item in result.results} <= {item.canonical_id for item in missing},
                'CONTRACT_SCOPE_MISMATCH', 'Option qualification changed its requested scope.')
        for item in result.results:
            if item.status == 'EXACT':
                bindings[item.canonical_id] = item.binding
            else:
                errors[item.canonical_id] = item.reason_codes[0] if item.reason_codes else 'QUALIFICATION_' + item.status
    except TimeoutError:
        errors.update((item.canonical_id, 'QUALIFICATION_DEADLINE_EXCEEDED') for item in missing)
    except OptionDomainError as error:
        if error.code in CONTEXT_ERRORS:
            raise
        errors.update((item.canonical_id, error.code) for item in missing)
    return bindings, errors


async def read_option_chain(market, *, symbol, sec_type='STK', exchange=None, currency=None, target_dte_days=7,
                            min_dte_days=3, max_dte_days=14, strike_count=3, include_quotes=True, right=None,
                            selectors=(), include_underlying=True):
    require(market is not None and market.runner is not None, 'OPTION_MARKET_UNAVAILABLE',
            'Native option market is unavailable.')
    require((sec_type or 'STK').upper() in {'STK', 'ETF'} and (currency or 'USD').upper() == 'USD'
            and (exchange or 'SMART').upper() == 'SMART', 'MARKET_REQUEST_INVALID',
            'This chain supports standard USD US stock and ETF options through SMART.')
    deadline = asyncio.get_running_loop().time() + CHAIN_READ_SECONDS
    async with asyncio.timeout_at(deadline):
        target = await market.runner.current_option_context()
        try:
            stock_query = UnderlyingScope(context=target, underlying=symbol.strip().upper())
        except ValidationError as error:
            raise OptionDomainError('MARKET_REQUEST_INVALID', 'Enter a valid US stock or ETF symbol.') from error
        symbol = stock_query.underlying
        scope = market_scope(target)
        scope_fields = dataclass_to_payload(scope)
        stock, center = {}, None
        if include_underlying:
            stock = await _underlying(market, stock_query)
            center = next((Decimal(str(stock[name])) for name in ('last', 'close', 'bid', 'ask')
                           if stock.get(name, 0) > 0), None)
            require(center is not None, 'UNDERLYING_QUOTE_MISSING', 'No positive underlying reference price is available.')
        if selectors:
            catalog = _exact_contracts(symbol, selectors)
            bindings, unverified = {}, 0
            expirations = selected = sorted({item.key.expiry for item in catalog})
        else:
            catalog, bindings, unverified, expirations, selected = await _nearby_contracts(
                market, scope_fields, symbol, center, target_dte_days=target_dte_days, min_dte_days=min_dte_days,
                max_dte_days=max_dte_days, strike_count=strike_count, right=right)
        catalog_ids = {item.canonical_id for item in catalog}
        bindings = {cid: binding for cid, binding in bindings.items() if cid in catalog_ids}
        missing = tuple(item for item in catalog if item.canonical_id not in bindings)
        qualified, qualification_errors = await _qualify(market, scope_fields, missing, deadline=deadline - 1)
        bindings.update(qualified)
        quotes, quote_errors, feed = {}, {}, None
        if include_quotes and bindings:
            feed = select_option_feed(await market.native_read(scope, 'option_capabilities'))
            quotes, quote_errors = await _read_quotes(market, scope, target.broker, feed, scope_fields,
                                                      tuple(bindings.values()), deadline=deadline - 1)
        await market.runner.guard_option_context(scope)

    contracts, errors = [], []
    for contract in sorted(catalog, key=lambda item: (item.key.expiry, Decimal(item.key.strike), item.key.right)):
        cid, key = contract.canonical_id, contract.key
        identity = dict(expiry=key.expiry.replace('-', ''), strike=float(key.strike), right=key.right)
        binding = bindings.get(cid)
        if binding is None:
            errors.append(dict(identity, stage='qualification', code=qualification_errors.get(cid, 'QUALIFICATION_UNAVAILABLE')))
            continue
        quote = quotes.get(cid)
        snapshot = _snapshot(quote, key.right) if quote is not None else {}
        if include_quotes and not snapshot:
            errors.append(dict(identity, stage='snapshot', code=quote_errors.get(cid, 'QUOTE_MISSING')))
        elif quote is not None and (quote.bid is None or quote.ask is None):
            errors.append(dict(identity, stage='snapshot', code='QUOTE_BBO_UNAVAILABLE'))
        contract_id = binding.broker_contract_id
        contracts.append(dict(identity, canonical_id=cid, localSymbol=binding.local_symbol,
            symbol=key.underlying, secType='OPT', currency=key.currency, exchange=binding.exchange, multiplier=key.multiplier,
            lastTradeDateOrContractMonth=identity['expiry'], dte_days=_calculate_dte_days(key.expiry), snapshot=snapshot,
            **({'conId': int(contract_id)} if contract_id.isdecimal() else {})))

    require(bool(contracts), 'OPTION_CATALOG_UNAVAILABLE', 'No verified option contracts were available.')
    notes = [f"{item['expiry']} {item['strike']:g}{item['right']}: {item['code']}" for item in errors]
    if unverified:
        notes.insert(0, f'{unverified} catalog candidates could not be verified.')
    strikes = sorted({float(item.key.strike) for item in catalog})
    current_spot = not include_underlying or stock.get('price_quality') == 'CURRENT'
    live = current_spot and (not include_quotes or any(q.quality == 'EXECUTABLE' for q in quotes.values()))
    return dict(symbol=symbol, generated_at=datetime.now(UTC).isoformat(), provider=target.broker, feed=feed,
        source='ib' if target.broker == 'IBKR' else target.broker.lower(), live_data=live,
        underlying=dict(contract=dict(symbol=symbol, secType='STK', currency='USD'), snapshot=stock,
                        reference_price=float(center) if center is not None else None),
        parameter_set=dict(exchange='SMART', multiplier='100',
                           expirations=[day.replace('-', '') for day in expirations], strikes=strikes),
        selected_expiries=[day.replace('-', '') for day in selected], selected_strikes=strikes, contracts=contracts,
        notes=notes, complete=not errors and not unverified, contract_errors=errors, unverified_candidates=unverified)
