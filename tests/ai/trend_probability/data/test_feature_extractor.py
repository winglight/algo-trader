import math
from datetime import datetime, timezone

import numpy as np
import pytest

from src.ai.trend_probability.data.feature_extractor import (
    FeatureExtractor,
    LOBEncodedDataset,
    PatchDataset,
    TFTFeatureSet,
)
from src.ai_model_ops import schemas


@pytest.fixture
def sample_records() -> list[dict[str, object]]:
    base_ts = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
    records: list[dict[str, object]] = []
    for idx in range(10):
        records.append(
            {
                "timestamp": base_ts + idx * 60,
                "open": 100.0 + idx,
                "high": 101.0 + idx,
                "low": 99.0 + idx,
                "close": 100.5 + idx,
                "volume": 1000 + idx * 10,
            }
        )
    return records


@pytest.fixture
def feature_extractor() -> FeatureExtractor:
    return FeatureExtractor(
        sequence_length=5,
        fusion_defaults=schemas.FusionConfig(enable_news_features=False),
    )


def test_transform_table_mode_produces_expected_fields(feature_extractor: FeatureExtractor, sample_records: list[dict[str, object]]):
    output = feature_extractor.transform(
        sample_records,
        symbol="BTC",
        interval="1m",
    )

    assert len(output) == feature_extractor.sequence_length

    row = output[-1]
    assert "rsi" in row and not math.isnan(row["rsi"])
    assert "macd_line" in row
    assert "macd_signal" in row
    assert "macd_hist" in row
    assert "vwap" in row
    assert "calendar_hour" in row
    assert "static_close_mean" in row
    assert "price_spread" in row
    assert row["news_enabled"] is False


def test_transform_patch_mode_returns_patch_dataset(feature_extractor: FeatureExtractor, sample_records: list[dict[str, object]]):
    patch = feature_extractor.transform(
        sample_records,
        symbol="BTC",
        interval="1m",
        output_mode="patch",
        patch_params={
            "patch_length": 3,
            "stride": 1,
            "feature_list": ("open", "close", "rsi"),
        },
    )

    assert isinstance(patch, PatchDataset)
    assert patch.tensor.shape == (3, 3, 3)
    assert patch.tensor.dtype == np.float32
    assert patch.feature_names == ("open", "close", "rsi")


def test_transform_lob_mode_returns_lob_dataset(feature_extractor: FeatureExtractor, sample_records: list[dict[str, object]]):
    lob_records = [
        {
            "bids": [(100.0 + idx, 1.0 + idx), (99.5 + idx, 0.5 + idx)],
            "asks": [(100.5 + idx, 1.1 + idx), (101.0 + idx, 0.6 + idx)],
        }
        for idx in range(5)
    ]

    lob_dataset = feature_extractor.transform(
        sample_records,
        symbol="ETH",
        interval="1m",
        output_mode="lob",
        lob_records=lob_records,
        lob_depth_levels=2,
        lob_time_steps=2,
    )

    assert isinstance(lob_dataset, LOBEncodedDataset)
    assert lob_dataset.tensor.shape == (2, 2, 4)
    assert lob_dataset.depth_levels == 2
    assert lob_dataset.time_steps == 2


def test_transform_tft_mode_returns_feature_set(feature_extractor: FeatureExtractor, sample_records: list[dict[str, object]]):
    tft_features = feature_extractor.transform(
        sample_records,
        symbol="SOL",
        interval="1m",
        output_mode="tft",
    )

    assert isinstance(tft_features, TFTFeatureSet)
    assert tft_features.observations.shape == (feature_extractor.sequence_length, 11)
    assert tft_features.observations.dtype == np.float32
    assert tft_features.targets.shape == (feature_extractor.sequence_length,)
    assert "close_mean" in tft_features.static_features
    assert len(tft_features.temporal_features) == feature_extractor.sequence_length
