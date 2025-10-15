from pathlib import Path

import pytest

from src.optimizer_service.generation import (
    StrategyGenerationRequest,
    StrategyGenerator,
)


def test_dom_strategy_generation(tmp_path: Path) -> None:
    generator = StrategyGenerator(tmp_path, package="custom.strategies")
    request = StrategyGenerationRequest(template="dom", class_name="SampleDomStrategy", symbol="ES")
    result = generator.generate(request)

    assert result.file_path.exists()
    code = result.file_path.read_text(encoding="utf-8")
    assert "class SampleDomStrategy" in code
    assert "DomStrategy" in code
    assert result.module == "custom.strategies.sample_dom_strategy"
    assert result.compliant is True
    assert result.diagnostics == ()
    assert result.diagnostics == ()
    assert result.diagnostics == ()

    with pytest.raises(FileExistsError):
        generator.generate(request)

    overwrite_request = StrategyGenerationRequest(
        template="dom",
        class_name="SampleDomStrategy",
        symbol="ES",
        overwrite=True,
    )
    overwrite_result = generator.generate(overwrite_request)
    assert overwrite_result.file_path == result.file_path
    assert overwrite_result.compliant is True


def test_candle_strategy_generation(tmp_path: Path) -> None:
    generator = StrategyGenerator(tmp_path, package="pkg.strategies")
    request = StrategyGenerationRequest(template="candle", strategy_type="mean_reversion", symbol="CL")
    result = generator.generate(request)

    assert result.file_path.exists()
    code = result.file_path.read_text(encoding="utf-8")
    assert "class MeanReversion" in code
    assert "CandleSubscriptionStrategy" in code
    assert result.module.startswith("pkg.strategies")
    assert result.compliant is True
