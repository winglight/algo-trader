from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import _adapt_public_template_seed_config


def _future_template() -> StrategyConfigModel:
    return StrategyConfigModel(
        strategy_type="src.strategies.sample.SampleStrategy",
        title="Sample futures strategy",
        enabled=False,
        parameters={"symbol": "MNQ", "sec_type": "FUT"},
        file_path="/app/src/strategies/sample.py",
        primary_symbol="MNQ",
    )


def _manifest(
    *,
    environment: str,
    asset_classes: list[str],
    default_asset_class: str | None = None,
    symbol_examples: dict[str, list[str]] | None = None,
) -> dict[str, object]:
    return {
        "adapter_id": "test_adapter",
        "capabilities": {
            "environment": environment,
            "asset_classes": asset_classes,
            "default_asset_class": default_asset_class,
            "symbol_examples": symbol_examples or {},
        },
    }


def test_simulated_adapter_keeps_public_template_symbol() -> None:
    config = _future_template()

    adapted = _adapt_public_template_seed_config(
        config,
        instance=SimpleNamespace(),
        broker_manifest=_manifest(
            environment="SIMULATED",
            asset_classes=["STK"],
            default_asset_class="STK",
            symbol_examples={"STK": ["AAPL"]},
        ),
    )

    assert adapted == config
    assert adapted.primary_symbol == "MNQ"


def test_ib_adapter_keeps_supported_future_symbol() -> None:
    config = _future_template()

    adapted = _adapt_public_template_seed_config(
        config,
        instance=SimpleNamespace(),
        broker_manifest=_manifest(
            environment="PAPER",
            asset_classes=["STK", "FUT"],
            default_asset_class="FUT",
            symbol_examples={"FUT": ["MNQ"], "STK": ["AAPL"]},
        ),
    )

    assert adapted == config
    assert adapted.parameters["symbol"] == "MNQ"


def test_ib_adapter_keeps_supported_legacy_crypto_symbol() -> None:
    config = _future_template().model_copy(
        update={
            "parameters": {"symbol": "BTCUSDT", "sec_type": "CRYPTO"},
            "primary_symbol": "BTCUSDT",
        }
    )

    adapted = _adapt_public_template_seed_config(
        config,
        instance=SimpleNamespace(),
        broker_manifest=_manifest(
            environment="PAPER",
            asset_classes=["STK", "FUT", "CRYPTO"],
            default_asset_class="FUT",
            symbol_examples={
                "FUT": ["MNQ"],
                "STK": ["AAPL"],
                "CRYPTO": ["BTCUSD"],
            },
        ),
    )

    assert adapted == config
    assert adapted.parameters["symbol"] == "BTCUSDT"


def test_stock_only_adapter_replaces_future_with_configured_stock_symbol() -> None:
    config = _future_template()
    configured_symbols = ["AAPL", "TSLA", "NVDA"]

    adapted = _adapt_public_template_seed_config(
        config,
        instance=SimpleNamespace(),
        broker_manifest=_manifest(
            environment="PAPER",
            asset_classes=["STK", "ETF"],
            default_asset_class="STK",
            symbol_examples={"STK": configured_symbols, "ETF": ["SPY"]},
        ),
    )

    assert adapted.primary_symbol in configured_symbols
    assert adapted.parameters["symbol"] == adapted.primary_symbol
    assert adapted.parameters["sec_type"] == "STK"


def test_adapter_without_configured_replacement_fails_explicitly() -> None:
    with pytest.raises(ValueError, match="provides no configured replacement symbols"):
        _adapt_public_template_seed_config(
            _future_template(),
            instance=SimpleNamespace(),
            broker_manifest=_manifest(
                environment="PAPER",
                asset_classes=["STK"],
                default_asset_class="STK",
            ),
        )
