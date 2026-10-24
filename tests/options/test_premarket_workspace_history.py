"""An empty preopen option tape must still return native stock ETH bars."""
from datetime import datetime, date, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk.options import BrokerOptionBinding
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service import market_views as module


@pytest.mark.asyncio
@pytest.mark.parametrize('day,start_utc,end_utc',[
    ('2026-10-23','2026-10-23T08:00:00Z','2026-10-23T12:10:00Z'),
    ('2026-11-06','2026-11-06T09:00:00Z','2026-11-06T13:10:00Z')])
@pytest.mark.parametrize('option_denied',[None,'OPTION_RESOURCE_DENIED','BROKER_OPTIONS_TRANSPORT_UNAVAILABLE'])
async def test_history_date_includes_premarket_and_respects_new_york_dst(monkeypatch,day,start_utc,end_utc,option_denied):
    spec=OptionExecutionSpec.model_validate(json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec'])
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return datetime.fromisoformat(end_utc.replace('Z','+00:00')).astimezone(tz or timezone.utc)
    monkeypatch.setattr(module,'datetime',Clock)
    bindings=tuple(BrokerOptionBinding('test','1',spec.execution_target.environment.lower(),spec.execution_target.account_id,
        b.contract_id,b.provider_contract_id,b.local_symbol,b.exchange,b.qualified_at,b.metadata_hash) for b in spec.bindings)
    page=N(bars=[],next_cursor=None,complete=True,coverage='UNAVAILABLE',source='native',observed_at=end_utc)
    stock={'bars':[{'time':end_utc,'close':'601'}]}
    market=N(capabilities=AsyncMock(return_value=dict(history_feeds=['OPRA'],default_history_feed='OPRA')),
        history=AsyncMock(return_value=page),underlying_history=AsyncMock(return_value=N(model_dump=lambda **_:stock)))
    service=N(guard=N(guard=AsyncMock()))
    if option_denied:market.history.side_effect=OptionDomainError(option_denied,'Native option history unavailable')
    monkeypatch.setattr(module,'frozen_market',AsyncMock(return_value=(spec,market)))
    monkeypatch.setattr(module,'native_bindings',AsyncMock(return_value=bindings))
    result=await module.history_page(service,'basket','owner',module.ChartHistoryQuery(plan_id='plan',history_date=date.fromisoformat(day)))
    request=market.underlying_history.call_args.args[0]
    assert (request.time_from,request.time_to)==(start_utc,end_utc)
    assert result['underlying']==stock and result['bars']==[]
    assert result['display_only'] is True
    assert (result['option_error'] is not None)==bool(option_denied)
    if option_denied:assert result['acquisition_complete'] is False
