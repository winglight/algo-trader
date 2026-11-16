"""Execute the real Gateway handler, isolating auth/product admission only."""
import ast
import asyncio
import logging
import pathlib
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch
import httpx
from fastapi import HTTPException

PATH = pathlib.Path(__file__).parents[1] / 'src/server/routes/options.py'

class Diagnostics(unittest.TestCase):
    def handler(self):
        tree = ast.parse(PATH.read_text())
        nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in {'proxy_options', '_log_options_transport_failure'}]
        for n in nodes:
            n.decorator_list = []
        scope = dict(httpx=httpx, LOGGER=logging.getLogger('test.options'), HTTPException=HTTPException,
                     Request=object, Depends=lambda _: None, get_current_user=None,
                     options_enabled=lambda: True, require_runtime_entitlement=lambda *a, **k: None,
                     time=__import__('time'))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PATH), 'exec'), scope)
        return scope

    def test_real_handler_classifies_without_retry_or_sensitive_logging(self):
        async def case(error_type, status, category, method, path):
            calls = []
            def upstream(request):
                calls.append(request)
                raise error_type('SECRET-TOKEN account=private https://secret-url/', request=request)
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                req = types.SimpleNamespace(method=method, headers={'authorization':'Bearer SECRET-TOKEN'},
                    cookies={}, query_params={'account':'private'}, state=types.SimpleNamespace(),
                    body=AsyncMock(return_value=b'private payload'),
                    app=types.SimpleNamespace(state=types.SimpleNamespace(
                        options_service_resolver=types.SimpleNamespace(resolve=AsyncMock(return_value=types.SimpleNamespace(base_url='http://upstream'))),
                        options_proxy_client=client)))
                policy=types.ModuleType('ati_shared_sdk.common.options.product_policy')
                policy.requires_product=lambda *a: False
                with patch.dict(sys.modules, {'ati_shared_sdk.common.options.product_policy':policy}):
                    with self.assertLogs('test.options', level='WARNING') as logs:
                        with self.assertRaises(HTTPException) as raised:
                            await self.handler()['proxy_options'](path,req,object())
                self.assertEqual(raised.exception.status_code,status)
                self.assertEqual(raised.exception.detail['code'],'OPTIONS_REQUEST_TIMEOUT' if status==504 else 'OPTIONS_UNAVAILABLE')
                self.assertEqual(len(calls),1)
                message=' '.join(logs.output)
                self.assertIn('category='+category,message)
                self.assertNotIn('SECRET',message); self.assertNotIn('private',message); self.assertNotIn('secret-url',message)
                self.assertEqual(logs.records[0].exc_info,None)
                if path.startswith('baskets/'):
                    self.assertIn('operation=other',message)
        for kind,status,cat in [(httpx.ConnectError,503,'connect_error'),(httpx.ReadError,503,'read_error'),(httpx.RemoteProtocolError,503,'remote_protocol_error'),(httpx.ReadTimeout,504,'read_timeout'),(httpx.ConnectTimeout,504,'connect_timeout'),(httpx.PoolTimeout,504,'pool_timeout'),(httpx.WriteTimeout,504,'write_timeout')]:
            for method,path in [('GET','research/fixed-quotes'),('GET','direct/order-list/events'),('POST','baskets/private/commands')]:
                with self.subTest(kind=kind.__name__,method=method,path=path):
                    asyncio.run(case(kind,status,cat,method,path))

    def test_unknown_class_and_arbitrary_labels_are_not_logged(self):
        Custom=type('SECRET_CLASS',(httpx.HTTPError,),{})
        with self.assertLogs('test.options',level='WARNING') as logs:
            self.handler()['_log_options_transport_failure'](Custom('SECRET'),'SECRET','SECRET')
        self.assertIn('category=http_error method=other operation=other',' '.join(logs.output))
        self.assertNotIn('SECRET',' '.join(logs.output))

if __name__ == '__main__': unittest.main()
