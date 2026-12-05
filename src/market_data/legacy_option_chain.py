"""Adapt native research observations to the public Market Data chain response."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContractQuery, QualificationRequest, SnapshotRequest
from ati_shared_sdk.common.options.canonical import decimal_string, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_reads import market_scope, select_option_feed
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage, UnderlyingHistoryQuery, UnderlyingScope, UnderlyingSnapshot
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery
from pydantic import ValidationError

from .service import _calculate_dte_days, _normalize_option_rights, _select_option_expirations


CHAIN_READ_SECONDS = 18.0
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


async def _read_quotes(market, scope, scope_fields, bindings, *, deadline):
    snapshots, failures = {}, {}
    batches = iter(bindings[offset:offset + QUOTE_BATCH_SIZE] for offset in range(0, len(bindings), QUOTE_BATCH_SIZE))

    async def load(feed):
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
                (quote.provider, quote.feed, quote.entitlement_scope) == ('IBKR', feed, scope.account)
                for quote in page.quotes), 'CONTRACT_SCOPE_MISMATCH', 'Option snapshot changed its requested scope.')
            snapshots.update((quote.canonical_id, quote) for quote in page.quotes)
            failures.update((cid, 'QUOTE_MISSING') for cid in expected - snapshots.keys())

    workers = []
    try:
        async with asyncio.timeout_at(deadline):
            feed = select_option_feed(await market.native_read(scope, 'option_capabilities'))
            workers = [asyncio.create_task(load(feed)) for _ in range(QUOTE_WORKERS)]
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


async def read_legacy_option_chain(market, *, symbol, sec_type, exchange, currency, target_dte_days,
                                   min_dte_days, max_dte_days, strike_count, include_quotes, right):
    require(market is not None and market.runner is not None, 'OPTION_MARKET_UNAVAILABLE',
            'Native option market is unavailable.')
    require((sec_type or 'STK').upper() in {'STK', 'ETF'} and (currency or 'USD').upper() == 'USD'
            and (exchange or 'SMART').upper() == 'SMART', 'MARKET_REQUEST_INVALID',
            'This chain supports USD US stock and ETF options through SMART.')
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CHAIN_READ_SECONDS
    async with asyncio.timeout_at(deadline):
        target = await market.runner.current_option_context()
        require(target.broker == 'IBKR', 'OPTION_MARKET_UNAVAILABLE', 'The option chain requires the active IB connection.')
        try:
            stock_query = UnderlyingScope(context=target, underlying=symbol.strip().upper())
        except ValidationError as error:
            raise OptionDomainError('MARKET_REQUEST_INVALID', 'Enter a valid US stock or ETF symbol.') from error
        scope = market_scope(target)
        scope_fields = dataclass_to_payload(scope)
        catalog_fields = dict(**scope_fields, underlying=stock_query.underlying, strike_min=None, strike_max=None, cursor=None)
        stock = await _underlying(market, stock_query)
        center = next(Decimal(str(stock[name])) for name in ('last', 'close', 'bid', 'ask') if stock.get(name, 0) > 0)
        today = datetime.now(UTC).date()
        through = today + timedelta(days=max(60, max_dte_days, min_dte_days, target_dte_days))
        directory = await market.native_read(OptionContractQuery(
            **catalog_fields, expiry_from=today.isoformat(), expiry_to=through.isoformat(),
            right=None, limit=1, expirations_only=True), 'list_option_contracts')
        expiries = _select_option_expirations(directory.listed_expirations or (), target_dte_days=max(1, target_dte_days),
                                             min_dte_days=min_dte_days, max_dte_days=max(max_dte_days, min_dte_days))
        require(bool(expiries), 'OPTION_CATALOG_UNAVAILABLE', 'No option expiry matched the selected DTE window.')
        expiry = expiries[0]
        rights = _normalize_option_rights(right)
        page = await market.native_read(OptionContractQuery(**catalog_fields, expiry_from=expiry, expiry_to=expiry,
            right=rights[0] if len(rights) == 1 else None, strike_center=decimal_string(center), strike_page=0,
            limit=(2 * strike_count + 1) * len(rights)), 'list_option_contracts')
        require(all(contract.key.underlying == stock_query.underlying and contract.key.expiry == expiry
                    and contract.key.right in rights for contract in page.contracts), 'CONTRACT_SCOPE_MISMATCH',
                'Option catalog changed its requested scope.')
        require(bool(page.contracts), 'OPTION_CATALOG_UNAVAILABLE', 'No verified option contracts were available.')
        bindings = {item.canonical_id: item for item in page.bindings or ()}
        missing = tuple(contract for contract in page.contracts if contract.canonical_id not in bindings)
        qualification_errors = {}
        if missing:
            try:
                async with asyncio.timeout_at(deadline - 1):
                    result = await market.native_read(QualificationRequest(**scope_fields, contracts=missing),
                                                      'qualify_option_contracts')
                require({item.canonical_id for item in result.results} <= {item.canonical_id for item in missing},
                        'CONTRACT_SCOPE_MISMATCH', 'Option qualification changed its requested scope.')
                for item in result.results:
                    if item.status == 'EXACT':
                        bindings[item.canonical_id] = item.binding
                    else:
                        qualification_errors[item.canonical_id] = item.reason_codes[0] if item.reason_codes else 'QUALIFICATION_' + item.status
            except TimeoutError:
                qualification_errors.update((item.canonical_id, 'QUALIFICATION_DEADLINE_EXCEEDED') for item in missing)
            except OptionDomainError as error:
                if error.code in CONTEXT_ERRORS:
                    raise
                qualification_errors.update((item.canonical_id, error.code) for item in missing)

        quotes, quote_errors = {}, {}
        if include_quotes and bindings:
            quotes, quote_errors = await _read_quotes(market, scope, scope_fields, tuple(bindings.values()), deadline=deadline - 1)
        await market.runner.guard_option_context(scope)

    contracts, errors = [], []
    for contract in sorted(page.contracts, key=lambda item: (Decimal(item.key.strike), item.key.right)):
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
        contracts.append(dict(identity, conId=int(binding.broker_contract_id), localSymbol=binding.local_symbol,
            symbol=key.underlying, secType='OPT', currency=key.currency, exchange=binding.exchange,
            lastTradeDateOrContractMonth=identity['expiry'], dte_days=_calculate_dte_days(key.expiry), snapshot=snapshot))

    require(bool(contracts), 'OPTION_CATALOG_UNAVAILABLE', 'No verified option contracts were available.')
    unverified = page.unverified_candidates or 0
    notes = [f"{item['expiry']} {item['strike']:g}{item['right']}: {item['code']}" for item in errors]
    if unverified:
        notes.insert(0, f'{unverified} catalog candidates could not be verified.')
    strikes = sorted({float(item.key.strike) for item in page.contracts})
    return dict(symbol=stock_query.underlying, generated_at=datetime.now(UTC).isoformat(), source='ib',
        live_data=stock['price_quality'] == 'CURRENT' and (not include_quotes or any(q.quality == 'EXECUTABLE' for q in quotes.values())),
        underlying=dict(contract=dict(symbol=stock_query.underlying, secType='STK', currency='USD'),
            snapshot=stock, reference_price=float(center)),
        parameter_set=dict(exchange='SMART', multiplier='100',
                           expirations=[day.replace('-', '') for day in directory.listed_expirations], strikes=strikes),
        selected_expiries=[expiry.replace('-', '')], selected_strikes=strikes, contracts=contracts, notes=notes,
        complete=not errors and not unverified, contract_errors=errors, unverified_candidates=unverified)
