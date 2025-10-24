from __future__ import annotations

from typing import Mapping, Sequence

import pytest

from src.ai_model_ops import schemas
from src.ai.trend_probability.data.feature_extractor import FeatureExtractor


def _news_override() -> Mapping[int, Sequence[Mapping[str, object]]]:
    return {
        1700003600: (
            {
                "sentiment": 0.8,
                "confidence": 0.9,
                "tag": "earnings",
                "model_version": "news-alpha",
            },
            {
                "sentiment": -0.2,
                "confidence": 0.4,
                "tag": "macro",
                "model_version": "news-alpha",
            },
        ),
        1700007200: (
            {
                "sentiment": -0.6,
                "confidence": 0.7,
                "tag": "regulation",
                "model_version": "news-beta",
            },
        ),
    }


def _sample_records() -> list[dict[str, object]]:
    return [
        {"timestamp": 1700000000, "open": 100, "high": 105, "low": 95, "close": 102, "volume": 50},
        {"timestamp": 1700003600, "open": 102, "high": 112, "low": 98, "close": 110, "volume": 55},
        {"timestamp": 1700007200, "open": 110, "high": 114, "low": 107, "close": 108, "volume": 60},
    ]


def test_feature_extractor_applies_early_fusion_weights() -> None:
    extractor = FeatureExtractor(sequence_length=3)
    fusion = schemas.FusionConfig(
        enable_news_features=True,
        strategy=schemas.FusionStrategy.EARLY,
        news_weight=0.5,
        confidence_threshold=0.5,
        news_model_version="news-alpha",
    )

    features = extractor.transform(
        _sample_records(),
        symbol="BTC-USDT",
        interval="1h",
        fusion=fusion,
        news_signals=_news_override(),
    )

    assert features[-2]["news_signal"] == "earnings"
    assert features[-2]["news_confidence"] == pytest.approx(0.9)
    assert features[-2]["news_sentiment"] == pytest.approx(0.8)
    # Early fusion applies the base news weight directly.
    expected_return = ((110 - 102) / 102)
    fused_return = expected_return * 0.5 + 0.8 * 0.5
    assert features[-2]["return_rate"] == pytest.approx(fused_return)
    assert features[-2]["news_weight_applied"] == pytest.approx(0.5)


def test_feature_extractor_mid_fusion_scales_with_confidence() -> None:
    extractor = FeatureExtractor(sequence_length=3)
    fusion = schemas.FusionConfig(
        enable_news_features=True,
        strategy=schemas.FusionStrategy.MID,
        news_weight=0.8,
        confidence_threshold=0.5,
    )

    features = extractor.transform(
        _sample_records(),
        symbol="BTC-USDT",
        interval="1h",
        fusion=fusion,
        news_signals=_news_override(),
    )

    # Mid fusion scales the weight by the aggregated confidence (~0.9) and clamps to 1.0.
    applied_weight = features[-2]["news_weight_applied"]
    assert applied_weight == pytest.approx(min(1.0, 0.8 * features[-2]["news_confidence"]))


def test_feature_extractor_late_fusion_retains_raw_returns() -> None:
    extractor = FeatureExtractor(sequence_length=3)
    fusion = schemas.FusionConfig(
        enable_news_features=True,
        strategy=schemas.FusionStrategy.LATE,
        news_weight=0.9,
        confidence_threshold=0.5,
    )

    features = extractor.transform(
        _sample_records(),
        symbol="BTC-USDT",
        interval="1h",
        fusion=fusion,
        news_signals=_news_override(),
    )

    expected_return = ((110 - 102) / 102)
    assert features[-2]["return_rate"] == pytest.approx(expected_return)
    assert features[-2]["news_weight_applied"] == pytest.approx(0.0)
