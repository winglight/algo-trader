"""Original comparison time must not grant longer execution quote validity."""
from datetime import datetime,timedelta,timezone
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from src.options_service.proposals import check_quote_proposal_window


def test_original_quote_comparison_can_be_selected_after_three_seconds():
    start=datetime(2026,10,13,13,30,tzinfo=timezone.utc)
    proposal={'valuation_at':utc_string(start),'target_at':None,
        'market_evidence':{'expires_at':utc_string(start+timedelta(seconds=3))}}
    retained=proposal['market_evidence'].copy()
    check_quote_proposal_window(proposal,start+timedelta(seconds=10))
    with pytest.raises(OptionDomainError,match='generate another proposal'):
        check_quote_proposal_window(proposal,start+timedelta(seconds=60))
    assert proposal['market_evidence']==retained
