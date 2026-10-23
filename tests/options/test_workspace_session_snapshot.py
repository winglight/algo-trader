"""Non-visible holdings use the same scoped calendar evidence as live windows."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
import pytest
from src.options_service.workspace_views import workspace_page


@pytest.mark.asyncio
@pytest.mark.parametrize('available', [True, False])
async def test_owned_workspace_snapshot_retains_facts_and_adds_display_only_session(monkeypatch, available):
    spec = N(legs=[])
    source = dict(spec=spec, protection=None)
    market = N(calendar=AsyncMock()) if available else N()
    service = N(proposals=N(feed='provider_native', market=market))
    monkeypatch.setattr('src.options_service.workspace_views.load_workspace', AsyncMock(return_value=source))
    read = Mock(return_value=dict(round_id='round-1', position={'matched_groups':2}))
    monkeypatch.setattr('src.options_service.workspace_views.workspace_view', read)
    calendar = AsyncMock(return_value={'calendar':'scoped-evidence'})
    monkeypatch.setattr('src.options_service.market_views._workspace_calendar', calendar)
    derive = Mock(return_value={'status':'CLOSED' if available else 'UNKNOWN', 'is_open':False if available else None, 'display_only':True})
    monkeypatch.setattr('src.options_service.market_views.workspace_market_session', derive)
    result = await workspace_page(service, 'basket-1', 'owner', 'plan-1')
    assert result['position'] == {'matched_groups':2}
    assert result['round_id'] == 'round-1'
    assert result['market_session']['is_open'] is (False if available else None)
    assert result['market_session']['display_only'] is True
    if available:
        calendar.assert_awaited_once_with(service, market, spec)
    else:
        calendar.assert_not_awaited()
    assert derive.call_args.args[1] is spec
