#!/usr/bin/env python3
"""MCP stdio transport for the authenticated loopback Local Options Gateway.

Run in the existing backend container. Local login credentials are read in the
container and never returned as tool results or stored in Codex configuration.
Transport failures are never retried as financial commands.
"""
import asyncio
import json
import sys

import httpx
from dotenv import dotenv_values
import broker_tools


async def serve():
    env = dotenv_values('.env')
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8000', timeout=125, trust_env=False) as client:
        async def login():
            response = await client.post('/api/login', json=dict(
                username=env['ADMIN_USERNAME'], password=env['ADMIN_PASSWORD']))
            response.raise_for_status()
            client.headers['Authorization'] = 'Bearer ' + response.json()['access_token']
        await login()
        while True:
            line = await asyncio.to_thread(sys.stdin.buffer.readline, 1024*1024+1)
            if not line:
                return
            identity = None
            try:
                if len(line) > 1024*1024:
                    raise ValueError('oversize')
                payload = json.loads(line)
                identity = payload.get('id') if isinstance(payload, dict) else None
                if isinstance(payload, dict) and payload.get('method') == 'tools/call' and (payload.get('params') or {}).get('name') in broker_tools.BY_NAME:
                    params = payload['params']
                    result = dict(jsonrpc='2.0', id=identity,
                        result=await broker_tools.call(client, params['name'], params.get('arguments', {})))
                    print(json.dumps(result, ensure_ascii=False), flush=True)
                    continue
                response = await client.post('/options-api/v1/mcp', json=payload)
                # HTTP 401 is prior to command dispatch. Refresh only this case;
                # timeouts, 5xx and business refusals keep the original outcome.
                if response.status_code == 401:
                    await login()
                    response = await client.post('/options-api/v1/mcp', json=payload)
                response.raise_for_status()
                if not response.content:
                    continue
                result = response.json()
                if isinstance(payload, dict) and payload.get('method') == 'tools/list' and 'result' in result:
                    result['result']['tools'].extend(broker_tools.TOOLS)
            except Exception:
                if identity is None:
                    continue
                result = dict(jsonrpc='2.0', id=identity, error=dict(code=-32000,
                    message='Local MCP transport unavailable; read durable state before retrying the same command key.'))
            print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    try:
        asyncio.run(serve())
    except Exception:
        print('Local Options MCP could not authenticate to the existing loopback Gateway.', file=sys.stderr)
        raise SystemExit(1)
