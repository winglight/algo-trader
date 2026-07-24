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


def test_external_repositories_are_not_updated_as_submodules() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    root_update = source[source.index("update_root_submodules()") : source.index("verify_all_submodules()")]

    assert "cloud|public|packages/ati-shared-sdk" in root_update
    assert 'git submodule update --init --recursive -- "${root_submodule_paths[@]}"' in root_update
    assert 'git submodule status --recursive -- "${root_submodule_paths[@]}"' in root_update
    assert "replace links with detached checkouts" in root_update


def test_external_repositories_are_updated_on_main_and_links_are_verified() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    main = source[source.index("main()") :]

    assert 'update_repo shared-sdk "$SDK_DIR" main' in main
    assert 'update_repo cloud "$CLOUD_DIR" main' in main
    assert 'update_repo public-ib "$IB_DIR" main' in main
    assert main.count("ensure_external_repo_links") == 2
    assert 'ati_shared_sdk: ../../ati-shared-sdk' in source


def test_all_submodules_are_verified_after_cloud_update() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    main = source[source.index("main()") :]

    assert main.index('update_repo cloud "$CLOUD_DIR" main') < main.index("verify_all_submodules")
