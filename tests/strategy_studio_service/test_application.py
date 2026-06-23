from src.strategy_studio_service.application import _effective_coded_signal_execution_mode
from src.strategy_studio_service.config import StrategyStudioServiceSettings


def test_worker_mode_enables_coded_signal_execution_inside_worker_container() -> None:
    settings = StrategyStudioServiceSettings(coded_signal_execution_mode="disabled")

    assert _effective_coded_signal_execution_mode(settings, worker_mode=True) == "in_process"


def test_main_service_keeps_coded_signal_execution_disabled() -> None:
    settings = StrategyStudioServiceSettings(coded_signal_execution_mode="disabled")

    assert _effective_coded_signal_execution_mode(settings, worker_mode=False) == "disabled"
