from __future__ import annotations

import importlib.util
from pathlib import Path


def _worker_pool_module():
    path = Path(__file__).resolve().parents[1] / "cloud/scripts/studio_worker_pool_docker_api.py"
    spec = importlib.util.spec_from_file_location("studio_worker_pool_docker_api", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_worker_pool_avoids_mutating_shared_workspace_env(monkeypatch) -> None:
    module = _worker_pool_module()
    monkeypatch.setenv("CLOUD_REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("CLOUD_MARIADB_URL", "mariadb://mariadb:3306/cloud")

    environment = module._worker_env()

    assert "START_MANAGED_SERVICE_SKIP_LOCALHOST_REPLACE=1" in environment
