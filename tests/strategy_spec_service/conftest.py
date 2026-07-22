"""Isolated local-license state for Strategy Spec service unit tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from ati_shared_sdk.common.license_state import LocalLicenseManager
from tests.license_redis import MemoryLicenseRedis


@pytest.fixture(autouse=True)
def isolated_local_license_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests independent from the production Redis license store."""

    client = MemoryLicenseRedis()
    monkeypatch.setattr(
        LocalLicenseManager,
        "default",
        classmethod(
            lambda cls: cls(
                redis_client=client,
                redis_key=str(tmp_path),
            )
        ),
    )
