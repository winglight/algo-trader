"""Saving the original Paper draft uses broker metadata, not approval labels."""
from types import SimpleNamespace as Row
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.preferences import single_contract_tick


def test_implemented_tick_can_build_the_paper_draft_without_certification():
    shape=Row(structure='LONG_CALL',max_legs=1,native_combo=False,
        capability=Row(status='IMPLEMENTED'),net_tick='0.01')
    caps=Row(shapes=[shape])
    assert single_contract_tick(caps,{'right':'C'},Row(environment='PAPER'))=='0.01'
    shape.net_tick=None
    with pytest.raises(OptionDomainError,match='price tick metadata'):
        single_contract_tick(caps,{'right':'C'},Row(environment='PAPER'))
