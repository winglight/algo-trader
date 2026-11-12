from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.market_data import history_cache


@pytest.mark.asyncio
async def test_identical_evidence_is_parsed_once_corrections_and_caller_mutation_are_safe(monkeypatch):
    rows = [json.dumps({'timestamp': f'2026-11-12T12:0{i}:00+00:00',
        'open': 100, 'high': 102, 'low': 99, 'close': 101, 'volume': 5}).encode() for i in range(3)]
    native = history_cache.deserialize_message
    decoded = []
    def decode(payload):
        decoded.append(payload)
        return native(payload)
    monkeypatch.setattr(history_cache, 'deserialize_message', decode)
    redis = SimpleNamespace(lrange=AsyncMock(side_effect=lambda *args: list(rows)))
    cache = history_cache.RedisHistoryBarCache(SimpleNamespace(get_client=AsyncMock(return_value=redis)))
    first = await cache.read_bars(symbol='MNQ', timeframe='1m')
    first[0]['close'] = 999
    second = await cache.read_bars(symbol='MNQ', timeframe='1m')
    assert len(decoded) == 3 and second[0]['close'] == 101
    corrected = json.loads(rows[1]); corrected['close'] = 100.5
    rows[1] = json.dumps(corrected).encode()
    result = await cache.read_bars(symbol='MNQ', timeframe='1m',
        start=datetime(2026, 11, 12, 12, 1, tzinfo=timezone.utc))
    assert len(decoded) == 4 and len(result) == 2 and result[0]['close'] == 100.5
    assert redis.lrange.await_count == 3  # Fresh Redis evidence is always read.
    rows.reverse()
    result = await cache.read_bars(symbol='MNQ', timeframe='1m')
    assert len(decoded) == 4 and result == sorted(result, key=lambda row: row['timestamp'])


@pytest.mark.asyncio
async def test_symbol_fallback_is_not_reused_across_instruments():
    raw = json.dumps({'timestamp': '2026-11-12T12:00:00Z', 'open': 1, 'high': 2,
                      'low': 0, 'close': 1, 'volume': 1}).encode()
    client = SimpleNamespace(lrange=AsyncMock(return_value=[raw]))
    cache = history_cache.RedisHistoryBarCache(SimpleNamespace(get_client=AsyncMock(return_value=client)))
    assert (await cache.read_bars(symbol='MNQ', timeframe='1m'))[0]['symbol'] == 'MNQ'
    assert (await cache.read_bars(symbol='MES', timeframe='1m'))[0]['symbol'] == 'MES'


@pytest.mark.parametrize('value', ['2026-11-12T12:00:00Z', '2026-11-12T20:00:00+08:00',
    '2026-11-12T12:00:00.000001+00:00', '2026-11-12T12:00:00', 'invalid', '', None, {}, []])
def test_formula_clock_cache_preserves_normalization_and_missing_values(value):
    from ati_shared_sdk.common.workflow_runtime.computation_executor import _timestamp_to_iso
    expected = None
    if isinstance(value, str) and value and value != 'invalid':
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        expected = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    assert _timestamp_to_iso(value) == expected
    assert _timestamp_to_iso(value) == expected
