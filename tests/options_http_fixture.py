"""Run the existing service fixtures over loopback HTTP when explicitly selected.

Fixture jobs stay manually driven, as with ASGITransport. This verifies native
HTTP transport of the same business flow, not deployment or broker certification.
"""
import asyncio
from contextlib import asynccontextmanager, nullcontext
import os
import socket
import time

import httpx
import uvicorn


class LoopbackTransport(httpx.AsyncBaseTransport):
    def __init__(self, origin, port):
        self.origin, self.port, self.request_count = httpx.URL(origin), port, 0
        self.network = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        self.timings = []

    async def handle_async_request(self, request):
        assert request.url.scheme == self.origin.scheme and request.url.host == self.origin.host
        self.request_count += 1
        forwarded = httpx.Request(request.method,
            request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port),
            headers=request.headers, stream=request.stream, extensions=request.extensions)
        started = time.monotonic()
        try:
            return await self.network.handle_async_request(forwarded)
        finally:
            self.timings.append((request.method, request.url.path, round(time.monotonic()-started, 4)))

    async def aclose(self):
        await self.network.aclose()


@asynccontextmanager
async def options_http_client(app, base_url, **kwargs):
    if os.getenv("ATI_OPTIONS_NETWORK_TEST", "false").lower() != "true":
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url, **kwargs) as client:
            yield client
        return

    listener = socket.socket()
    server = task = transport = None
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        listener.setblocking(False)
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error",
            access_log=False, timeout_graceful_shutdown=5))
        server.capture_signals = lambda: nullcontext()
        task = asyncio.create_task(server.serve(sockets=[listener]))
        for attempt in range(500):
            if server.started:
                break
            if task.done():
                await task
                raise AssertionError("Fixture HTTP server stopped during startup")
            await asyncio.sleep(.01)
        else:
            raise AssertionError("Fixture HTTP server did not start")
        transport = LoopbackTransport(base_url, port)
        async with httpx.AsyncClient(transport=transport, base_url=base_url, **kwargs) as client:
            yield client
    finally:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=10)
            finally:
                if not task.done():
                    task.cancel()
        listener.close()
        if transport is not None:
            print(f"LOOPBACK_HTTP {httpx.URL(base_url).host}: {transport.request_count} requests")
            if os.getenv('ATI_OPTIONS_HTTP_TIMINGS') == 'true':
                print('LOOPBACK_TIMINGS', httpx.URL(base_url).host, transport.timings[-25:])
