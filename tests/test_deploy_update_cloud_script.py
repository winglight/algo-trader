from pathlib import Path
import subprocess


SCRIPT = Path("scripts/deploy/deploy_update_cloud.sh")


def test_cloud_deploy_script_has_valid_bash_syntax() -> None:
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_cloud_deploy_script_builds_and_verifies_both_frontends() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    build_block = source[source.index('run docker compose -f "$compose_file" build') :]
    assert "cloud-frontend" in build_block
    assert "cloud-frontend-studio" in build_block
    assert 'verify_production_frontend "Cloud Platform frontend" "http://127.0.0.1:5273/"' in source
    assert 'verify_production_frontend "Strategy Studio frontend" "http://127.0.0.1:5274/"' in source
    assert "verify_frontend_build_definitions" in source
    assert "Dockerfile.frontend does not contain the Nginx production stage" in source
    assert "Dockerfile.frontend-studio does not contain the Nginx production stage" in source
    assert "/@vite/client" in source
    assert "/@react-refresh" in source
    assert "production asset bundle" in source
