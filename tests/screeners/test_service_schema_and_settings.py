from __future__ import annotations

import re
from pathlib import Path

from scripts.env.generate_screeners_env import generate_screeners_env
from src.screeners.recommendations import CREATE_RECOMMENDATIONS_SQL
from src.screeners.repository import SCREENERS_SCHEMA_TABLES
from src.screeners.settings import load_screeners_settings


ROOT = Path(__file__).resolve().parents[2]


def test_screeners_schema_declares_every_required_table_once() -> None:
    schema = (ROOT / "data" / "algo_trader.sql").read_text(encoding="utf-8")
    declared = re.findall(
        r"CREATE TABLE IF NOT EXISTS (screeners_[a-z0-9_]+)\s*\(", schema + CREATE_RECOMMENDATIONS_SQL
    )
    assert set(declared) == SCREENERS_SCHEMA_TABLES
    assert len(declared) == len(SCREENERS_SCHEMA_TABLES)
    assert "FULLTEXT KEY idx_screeners_catalog_items_search" in schema
    assert "last_checked_at DATETIME NOT NULL" in schema
    assert "operators_json JSON NULL" in schema
    assert "enum_values_json JSON NULL" in schema
    assert "uq_screeners_actions_idempotency" in schema
    assert "uq_screeners_runtime_definition" in schema


def test_settings_apply_bounds_and_service_contract() -> None:
    settings = load_screeners_settings(
        {
            "SCREENERS_PORT": "9123",
            "SCREENERS_RETENTION_DAYS": "0",
            "SCREENERS_RETENTION_CLEANUP_INTERVAL_SECONDS": "3",
            "SCREENERS_SERVICE_REGISTRY_HEARTBEAT": "0",
            "SCREENERS_SERVICE_REGISTRY_ENABLED": "false",
            "SCREENERS_REDIS_URL": '""',
            "REDIS_URL": "redis://redis:6379/0",
            "SCREENERS_BROKER_RUNNER_SERVICE_URL": "http://runner:8115",
            "SCREENERS_MARKET_DATA_SERVICE_URL": "http://market:8102",
        }
    )
    assert settings.port == 9123
    assert settings.retention_days == 1
    assert settings.retention_cleanup_interval_seconds == 60.0
    assert settings.service_registry_heartbeat == 1.0
    assert settings.service_registry_enabled is False
    assert settings.redis_url == "redis://redis:6379/0"
    assert settings.broker_runner_service_url == "http://runner:8115"
    assert settings.market_data_service_url == "http://market:8102"
    assert settings.preview_field_timeout_seconds == 60.0
    assert settings.dependency_timeout_seconds == 75.0


def test_environment_generator_produces_private_service_config(tmp_path: Path) -> None:
    output = tmp_path / "screeners_service.env"
    generate_screeners_env(output)
    content = output.read_text(encoding="utf-8")
    assert "SCREENERS_PORT=8116" in content
    assert "SCREENERS_SERVICE_REGISTRY_NAME=screeners" in content
    assert "SCREENERS_RETENTION_DAYS=7" in content
    assert "SCREENERS_MARKET_DATA_SERVICE_NAME=market-data" in content
    assert "LOG_RETENTION_DAYS=7" in content


def test_legacy_ghcr_compose_and_watchdog_do_not_include_screeners() -> None:
    public_files = (
        ROOT / "docker" / "docker-compose.ghcr.yml",
        ROOT / "config" / "service_watchdog_public.env.example",
        ROOT / "config" / "service_watchdog_ghcr.env.example",
    )
    for path in public_files:
        assert "screeners" not in path.read_text(encoding="utf-8").lower(), path

def test_public_runtime_and_image_release_include_screeners() -> None:
    public_compose = (ROOT / "public" / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    public_installer = (ROOT / "public" / "setup_and_run.sh").read_text(
        encoding="utf-8"
    )
    public_build = (
        ROOT / "scripts" / "deploy" / "build_and_push_public_images.sh"
    ).read_text(encoding="utf-8")
    public_prune = (
        ROOT / "scripts" / "deploy" / "prune_public_image_versions.sh"
    ).read_text(encoding="utf-8")

    assert "screeners-service:" in public_compose
    assert "algo-trader/screeners-service:" in public_compose
    assert 'mv "$SCREENERS_CANDIDATE" "$SCREENERS_ENV"' in public_installer
    assert '"screeners-service|docker/Dockerfile.screeners"' in public_build
    assert '"screeners-service"' in public_prune
    assert "--keep-untagged" in public_build


def test_private_runtime_wires_screeners_into_launcher_compose_and_watchdog() -> None:
    launcher = (ROOT / "scripts" / "run" / "backend.sh").read_text(encoding="utf-8")
    compose = (ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    watchdog = (ROOT / "config" / "service_watchdog.env.example").read_text(
        encoding="utf-8"
    )
    assert 'screeners) echo "src.screeners.application:create_app"' in launcher
    assert 'screeners) echo 8116' in launcher
    assert 'logs/screeners_service/screeners_service.log' in launcher
    assert "screeners-service:" in compose
    assert "docker/Dockerfile.screeners" in compose
    assert "screeners|http://screeners-service:8116/healthz" in watchdog
    backend = compose.split("  backend:\n", 1)[1].split(
        "  broker-runner-service:\n", 1
    )[0]
    assert "../config/screeners_service.env.example" in backend
    assert "../config/screeners_service.env" in backend
    assert "BACKEND_API_ENV: /app/config/screeners_service.env" in backend
    screeners = compose.split("  screeners-service:\n", 1)[1].split(
        "  frontend:\n", 1
    )[0]
    for service in (
        "broker-runner-service",
        "market-data-service",
        "strategy-spec-service",
    ):
        assert f"      {service}:\n        condition: service_healthy" in screeners
    private_build = (
        ROOT / "scripts" / "deploy" / "build_and_push_services.sh"
    ).read_text(encoding="utf-8")
    assert "screeners-service" in private_build
    assert "docker/Dockerfile.screeners" in private_build
