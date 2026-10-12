from __future__ import annotations

import os
import subprocess
from pathlib import Path


def test_replace_localhost_preserves_sdk_cloud_origin_and_removes_retired_overrides(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    root_env = tmp_path / ".env"
    spec_env = config_dir / "strategy_spec_service.env"
    root_env.write_text("ATI_CLOUD_GATEWAY_URL=http://cloud-gateway:8200\n", encoding="utf-8")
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

    assert root_env.read_text(encoding="utf-8") == "ATI_CLOUD_GATEWAY_URL=http://cloud-gateway:8200\n"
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


def test_replace_localhost_rewrites_audit_registration_host(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    audit_env = config_dir / "audit_service.env"
    audit_env.write_text(
        'AUDIT_SERVICE_REGISTRY_HOST="127.0.0.1"\n',
        encoding="utf-8",
    )

    subprocess.run(
        ["sh", "docker/replace_localhost.sh", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        text=True,
    )

    assert audit_env.read_text(encoding="utf-8") == (
        "AUDIT_SERVICE_REGISTRY_HOST=audit-service\n"
    )


def test_managed_service_does_not_restore_audit_loopback_host() -> None:
    script = (
        Path(__file__).resolve().parents[1] / "docker/start_managed_service.sh"
    ).read_text(encoding="utf-8")

    assert 'case "${AUDIT_SERVICE_REGISTRY_HOST:-}" in' in script
    assert 'export AUDIT_SERVICE_REGISTRY_HOST="audit-service"' in script


def test_replace_localhost_does_not_touch_unchanged_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("REDIS_URL=redis://redis:6379/0\n", encoding="utf-8")
    fixed_timestamp_ns = 1_700_000_000_000_000_000
    os.utime(env_file, ns=(fixed_timestamp_ns, fixed_timestamp_ns))

    subprocess.run(
        ["sh", "docker/replace_localhost.sh", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        text=True,
    )

    assert env_file.stat().st_mtime_ns == fixed_timestamp_ns
