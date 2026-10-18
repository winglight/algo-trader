"""Exercise actual SSE disconnect cancellation, not a single asyncio cancellation."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from starlette.responses import StreamingResponse

from src.options_service.market_views import quote_events
from tests.options.test_market_events_no_polling import fixture, until


@pytest.mark.asyncio
async def test_asgi_disconnect_closes_both_workspace_sources_under_level_cancellation():
    spec, service, market, bindings, signals, quotes, underlying = fixture()
    disconnected = asyncio.Queue()

    async def receive():
        return await disconnected.get()

    async def send(message):
        pass

    with patch('src.options_service.market_views.native_bindings', AsyncMock(return_value=bindings)), \
         patch('src.options_service.market_views.load_workspace', AsyncMock(return_value={})):
        source = quote_events(service, spec.basket_id, 'alice', 'plan', spec, market,
            datetime.now(timezone.utc) + timedelta(minutes=1))
        response = StreamingResponse(source, media_type='text/event-stream')
        serving = asyncio.create_task(response(dict(type='http', asgi=dict(version='3.0', spec_version='2.0')),
            receive, send))
        try:
            await until(lambda: signals.reads == quotes.reads == underlying.reads == 1)
            await disconnected.put(dict(type='http.disconnect'))
            await asyncio.wait_for(serving, 2)
            assert quotes.closed, 'SSE disconnect skipped option stream cleanup under AnyIO cancellation'
            assert underlying.closed, 'SSE disconnect skipped underlying stream cleanup under AnyIO cancellation'
        finally:
            # Isolated fixtures contain no Broker leases; explicit cleanup avoids
            # leaking test tasks even when demonstrating the regression.
            if not serving.done():
                serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
            await source.aclose()
            await quotes.aclose()
            await underlying.aclose()
