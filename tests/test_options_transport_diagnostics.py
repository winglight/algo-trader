"""Execute the real Gateway handler, isolating auth/product admission only."""
import asyncio
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from src.server.routes import options


class Diagnostics(unittest.TestCase):
    def test_real_handler_classifies_without_retry_or_sensitive_logging(self):
        async def case(error_type, status, category, method, path):
            calls = []
            def upstream(request):
                calls.append(request)
                raise error_type('SECRET-TOKEN account=private https://secret-url/', request=request)
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                headers = {'authorization': 'Bearer SECRET-TOKEN'}
                if path.endswith('/events'):
                    headers['accept'] = 'text/event-stream'
                req = types.SimpleNamespace(method=method, headers=headers,
                    cookies={}, query_params={'account':'private'}, state=types.SimpleNamespace(),
                    body=AsyncMock(return_value=b'private payload'),
                    app=types.SimpleNamespace(state=types.SimpleNamespace(
                        options_service_resolver=types.SimpleNamespace(resolve=AsyncMock(return_value=types.SimpleNamespace(base_url='http://upstream'))),
                        options_proxy_client=client)))
                with (
                    patch.object(options, 'options_enabled', return_value=True),
                    patch.object(options, 'require_runtime_entitlement'),
                    patch('ati_shared_sdk.common.options.product_policy.requires_product', return_value=False),
                    self.assertLogs(options.LOGGER, level='WARNING') as logs,
                    self.assertRaises(HTTPException) as raised,
                ):
                    await options.proxy_options(path, req, object())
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
        with self.assertLogs(options.LOGGER, level='WARNING') as logs:
            options._log_options_transport_failure(Custom('SECRET'), 'SECRET', 'SECRET')
        self.assertIn('category=http_error method=other operation=other',' '.join(logs.output))
        self.assertNotIn('SECRET',' '.join(logs.output))

if __name__ == '__main__': unittest.main()
