from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


SCRIPT = Path(__file__).parents[1] / "scripts/maintenance/switch_ib_account_mode.sh"


def _make_test_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    project = tmp_path / "algo-trader"
    script = project / "scripts/maintenance/switch_ib_account_mode.sh"
    script.parent.mkdir(parents=True)
    shutil.copy2(SCRIPT, script)

    env_file = project / "config/broker_runner_service.env"
    env_file.parent.mkdir()
    env_file.write_text(
        "UNRELATED=value\n"
        'BROKER_RUNNER_ADAPTER_ENTRYPOINT="old:adapter"\n'
        "BROKER_RUNNER_IB_GATEWAY_HOST=old-host\n"
        "BROKER_RUNNER_IB_GATEWAY_PORT=9999\n"
        "BROKER_RUNNER_IB_CLIENT_ID=7\n"
        'BROKER_RUNNER_IB_ACCOUNT="DU123"\n',
        encoding="utf-8",
    )
    env_file.chmod(0o640)

    compose_file = project / "docker/docker-compose.yml"
    compose_file.parent.mkdir()
    compose_file.write_text("services: {}\n", encoding="utf-8")
    return script, env_file, compose_file


def _install_fake_docker(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "docker.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n" 'printf \'%s\\n\' "$*" >> "${DOCKER_LOG}"\n' "exit 0\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    return bin_dir, log_file


@pytest.mark.parametrize(("mode", "port"), [("paper", "4004"), ("live", "4003")])
def test_switch_recreates_consumers_in_dependency_order(
    tmp_path: Path, mode: str, port: str
) -> None:
    script, env_file, compose_file = _make_test_project(tmp_path)
    bin_dir, log_file = _install_fake_docker(tmp_path)
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DOCKER_LOG": str(log_file),
        "COMPOSE_WAIT_TIMEOUT": "45",
    }

    result = subprocess.run(
        [str(script), mode],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    values = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert values == {
        "UNRELATED": "value",
        "BROKER_RUNNER_ADAPTER_ENTRYPOINT": '"src.broker_adapters.ibkr_paper:create_adapter"',
        "BROKER_RUNNER_IB_GATEWAY_HOST": "ib-gateway",
        "BROKER_RUNNER_IB_GATEWAY_PORT": port,
        "BROKER_RUNNER_IB_CLIENT_ID": "40",
        "BROKER_RUNNER_IB_ACCOUNT": '""',
    }
    assert env_file.stat().st_mode & 0o777 == 0o640
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "compose version",
        f"compose -f {compose_file} config --quiet",
        f"compose -f {compose_file} up -d --no-deps --force-recreate --wait "
        "--wait-timeout 45 broker-runner-service",
        f"compose -f {compose_file} up -d --no-deps --force-recreate --wait "
        "--wait-timeout 45 market-data-service",
    ]
    assert f"IB account mode switched to {mode} (ib-gateway:{port})" in result.stdout


def test_dry_run_does_not_change_config_or_invoke_docker(tmp_path: Path) -> None:
    script, env_file, _ = _make_test_project(tmp_path)
    original = env_file.read_text(encoding="utf-8")
    bin_dir, log_file = _install_fake_docker(tmp_path)
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DOCKER_LOG": str(log_file),
    }

    result = subprocess.run(
        ["/bin/bash", str(script), "live", "--dry-run"],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert env_file.read_text(encoding="utf-8") == original
    assert not log_file.exists()
    assert "Would recreate and wait for broker-runner-service" in result.stdout
    assert "Would recreate and wait for market-data-service" in result.stdout
    assert "IB account mode was not changed" in result.stdout
