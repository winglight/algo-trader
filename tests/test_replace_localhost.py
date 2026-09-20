from __future__ import annotations

import subprocess
from pathlib import Path


def test_replace_localhost_removes_cloud_endpoint_overrides(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    root_env = tmp_path / ".env"
    spec_env = config_dir / "strategy_spec_service.env"
    root_env.write_text("ATI_CLOUD_GATEWAY_URL=http://127.0.0.1:8200\n", encoding="utf-8")
    spec_env.write_text(
        "STRATEGY_SPEC_CLOUD_GATEWAY_URL=http://localhost:8200\n",
        encoding="utf-8",
    )

    subprocess.run(
        ["sh", "docker/replace_localhost.sh", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "CLOUD_GATEWAY_URL" not in root_env.read_text(encoding="utf-8")
    assert "STRATEGY_SPEC_CLOUD_GATEWAY_URL" not in spec_env.read_text(encoding="utf-8")


def test_replace_localhost_rewrites_strategy_spec_registration_host(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    spec_env = config_dir / "strategy_spec_service.env"
    spec_env.write_text(
        'STRATEGY_SPEC_SERVICE_REGISTRY_HOST="127.0.0.1"\n',
        encoding="utf-8",
    )

    subprocess.run(
        ["sh", "docker/replace_localhost.sh", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        text=True,
    )

    assert (
        spec_env.read_text(encoding="utf-8")
        == "STRATEGY_SPEC_SERVICE_REGISTRY_HOST=strategy-spec-service\n"
    )


def test_managed_service_does_not_restore_strategy_spec_loopback_host() -> None:
    script = (
        Path(__file__).resolve().parents[1] / "docker/start_managed_service.sh"
    ).read_text(encoding="utf-8")

    assert 'case "${STRATEGY_SPEC_SERVICE_REGISTRY_HOST:-}" in' in script
    assert 'export STRATEGY_SPEC_SERVICE_REGISTRY_HOST="strategy-spec-service"' in script
