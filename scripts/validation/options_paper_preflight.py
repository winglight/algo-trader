#!/usr/bin/env python3
"""Read-only Alpaca Paper checks through Local Options/Market/Runner.

Uses an existing basket's economic legs without rebinding or editing that basket.
Run from the Local repository with its shared SDK and adapter dependencies.
"""
import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import dotenv_values
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContract, OptionContractKey, QualificationRequest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketClient, OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.common.options.underlying_market import UnderlyingScope
from src.options_service.preferences import single_contract_tick


async def run(args):
    settings = dotenv_values('.env')
    options = dotenv_values('config/options_service.env')
    async with httpx.AsyncClient(base_url='http://localhost:8000', trust_env=False, timeout=30) as api:
        response = await api.post('/api/login', json=dict(
            username=settings['ADMIN_USERNAME'], password=settings['ADMIN_PASSWORD']))
        response.raise_for_status()
        api.headers['Authorization'] = 'Bearer ' + response.json()['access_token']
        response = await api.get('/options-api/v1/execution-context')
        response.raise_for_status()
        target = ExecutionTarget.model_validate(response.json()['execution_target'])
        if (target.broker, target.environment) != ('ALPACA', 'PAPER'):
            raise RuntimeError('This diagnostic requires the selected ALPACA PAPER account.')
        response = await api.get('/options-api/v1/baskets/' + args.basket_id)
        response.raise_for_status()
        basket = response.json()
        spec = (basket.get('draft') or {}).get('spec') or (basket.get('plan') or {}).get('spec')
        legs = spec['legs'] if spec else basket['origin']['selection']['legs']

    token = OptionServiceAuth.from_json(options['ATI_OPTIONS_SERVICE_TOKENS']).outbound_token('options')
    evidence = dict(observed_at=datetime.now(timezone.utc).isoformat(), source_basket_id=args.basket_id,
        execution_target=target.model_dump(mode='json'), read_only=True)
    async with httpx.AsyncClient(base_url='http://localhost:8102', trust_env=False, timeout=30) as transport:
        market = OptionMarketClient('http://localhost:8102', service_token=token, client=transport, timeout=30)
        capabilities = await market.capabilities(target)
        contracts = tuple(OptionContract(canonical_id=leg['contract']['contract_id'],
            key=OptionContractKey(**{k: v for k, v in leg['contract'].items() if k != 'contract_id'}),
            last_trade_at=None, exercise_cutoff_at=None, calendar_version=None, status='UNKNOWN') for leg in legs)
        qualified = await market.resolve(target, QualificationRequest(
            **dataclass_to_payload(market_scope(target)), contracts=contracts))
        evidence['qualification'] = dataclass_to_payload(qualified)
        bindings = []
        for leg in legs:
            item = next(x for x in qualified.results if x.canonical_id == leg['contract']['contract_id'])
            if item.status != 'EXACT' or item.binding is None:
                raise RuntimeError('Every source economic contract must qualify exactly on Alpaca.')
            binding = item.binding
            bindings.append(dict(leg_id=leg['leg_id'], contract_id=item.canonical_id,
                broker=target.broker, environment=target.environment, profile_id=target.profile_id,
                generation=target.expected_generation, provider_contract_id=binding.broker_contract_id,
                local_symbol=binding.local_symbol, exchange=binding.exchange, trading_class=None,
                min_tick=single_contract_tick(capabilities, leg['contract'], target),
                qualified_at=binding.qualified_at, metadata_hash=digest(leg['contract'])))
        common = dict(context=target, legs=legs, bindings=bindings)
        today = datetime.now(timezone.utc).astimezone(ZoneInfo('America/New_York')).date().isoformat()
        query = OptionMarketQuery(**common, purpose='ENTRY', feed=None if args.feed == 'DEFAULT' else args.feed,
            max_age_ms=3000, max_leg_skew_ms=1000)
        evidence['query'] = query.model_dump(mode='json')
        reads = [
            ('quotes', lambda: market.snapshot(query)),
            ('calendar', lambda: market.calendar(OptionMarketCalendarQuery(**common, trade_date=today))),
            ('underlying', lambda: market.underlying_snapshot(UnderlyingScope(
                context=target, underlying=legs[0]['contract']['underlying']))),
            ('model', lambda: market.model_inputs(OptionModelInputQuery(
                **query.model_dump(mode='json'), groups=1, risk_budget_cash='1000'))),
        ]
        for label, read in reads:
            try:
                result = await read()
                evidence[label] = result.model_dump(mode='json') if hasattr(result, 'model_dump') else result
                print(label, 'received', evidence[label].get('quality_reasons', evidence[label].get('reason_codes', [])))
            except OptionDomainError as exc:
                evidence[label] = dict(error_code=exc.code, status=exc.status)
                print(label, exc.code)
    Path(args.output).write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + '\n')
    print('Read-only evidence saved:', args.output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--basket-id', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--feed', choices=['OPRA', 'INDICATIVE', 'DEFAULT'], default='INDICATIVE',
        help='DEFAULT verifies the running Market preference used by Risk/Guardian.')
    asyncio.run(run(parser.parse_args()))
