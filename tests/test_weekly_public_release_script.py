import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/deploy/weekly_public_release.sh"
BUILD_SCRIPT = ROOT / "scripts/deploy/build_and_push_public_images.sh"
BACKEND_DOCKERFILE = ROOT / "docker/Dockerfile"
PUBLIC_SETUP_SCRIPT = ROOT / "public/setup_and_run.sh"


def test_weekly_release_script_has_image_and_runtime_health_gates() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "git -C \"$repo\" pull --ff-only origin main" in source
    assert "submodule update --init --recursive --checkout" in source
    assert "submodule status --recursive | grep -Eq '^[-+U]'" in source
    assert "from src.server.application import create_app" in source
    assert "from src.strategy_spec_service.application import create_app" in source
    assert 'ATI_UPDATE_IMAGE_TAG="$next_version"' in source
    assert 'sync_repository "$PUBLIC_SOURCE_DIR" "Algo Trader public installer"' in source
    assert 'bash "${PUBLIC_SOURCE_DIR}/scripts/install.sh" --non-interactive --update' in source
    assert 'ATI_INSTALL_DIR="$PUBLIC_INSTALL_DIR"' in source
    assert 'pin_runtime_release "$next_version"' in source
    assert '--force-recreate --pull never "${APPLICATION_SERVICES[@]}"' in source
    assert 'validate_all_services "$next_version"' in source
    assert 'validate_running_images "$tag"' in source
    assert 'validate_running_version "$tag"' in source
    assert "http://127.0.0.1:8000/system/info" in source
    assert "set_runtime_env_value APP_VERSION" in source
    assert "rollback_application_services" in source
    assert "Rolling back every application service" in source
    assert "normalize_log_directory_permissions" in source
    assert 'find "$log_dir" -xdev -type d ! -writable' in source
    assert 'sudo -n find "$log_dir" -xdev -type d -exec chown' in source
    assert "release remains healthy" in source
    assert '"$BUILD_SCRIPT" --owner "$OWNER" --version "$next_version"' in source
    assert "load_app_settings().version == '${next_version}'" in source
    assert source.index('validate_all_services "$next_version"') < source.index(
        "Recorded validated running version"
    )


def test_public_update_can_pin_an_immutable_release_tag() -> None:
    source = PUBLIC_SETUP_SCRIPT.read_text(encoding="utf-8")

    assert 'Image channel: ${ATI_UPDATE_IMAGE_TAG:-latest} (GHCR)' in source
    assert 'ATI_IMAGE_TAG "${ATI_UPDATE_IMAGE_TAG:-latest}"' in source
    assert 'backend_image="ghcr.io/winglight/algo-trader/backend:${tag}"' in source
    assert 'docker image inspect --format' in source
    assert 'env_set "$ROOT_CANDIDATE" APP_VERSION "$backend_app_version"' in source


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
