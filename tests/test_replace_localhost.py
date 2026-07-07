from __future__ import annotations

import subprocess
from pathlib import Path


def test_replace_localhost_handles_cloud_gateway_and_strategy_spec_env(tmp_path: Path) -> None:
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

    assert "ATI_CLOUD_GATEWAY_URL=http://cloud-gateway:8200" in root_env.read_text(
        encoding="utf-8"
    )
    assert "STRATEGY_SPEC_CLOUD_GATEWAY_URL=http://cloud-gateway:8200" in spec_env.read_text(
        encoding="utf-8"
    )
