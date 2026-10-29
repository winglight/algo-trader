from types import SimpleNamespace
import pytest
from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.parametrize('cap,signal,expected',[(1,100,1),(40,100,40),(40,25,25),(1,0,0)])
def test_explicit_order_quantity_caps_strategy_sizing_without_increasing_a_smaller_signal(cap,signal,expected):
    service=StrategySpecService(repository=SimpleNamespace())
    assert service._resolve_runtime_quantity({'runtime_override':{'quantity':cap}}, {'effectiveQuantity':signal})==expected


def test_unspecified_size_retains_the_strategy_signal_quantity():
    service=StrategySpecService(repository=SimpleNamespace())
    assert service._resolve_runtime_quantity({'runtime_override':{}},{'effectiveQuantity':100})==100
