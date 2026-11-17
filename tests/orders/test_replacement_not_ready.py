"""A not-ready native replacement is a domain conflict, not a receipt/HTTP 500."""
from types import SimpleNamespace as N
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_terminal import require_open_reprice


def test_missing_opening_price_is_typed_retryable_resource_conflict():
    with pytest.raises(OptionDomainError) as caught:
        require_open_reprice(N(purpose='OPEN_REPLACE'),None)
    assert caught.value.code=='REPLACEMENT_NOT_READY' and caught.value.status==409


@pytest.mark.parametrize('purpose,instruction',[('OPEN_REPLACE',{'request_payload':'original retained instruction'}),('FLATTEN',None),('REPLACE',None)])
def test_proven_instruction_and_existing_exit_flows_retain_their_own_validation(purpose,instruction):
    require_open_reprice(N(purpose=purpose),instruction)
