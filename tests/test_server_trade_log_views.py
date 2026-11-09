from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.server.routes import trade_logs

@pytest.mark.asyncio
async def test_journal_index_omits_bodies_and_attachments(monkeypatch):
    payload = [{'id': 4, 'date': '2026-11-06', 'type': 'daily', 'trades_count': 2,
                'fact_record': 'full journal body', 'associated_trades': [{'large': 'details'}],
                'attachment': {'bytes': 'file-content'}}]
    client = SimpleNamespace(list_trade_logs=AsyncMock(return_value=payload))
    monkeypatch.setattr(trade_logs, '_get_orders_client', lambda _: client)
    monkeypatch.setattr(trade_logs, '_extract_identity_headers', lambda *_: {'X-User-Id': '7'})
    args = dict(request=SimpleNamespace(), start=None, end=None, user_id=None, account_id=None, user=object())
    index = await trade_logs.list_trade_logs(**args, view='index')
    assert index == [{'id': 4, 'date': '2026-11-06', 'type': 'daily', 'trades_count': 2}]
    assert await trade_logs.list_trade_logs(**args, view='full') is payload
    assert client.list_trade_logs.await_args.kwargs['headers'] == {'X-User-Id': '7'}
