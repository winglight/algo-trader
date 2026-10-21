#!/usr/bin/env python3
"""Verify the real stdio MCP transport with discovery and read-only calls."""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.local_mcp import TOOL_BY_NAME


async def verify(output):
    process = await asyncio.create_subprocess_exec(sys.executable, 'scripts/mcp/options_stdio.py',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=2*1024*1024)
    sequence = 0
    async def rpc(method, params):
        nonlocal sequence
        sequence += 1
        process.stdin.write((json.dumps(dict(jsonrpc='2.0',id=sequence,method=method,params=params))+'\n').encode())
        await process.stdin.drain()
        raw = await asyncio.wait_for(process.stdout.readline(), 150)
        value = json.loads(raw)
        if value.get('id') != sequence or 'error' in value:
            raise RuntimeError('Local MCP protocol refusal: '+str(params.get('name',method))+
                ' code='+str((value.get('error') or {}).get('code')))
        return value['result']
    try:
        init = await rpc('initialize',dict(protocolVersion='2025-03-26',capabilities={},
            clientInfo=dict(name='ati-local-mcp-verifier',version='1')))
        catalog = await rpc('tools/list',{})
        assert {item['name'] for item in catalog['tools']} == set(TOOL_BY_NAME)
        report = dict(schema='option.local-mcp-verification/v1', as_of=datetime.now(timezone.utc).isoformat(),
            protocol='MCP_STDIO',server=init['serverInfo'],tool_count=len(catalog['tools']),
            catalog_hash=digest(catalog),mutations_performed=False,calls=[])
        for name, arguments in [('local_options_context',{}),('local_options_baskets',{'limit':100}),
                ('local_options_cloud_selections',{'limit':20}),('local_options_limits',{})]:
            assert TOOL_BY_NAME[name].method == 'GET'
            result = await rpc('tools/call',dict(name=name,arguments=arguments))
            body = result['structuredContent']
            case = dict(tool=name,ok=body.get('ok'),http_status=body.get('http_status'))
            data = body.get('data',{})
            if name.endswith('_context') and body.get('ok'):
                target = data['execution_target']
                case.update(context={key:target[key] for key in ('broker','environment','expected_generation')})
            elif 'items' in data:
                case.update(count=len(data['items']),more=data.get('next_cursor') is not None)
            else:
                case['error_code'] = (data.get('error') or {}).get('code')
            report['calls'].append(case)
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False))
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(),5)
        except TimeoutError:
            process.kill()
            await process.wait()


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    asyncio.run(verify(parser.parse_args().output))
