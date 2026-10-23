import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest
from src.orders.options_paper_fees import apply_paper_fee, MODEL_REF


@pytest.mark.parametrize('broker,environment,adapter,bust,existing,expected', [
    ('ALPACA','PAPER','alpaca_paper',False,None,True),
    ('ALPACA','LIVE','alpaca_paper',False,None,False),
    ('IBKR','PAPER','ibkr_paper',False,None,False),
    ('ALPACA','PAPER','other',False,None,False),
    ('ALPACA','PAPER','alpaca_paper',True,None,False),
    ('ALPACA','PAPER','alpaca_paper',False,{'revision':2},False),
])
def test_policy_is_explicit_scoped_idempotent_and_does_not_replace_fees(broker,environment,adapter,bust,existing,expected):
    async def run():
        repo=N(record_fee_in_transaction=AsyncMock())
        target=N(broker=broker,environment=environment,account_id='paper-account')
        fill=N(source=broker,is_bust=bust,fill_id='fill',effective_at='2026-10-22T14:00:00Z')
        with patch('src.orders.options_paper_fees.row',AsyncMock(return_value=existing)), patch('src.orders.options_paper_fees.account_key',return_value='key'):
            assert await apply_paper_fee(repo,object(),target,{},fill,adapter_id=adapter) is expected
        assert repo.record_fee_in_transaction.await_count==int(expected)
        if expected:
            args=repo.record_fee_in_transaction.call_args.kwargs
            assert args['fee'].fee_cash=='0' and args['fee'].status=='FINAL'
            assert args['raw_ref']==MODEL_REF
    asyncio.run(run())
