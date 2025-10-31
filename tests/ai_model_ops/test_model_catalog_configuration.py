"""Tests covering model catalog configuration parsing."""

from __future__ import annotations

import json

from src.ai_model_ops import dependencies


def test_parse_model_catalog_configuration_supports_extended_fields():
    config = {
        "families": [
            {
                "key": "timeseries",
                "label": "Time Series",
                "default_converter": "ohlcv_standard",
                "converters": ["ohlcv_standard", "ohlcv_enriched"],
            }
        ],
        "converters": [
            {
                "key": "ohlcv_standard",
                "label": "OHLCV",
                "supported_granularities": ["1h"],
            }
        ],
        "models": [
            {
                "model_key": "trend_probability",
                "display_name": "Trend Probability",
                "family": "timeseries",
                "required_granularity": "1h",
                "status": "deprecated",
                "documentation": "https://example.com/trend",
                "capabilities": ["explainable"],
                "compatibility": {
                    "timeframes": ["1h"],
                    "min_sequence_length": 256,
                },
            }
        ],
    }

    parsed = dependencies._parse_model_catalog_configuration(
        config,
        default_granularity="1h",
        default_registry_name="trend_probability",
    )

    assert parsed.models
    entry = parsed.models[0]
    assert entry.key == "trend_probability"
    assert entry.status == "deprecated"
    assert entry.supported is False
    assert entry.documentation_url == "https://example.com/trend"
    assert entry.compatibility.timeframes == ("1h",)
    assert parsed.families[0].default_converter == "ohlcv_standard"
    assert parsed.converters[0].supported_granularities == ("1h",)


def test_ai_model_ops_settings_exposes_supported_families(monkeypatch):
    catalog_config = {
        "families": [
            {"key": "timeseries", "label": "Time Series"},
            {"key": "legacy", "label": "Legacy"},
        ],
        "models": [
            {
                "model_key": "trend_probability",
                "family": "timeseries",
                "granularity": "1h",
                "status": "production",
            },
            {
                "model_key": "legacy_model",
                "family": "legacy",
                "granularity": "1h",
                "status": "deprecated",
            },
        ],
    }

    monkeypatch.setenv("AI_MODEL_OPS_MODEL_CATALOG", json.dumps(catalog_config))

    settings = dependencies._build_settings()

    assert settings.catalog_models
    assert settings.supported_model_families == ("timeseries",)
    assert settings.model_families_map["timeseries"].label == "Time Series"
    assert "legacy" not in settings.supported_model_families

    monkeypatch.delenv("AI_MODEL_OPS_MODEL_CATALOG", raising=False)
