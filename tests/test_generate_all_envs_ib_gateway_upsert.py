from __future__ import annotations

import runpy
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts/env/generate_all_envs.sh"


def _load_sync_function():
    module_globals = runpy.run_path(str(SCRIPT_PATH))
    return module_globals["_synchronise_url_hosts_in_file"]


def test_sync_upserts_missing_broker_runner_ib_gateway_host_and_port(tmp_path: Path) -> None:
    sync_fn = _load_sync_function()
    target = tmp_path / "broker_runner_service.env"
    target.write_text("LOG_LEVEL=INFO\n", encoding="utf-8")

    sync_fn.__globals__["ROOT_DIR"] = tmp_path
    sync_fn.__globals__["load_env_file"] = lambda *_args, **_kwargs: {
        "BROKER_RUNNER_IB_GATEWAY_HOST": "ib-gateway",
        "BROKER_RUNNER_IB_GATEWAY_PORT": "4004",
    }

    sync_fn(target)

    content = target.read_text(encoding="utf-8")
    assert "BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway" in content
    assert "BROKER_RUNNER_IB_GATEWAY_PORT=4004" in content


def test_sync_replaces_spaced_broker_runner_ib_gateway_host_and_port(tmp_path: Path) -> None:
    sync_fn = _load_sync_function()
    target = tmp_path / "broker_runner_service.env"
    target.write_text(
        "BROKER_RUNNER_IB_GATEWAY_HOST = old-host\nBROKER_RUNNER_IB_GATEWAY_PORT = 1234\n",
        encoding="utf-8",
    )

    sync_fn.__globals__["ROOT_DIR"] = tmp_path
    sync_fn.__globals__["load_env_file"] = lambda *_args, **_kwargs: {
        "BROKER_RUNNER_IB_GATEWAY_HOST": "ib-gateway",
        "BROKER_RUNNER_IB_GATEWAY_PORT": "4004",
    }

    sync_fn(target)

    content = target.read_text(encoding="utf-8")
    assert "BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway" in content
    assert "BROKER_RUNNER_IB_GATEWAY_PORT=4004" in content
    assert "old-host" not in content


def test_sync_maps_localhost_broker_runner_ib_gateway_host_in_docker(tmp_path: Path) -> None:
    sync_fn = _load_sync_function()
    target = tmp_path / "broker_runner_service.env"
    target.write_text("BROKER_RUNNER_IB_GATEWAY_HOST=old-host\n", encoding="utf-8")

    sync_fn.__globals__["ROOT_DIR"] = tmp_path
    sync_fn.__globals__["load_env_file"] = lambda *_args, **_kwargs: {
        "BROKER_RUNNER_IB_GATEWAY_HOST": "127.0.0.1",
    }
    sync_fn.__globals__["resolve_ib_gateway_host"] = lambda value: "ib-gateway"

    sync_fn(target)

    content = target.read_text(encoding="utf-8")
    assert "BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway" in content
