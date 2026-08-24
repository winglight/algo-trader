import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/deploy/weekly_public_release.sh"
BUILD_SCRIPT = ROOT / "scripts/deploy/build_and_push_public_images.sh"
BACKEND_DOCKERFILE = ROOT / "docker/Dockerfile"


def test_weekly_release_script_has_image_and_runtime_health_gates() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "git -C \"$repo\" pull --ff-only origin main" in source
    assert "submodule update --init --recursive --checkout" in source
    assert "submodule status --recursive | grep -Eq '^[-+U]'" in source
    assert "from src.server.application import create_app" in source
    assert "from src.strategy_spec_service.application import create_app" in source
    assert "wait_for_service algo-trader-backend 8000" in source
    assert "wait_for_service algo-trader-strategy-spec 8114" in source
    assert 'validate_running_version "$next_version"' in source
    assert "rollback_critical_services" in source
    assert "normalize_log_directory_permissions" in source
    assert 'find "$log_dir" -xdev -type d ! -writable' in source
    assert 'sudo -n find "$log_dir" -xdev -type d -exec chown' in source
    assert "release remains healthy" in source
    assert '"$BUILD_SCRIPT" --owner "$OWNER" --version "$next_version"' in source
    assert "load_app_settings().version == '${next_version}'" in source


def test_public_backend_image_embeds_the_release_version() -> None:
    build_source = BUILD_SCRIPT.read_text(encoding="utf-8")
    dockerfile_source = BACKEND_DOCKERFILE.read_text(encoding="utf-8")

    assert 'args+=(--build-arg "APP_VERSION=${TAG}")' in build_source
    assert 'ARG APP_VERSION="0.1.0"' in dockerfile_source
    assert "APP_VERSION=${APP_VERSION}" in dockerfile_source


def test_weekly_release_show_next_version(tmp_path: Path) -> None:
    version_file = tmp_path / "version"
    version_file.write_text("0.1.99\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(SCRIPT), "--show-next-version"],
        cwd=ROOT,
        env={**os.environ, "ATI_PUBLIC_VERSION_FILE": str(version_file)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "0.2.0\n"
