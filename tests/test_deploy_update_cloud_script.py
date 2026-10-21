from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
import pytest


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
    assert 'verify_production_frontend "BroYu Studio official website" "http://127.0.0.1:5272/"' in source
    assert "cloud-official-site" in build_block
    assert "verify_frontend_build_definitions" in source
    assert "Dockerfile.frontend does not contain the Nginx production stage" in source
    assert "Dockerfile.frontend-studio does not contain the Nginx production stage" in source
    assert "/@vite/client" in source
    assert "/@react-refresh" in source
    assert "production asset bundle" in source


def test_cloud_deploy_script_recreates_and_verifies_waffo_payment_adapter() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    deploy_block = source[source.index("deploy_cloud()") : source.index("main()")]
    recreate_block = deploy_block[
        deploy_block.index('run docker compose -f "$compose_file" up')
        : deploy_block.index("verify_strategy_studio_service")
    ]

    assert "cloud-waffo-payment" in recreate_block
    assert "verify_waffo_payment_adapter" in source
    assert deploy_block.index("verify_waffo_payment_adapter") < deploy_block.index(
        'verify_production_frontend "Cloud Platform frontend"'
    )
    assert "productMappings" in source
    assert "credits_6000" in source


def test_cloud_deploy_script_requires_strategy_studio_backend_health() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    deploy_block = source[source.index("deploy_cloud()") : source.index("main()")]
    health_block = source[
        source.index("verify_strategy_studio_service()") : source.index(
            "verify_frontend_build_definitions()"
        )
    ]

    assert 'docker exec cloud-strategy-studio-service python -c' in health_block
    assert 'urlopen("http://127.0.0.1:8112/healthz", timeout=5)' in health_block
    assert 'payload.get("workflowContractVersion")' in health_block
    assert 'payload.get("workerRuntimeVersion")' in health_block
    assert "docker logs --tail 100 cloud-strategy-studio-service" in health_block
    assert deploy_block.index("verify_strategy_studio_service") < deploy_block.index(
        "verify_waffo_payment_adapter"
    )
    assert deploy_block.index("verify_strategy_studio_service") < deploy_block.index(
        "record_strategy_studio_sdk_image_revision"
    )


def test_cloud_deploy_script_migrates_service_envs_before_recreate() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    deploy_block = source[source.index("deploy_cloud()") : source.index("main()")]

    assert 'run "$CLOUD_DIR/scripts/env/generate_all_envs.sh"' in deploy_block
    assert deploy_block.index("generate_all_envs.sh") < deploy_block.index(
        'run docker compose -f "$compose_file" up'
    )


def test_cloud_deploy_script_rebuilds_dependency_image_for_all_dependency_inputs() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    refresh_block = source[
        source.index("strategy_studio_dependency_fingerprint()") : source.index(
            "install_runtime_log_prune_task()"
        )
    ]
    image_refresh_block = refresh_block[
        refresh_block.index("refresh_strategy_studio_dependency_images()") :
    ]
    deploy_block = source[source.index("deploy_cloud()") : source.index("main()")]
    main = source[source.index("main()") :]

    assert 'SDK_IMAGE_REVISION_FILE="${SDK_IMAGE_REVISION_FILE:-' in source
    assert 'STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE="${STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE:-' in source
    assert '"backend/pyproject.toml"' in refresh_block
    assert '"docker/Dockerfile.strategy-studio-base"' in refresh_block
    assert '"docker/install_strategy_studio_base_dependencies.py"' in refresh_block
    assert '"scripts/build_strategy_studio_base.sh"' in refresh_block
    assert "shared-sdk-revision=" in refresh_block
    assert 'sdk_image_revision="$(tr -d \'[:space:]\'' in main
    assert 'if [[ "$sdk_image_revision" != "$sdk_after" ]]' in main
    assert "sdk_changed=1" in main
    assert "changed=1" in main
    assert 'strategy_studio_dependency_fingerprint "$sdk_after"' in main
    assert 'if [[ "$strategy_studio_image_fingerprint" != "$strategy_studio_image_fingerprint_after" ]]' in main
    assert "strategy_studio_image_changed=1" in main
    assert 'deploy_cloud "$strategy_studio_image_changed" "$sdk_changed" "$sdk_after"' in main
    assert 'if [[ "$strategy_studio_image_changed" -eq 1 ]]' in deploy_block
    assert "refresh_strategy_studio_dependency_images" in deploy_block
    assert "dependency base image rebuild skipped" in deploy_block
    assert '"$ROOT_DIR/scripts/deploy/build_and_push_base.sh" --tag "$image_tag"' in refresh_block
    assert 'run env PLATFORMS="$(native_build_platform)" "$ROOT_DIR/scripts/deploy/build_and_push_base.sh"' in refresh_block
    assert '"$CLOUD_DIR/scripts/build_strategy_studio_base.sh" --push --platforms "$(native_build_platform)"' in refresh_block
    assert '\n  printf \'%s\\n\' "$sdk_revision" >"$SDK_IMAGE_REVISION_FILE"' in refresh_block
    assert '\n  printf \'%s\\n\' "$dependency_fingerprint" >"$STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE"' in refresh_block
    assert image_refresh_block.index("build_and_push_base.sh") < image_refresh_block.index(
        "build_strategy_studio_base.sh"
    )
    assert deploy_block.index('verify_production_frontend "BroYu Studio official website"') < deploy_block.index(
        'record_strategy_studio_sdk_image_revision "$sdk_revision"'
    )
    assert deploy_block.index('verify_production_frontend "BroYu Studio official website"') < deploy_block.index(
        'record_strategy_studio_image_fingerprint "$strategy_studio_image_fingerprint"'
    )


@pytest.mark.parametrize("machine,expected", [("x86_64", "linux/amd64"), ("aarch64", "linux/arm64")])
def test_studio_dependency_refresh_overrides_inherited_multi_platforms(
    tmp_path: Path, machine: str, expected: str,
) -> None:
    root = tmp_path / "root"
    cloud = tmp_path / "cloud"
    calls = tmp_path / "calls"
    binary = tmp_path / "bin"
    binary.mkdir()
    uname = binary / "uname"
    uname.write_text('#!/bin/sh\nprintf "%s\\n" "$TEST_MACHINE"\n')
    uname.chmod(0o755)
    base = root / "scripts/deploy/build_and_push_base.sh"
    studio = cloud / "scripts/build_strategy_studio_base.sh"
    for path, label in [(base, "base"), (studio, "studio")]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!/bin/sh\nprintf "%s\\n" "{label}: platforms=$PLATFORMS args=$*" >> "$CALLS"\n')
        path.chmod(0o755)
    function = re.search(r"^refresh_strategy_studio_dependency_images\(\) \{.*?^\}",
                         SCRIPT.read_text(), re.M | re.S).group()
    result = subprocess.run(
        ["bash", "-c", 'set -euo pipefail\nDRY_RUN=0\nlog() { :; }\nrun() { "$@"; }\n'
         + (SCRIPT.parent / "native_build_platform.sh").read_text() + '\n'
         + function + '\nrefresh_strategy_studio_dependency_images 1 fixture-sdk fingerprint\n'],
        env={**os.environ, "ROOT_DIR": str(root), "CLOUD_DIR": str(cloud),
             "PLATFORMS": "linux/amd64,linux/arm64", "CALLS": str(calls),
             "PATH": f"{binary}:{os.environ['PATH']}", "TEST_MACHINE": machine},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = calls.read_text().splitlines()
    assert lines[0] == f"base: platforms={expected} args=--tag sdk-fixture-sdk"
    assert lines[1].endswith(f"args=--push --platforms {expected}")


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
    assert 'update_repo official-website "$WEBSITE_DIR" "$WEBSITE_BRANCH"' in main
    assert 'WEBSITE_BRANCH="${WEBSITE_BRANCH:-V2}"' in source
    assert main.count("ensure_external_repo_links") == 2
    assert 'ati_shared_sdk: ../../ati-shared-sdk' in source


def test_deploy_repairs_only_the_known_public_release_artifact() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    main = source[source.index("main()") :]
    repair = source[
        source.index("repair_known_public_release_drift()") : source.index(
            "update_root_submodules()"
        )
    ]

    assert 'status == " M .env.example"' not in repair
    assert '[[ "$status" == " M .env.example" ]]' in repair
    assert "e9fa8b51a260e8f930427bd4bf758df210edda2389ae2d3b1c10913fc11d51b1" in repair
    assert 'restore --worktree -- .env.example' in repair
    assert "KNOWN_PUBLIC_RELEASE_DRIFT=1" in repair
    assert "git clean" not in repair
    assert "reset --hard" not in repair
    assert main.index("repair_known_public_release_drift") < main.index(
        'update_repo public-ib "$IB_DIR" main'
    )


def test_public_runtime_service_envs_do_not_block_repository_update() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    update_repo = source[
        source.index("update_repo()") : source.index(
            "repair_known_public_release_drift()"
        )
    ]

    assert "--untracked-files=all" in update_repo
    assert r"/^?? config\/[^/][^/]*\.env$/d" in update_repo
    assert r"/^?? config\/[^/][^/]*\.env\.candidate\.[^/]*$/d" in update_repo
    assert r"/^ M \.env\.example$/d" in update_repo
    assert '&& ! ( "$DRY_RUN"' not in update_repo


def test_all_submodules_are_verified_after_cloud_update() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    main = source[source.index("main()") :]

    assert main.index('update_repo cloud "$CLOUD_DIR" main') < main.index("verify_all_submodules")


def test_deploy_script_installs_root_owned_runtime_log_prune_cron() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "install_runtime_log_prune_task" in source
    assert "/etc/cron.d/ati-local-runtime-log-prune" in source
    assert "root $prune_script" in source
    assert "# ati-local-runtime-log-prune" in source
    assert "prune_vps_runtime_logs.sh" in source


def test_deploy_script_refreshes_the_home_entrypoint_from_committed_source() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    main = source[source.index("main()") :]

    assert "refresh_deploy_entrypoint" in source
    assert 'target="${DEPLOY_ENTRYPOINT:-$HOME/deploy_update.sh}"' in source
    assert main.index("update_repo root") < main.index("refresh_deploy_entrypoint")


def test_newly_cloned_website_triggers_the_first_deployment() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    main = source[source.index("main()") :]

    assert "website_present=0" in main
    assert 'if [[ -d "$WEBSITE_DIR/.git" || -f "$WEBSITE_DIR/.git" ]]' in main
    assert main.index("website_present=1") < main.index("ensure_website_repo")
    assert 'website_before="$([[ "$website_present" -eq 1 ]]' in main
    assert '"$website_before" != "$website_after"' in main


def test_runtime_log_prune_keeps_today_and_deletes_older_rotations(tmp_path: Path) -> None:
    script = Path("scripts/maintenance/prune_vps_runtime_logs.sh")
    assert "/run/lock/prune-ati-local-runtime-logs.lock" in script.read_text(encoding="utf-8")
    log_root = tmp_path / "logs"
    service_dir = log_root / "orders_service"
    service_dir.mkdir(parents=True)
    today = datetime.now(timezone.utc).date().isoformat()
    current = service_dir / f"orders_service.log.{today}"
    expired = service_dir / "orders_service.log.2020-01-01"
    unrelated = service_dir / "orders_service.log"
    for path in (current, expired, unrelated):
        path.write_text("test\n", encoding="utf-8")

    env = {
        **os.environ,
        "ATI_RUNTIME_LOG_ROOT": str(log_root),
        "ATI_RUNTIME_LOG_PRUNE_LOCK": str(tmp_path / "prune.lock"),
    }
    subprocess.run([str(script)], check=True, env=env)

    assert current.exists()
    assert unrelated.exists()
    assert not expired.exists()
