from __future__ import annotations

from pathlib import Path

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "dockerfile",
    (
        "Dockerfile.strategy-studio-service",
        "Dockerfile.agents-service",
    ),
)
def test_cloud_business_service_images_bundle_current_redis_registry(
    dockerfile: str,
) -> None:
    """Cloud services must not inherit the local-license-aware registry from a base image."""

    contents = (REPOSITORY_ROOT / "docker" / dockerfile).read_text(encoding="utf-8")

    assert "COPY src/redis_client ./src/redis_client" in contents
