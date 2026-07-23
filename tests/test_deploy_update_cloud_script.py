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


def test_root_submodule_update_preserves_cloud_branch_checkout() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    root_update = source[source.index("update_root_submodules()") : source.index("update_cloud_submodules()")]

    assert '[[ "$submodule_path" == "cloud" ]] && continue' in root_update
    assert 'git submodule update --init --recursive -- "${root_submodule_paths[@]}"' in root_update
    assert 'git submodule status --recursive -- "${root_submodule_paths[@]}"' in root_update
    assert "plain recursive update here would check it out" in root_update


def test_all_submodules_are_verified_after_cloud_update() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    main = source[source.index("main()") :]

    assert main.index("update_cloud_submodules") < main.index("verify_all_submodules")
