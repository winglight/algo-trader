#!/usr/bin/env python3
"""Read every active Local basket through authenticated Local MCP tools.

Run in the Local backend container; credentials stay in the existing root .env.
Exit 2 means blockers/unknown checks exist, not a failed order or permission.
"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path

import httpx
from dotenv import dotenv_values


async def collect(client):
    sequence = 0
    async def rpc(method, params):
        nonlocal sequence
        sequence += 1
        response = await client.post('/options-api/v1/mcp', json=dict(
            jsonrpc='2.0', id=sequence, method=method, params=params))
        response.raise_for_status()
        payload = response.json()
        if payload.get('id') != sequence or 'error' in payload:
            raise ValueError('Local MCP protocol refusal')
        return payload['result']
    await rpc('initialize', dict(protocolVersion='2025-03-26', capabilities={},
        clientInfo=dict(name='ati-all-baskets-preflight',version='1')))
    async def call(name, arguments):
        result = await rpc('tools/call', dict(name=name, arguments=arguments))
        if result.get('isError') or result['structuredContent'].get('ok') is not True:
            raise ValueError('Local MCP business refusal; inspect the original tool response')
        return result['structuredContent']['data']
    baskets, seen, cursor = {}, set(), None
    while True:
        page = await call('local_options_baskets', {
            'limit': 100, **({'cursor': cursor} if cursor else {})})
        for item in page['items']:
            baskets[item['basket_id']] = item
        cursor = page['next_cursor']
        if cursor is None:
            break
        if cursor in seen:
            raise RuntimeError('Repeated basket cursor; coverage is incomplete.')
        seen.add(cursor)
    items = []
    for identity in baskets:
        try:
            value = await call('local_options_preflight', dict(basket_id=identity))
            if value.get('basket_id') != identity or value.get('execution_authority') is not False:
                raise ValueError('Invalid scoped preflight response')
            items.append(value)
        except (httpx.HTTPError, ValueError):
            items.append(dict(basket_id=identity, state='UNKNOWN', execution_authority=False,
                reason_codes=['PREFLIGHT_UNAVAILABLE']))
    return dict(schema='option.all-baskets-preflight/v1', as_of=datetime.now(timezone.utc).isoformat(),
        scope='ALL_OWNED_NON_ARCHIVED_LOCAL_BASKETS', protocol='MCP_JSONRPC', atomic_snapshot=False,
        listed=len(baskets), checked=len(items), execution_authority=False,
        states=dict(Counter(item['state'] for item in items)),
        reasons=dict(Counter(code for item in items for code in item['reason_codes'])), items=items)


async def main(args):
    env = dotenv_values(args.env_file)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=150, trust_env=False) as client:
        response = await client.post('/api/login', json=dict(
            username=env['ADMIN_USERNAME'], password=env['ADMIN_PASSWORD']))
        response.raise_for_status()
        client.headers['Authorization'] = 'Bearer ' + response.json()['access_token']
        report = await collect(client)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({key: report[key] for key in ('listed', 'checked', 'states', 'reasons')}, ensure_ascii=False))
    print('Saved:', output)
    return 2 if not report['items'] or any(item['state'] != 'REVIEW_REQUIRED' for item in report['items']) else 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--env-file', default='.env')
    parser.add_argument('--output', required=True)
    raise SystemExit(asyncio.run(main(parser.parse_args())))
