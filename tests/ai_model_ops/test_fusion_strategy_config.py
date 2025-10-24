from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.ai_model_ops import api, schemas
from src.ai_model_ops.dependencies import (
    AiModelOpsSettings,
    DataSettings,
    FusionDefaults,
    IntegrationSettings,
    NewsIntegrationSettings,
)
from src.ai_model_ops.news_integration import NewsModelCatalog


def _settings_with_defaults(**kwargs) -> AiModelOpsSettings:
    fusion_defaults = FusionDefaults(**kwargs)
    return AiModelOpsSettings(
        data=DataSettings(),
        news_integration=NewsIntegrationSettings(),
        integration=IntegrationSettings(fusion=fusion_defaults),
    )


def test_resolve_fusion_configuration_applies_defaults() -> None:
    catalog = NewsModelCatalog()
    catalog.register(
        "news-v1",
        label="news-v1",
        latency_ms=150,
        metadata={"embedding_dimension": 64, "score_min": -1, "score_max": 1},
        metrics={"accuracy": 0.92},
    )
    catalog.mark_active("news-v1")

    settings = _settings_with_defaults(
        enabled=True,
        strategy=schemas.FusionStrategy.EARLY,
        confidence_threshold=0.7,
        news_weight=0.4,
        news_model_version="news-v1",
    )

    fusion = schemas.FusionConfig()
    resolved = api._resolve_fusion_configuration(  # type: ignore[attr-defined]
        fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=True,
    )

    assert resolved.enable_news_features is True
    assert resolved.strategy is schemas.FusionStrategy.EARLY
    assert resolved.confidence_threshold == pytest.approx(0.7)
    assert resolved.resolved_news_weight() == pytest.approx(0.4)
    assert resolved.news_model_version == "news-v1"


def test_resolve_fusion_configuration_normalises_disabled_version() -> None:
    catalog = NewsModelCatalog()
    settings = _settings_with_defaults()

    fusion = schemas.FusionConfig(enable_news_features=False, news_model_version="unused")
    resolved = api._resolve_fusion_configuration(  # type: ignore[attr-defined]
        fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=False,
    )

    assert resolved.news_model_version is None
    assert resolved.enable_news_features is False


def test_resolve_fusion_configuration_assigns_active_version_when_missing() -> None:
    catalog = NewsModelCatalog()
    catalog.register(
        "news-alpha",
        label="news-alpha",
        latency_ms=120,
        metadata={"embedding_dimension": 32, "score_min": -1, "score_max": 1},
        metrics={"accuracy": 0.9},
    )
    catalog.mark_active("news-alpha")

    settings = _settings_with_defaults(enabled=True)

    fusion = schemas.FusionConfig(enable_news_features=True)
    resolved = api._resolve_fusion_configuration(  # type: ignore[attr-defined]
        fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=True,
    )

    assert resolved.news_model_version == "news-alpha"


def test_resolve_fusion_configuration_rejects_unknown_version() -> None:
    catalog = NewsModelCatalog()
    settings = _settings_with_defaults(enabled=True)

    fusion = schemas.FusionConfig(enable_news_features=True, news_model_version="missing")
    with pytest.raises(HTTPException):
        api._resolve_fusion_configuration(  # type: ignore[attr-defined]
            fusion,
            catalog=catalog,
            settings=settings,
            auto_assign_default=True,
        )
