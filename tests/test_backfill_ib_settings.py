"""Backfill is a Runner consumer; native credentials and sessions stay in Runner."""
import json
import shlex
import sys
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock
import httpx
import pytest
from scripts.data import run_backfill


def args(monkeypatch, tmp_path, *extra):
    monkeypatch.setattr(sys, 'argv', ['run_backfill', '--runner', '--runner-url', 'http://runner.test',
        '--symbol', 'CUSTOM', '--timeframe', 'bar_1m', '--start', '2026-10-15T13:30:00Z',
        '--end', '2026-10-15T13:31:00Z', '--output-dir', str(tmp_path), '--skip-catalog-refresh',
        '--request-pause', '0', '--chunk-delay', '0', '--history-retry-attempts', '1', '--retry-attempts', '1', '--history-retry-delay', '0', *extra])
    return run_backfill._argument_parser().parse_args()


def test_backfill_neutral_flags_and_legacy_contract_aliases_roundtrip(monkeypatch, tmp_path):
    parsed = args(monkeypatch, tmp_path, '--ib-sec-type', 'STK', '--expiry', '20261016')
    assert parsed.sec_type == 'STK' and parsed.expiry == '20261016'
    command = run_backfill._build_retry_command(parsed,
        run_backfill.parse_timestamp(parsed.start), run_backfill.parse_timestamp(parsed.end))
    assert '--runner-url http://runner.test' in command and '--ib-' not in command
    monkeypatch.setattr(sys, 'argv', shlex.split(command)[1:])
    replay = run_backfill._argument_parser().parse_args()
    assert replay.runner_url == parsed.runner_url and replay.sec_type == parsed.sec_type
    assert replay.expiry == parsed.expiry and replay.contract_details_timeout == parsed.contract_details_timeout


@pytest.mark.asyncio
async def test_complete_backfill_uses_only_runner_reads_and_closes_its_http_client(monkeypatch, tmp_path):
    parsed = args(monkeypatch, tmp_path)
    selected = run_backfill._runner_client(parsed)
    paths = []
    start = run_backfill.parse_timestamp(parsed.start)
    def handler(request):
        paths.append(request.url.path)
        if request.url.path == '/broker/connection':
            return httpx.Response(200, json={'connected': True})
        if request.url.path == '/broker/contracts/details':
            wire = json.loads(request.content)
            return httpx.Response(200, json=[{'contract': {**wire, 'nativeBinding': {'provider': 'third-provider'}}}])
        if request.url.path == '/broker/market/historical-bars':
            wire = json.loads(request.content)
            assert wire['contract']['nativeBinding'] == {'provider': 'third-provider'}
            return httpx.Response(200, json=[dict(time=(start+timedelta(minutes=i)).isoformat(),
                open=1, high=2, low=.5, close=1.5, volume=10, wap=1.2, count=3) for i in range(2)])
        pytest.fail('Unexpected Runner lifecycle/native endpoint: '+request.url.path)
    transport = httpx.AsyncClient(base_url='http://runner.test', transport=httpx.MockTransport(handler))
    selected._client, selected._base_url = transport, 'http://runner.test'
    monkeypatch.setattr(run_backfill, '_runner_client', lambda supplied: selected)
    storage = type('Storage', (), {'cache_bars': AsyncMock(return_value=tmp_path/'result.parquet')})()
    monkeypatch.setattr(run_backfill, 'HistoricalDataProvider', lambda **kw: storage)
    assert await run_backfill.run_backfill(parsed, start, run_backfill.parse_timestamp(parsed.end), timedelta(minutes=1))
    assert paths == ['/broker/connection', '/broker/contracts/details', '/broker/market/historical-bars']
    assert transport.is_closed
    stored = storage.cache_bars.call_args.args[1]
    assert len(stored) == 2 and stored[0]['close'] == 1.5


@pytest.mark.asyncio
async def test_runner_unavailable_still_closes_only_consumer_http_client(monkeypatch, tmp_path):
    from ati_shared_sdk.common.broker.errors import BrokerError
    parsed = args(monkeypatch, tmp_path)
    selected = run_backfill._runner_client(parsed)
    paths = []
    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(503, json={'detail': {'message': 'runner unavailable'}})
    transport = httpx.AsyncClient(base_url='http://runner.test', transport=httpx.MockTransport(handler))
    selected._client, selected._base_url = transport, 'http://runner.test'
    monkeypatch.setattr(run_backfill, '_runner_client', lambda supplied: selected)
    with pytest.raises(BrokerError):
        await run_backfill.run_backfill(parsed, run_backfill.parse_timestamp(parsed.start),
            run_backfill.parse_timestamp(parsed.end), timedelta(minutes=1))
    assert paths == ['/broker/connection'] and transport.is_closed
