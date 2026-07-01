import sys
from types import SimpleNamespace

import pytest

if sys.version_info < (3, 10):
    pytest.skip("requires Python 3.10+", allow_module_level=True)

from scripts.data import run_backfill
from src.server.routes import data as data_routes


def _args(**overrides):
    values = {
        "ib_host": None,
        "ib_port": None,
        "ib_connect_timeout": None,
        "ib_historical_timeout": None,
        "ib_read_only": False,
        "ib_account": None,
        "ib_client_id": None,
        "ib_client_id_fallbacks": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_run_backfill_reads_broker_runner_ib_settings(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "broker_runner_service.env").write_text(
        "\n".join(
            [
                "BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway",
                "BROKER_RUNNER_IB_GATEWAY_PORT=4004",
                "BROKER_RUNNER_IB_CLIENT_ID=40",
                "BROKER_RUNNER_IB_CONNECT_TIMEOUT=17.5",
                "BROKER_RUNNER_IB_HISTORICAL_TIMEOUT=300",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(run_backfill, "ROOT_DIR", tmp_path)
    monkeypatch.delenv("IB_BACKFILL_CLIENT_ID", raising=False)
    monkeypatch.delenv("IB_CLIENT_ID", raising=False)

    settings = run_backfill._resolve_ib_settings(_args())

    assert settings.host == "ib-gateway"
    assert settings.port == 4004
    assert settings.connect_timeout == 17.5
    assert settings.historical_timeout == 300
    assert settings.client_id == 41
    assert settings.client_id_fallbacks == (42, 43, 44, 45, 46)


def test_run_backfill_explicit_client_id_overrides_broker_runner_default(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "broker_runner_service.env").write_text(
        "\n".join(
            [
                "BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway",
                "BROKER_RUNNER_IB_GATEWAY_PORT=4004",
                "BROKER_RUNNER_IB_CLIENT_ID=40",
                "BROKER_RUNNER_IB_CLIENT_ID_FALLBACKS=50,51",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(run_backfill, "ROOT_DIR", tmp_path)

    settings = run_backfill._resolve_ib_settings(
        _args(ib_client_id=101, ib_client_id_fallbacks="102,103")
    )

    assert settings.client_id == 101
    assert settings.client_id_fallbacks == (102, 103)


def test_data_route_backfill_settings_use_broker_runner_env(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "broker_runner_service.env").write_text(
        "\n".join(
            [
                "BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway",
                "BROKER_RUNNER_IB_GATEWAY_PORT=4004",
                "BROKER_RUNNER_IB_CLIENT_ID=40",
                "BROKER_RUNNER_IB_HISTORICAL_TIMEOUT=300",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("IB_GATEWAY_HOST", raising=False)
    monkeypatch.delenv("IB_GATEWAY_PORT", raising=False)

    settings = data_routes._resolve_backfill_ib_settings(tmp_path)

    assert settings.host == "ib-gateway"
    assert settings.port == 4004
    assert settings.client_id == 40
    assert settings.historical_timeout == 300
