"""Exercise the VPS updater with real local Git remotes and a fake Docker CLI."""
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path("scripts/deploy/deploy_update_cloud.sh")
SITES = ("broyustudio", "edge-under-test", "setup-atlas")
FRONTENDS = ("cloud-broyustudio-site", "cloud-edge-site", "cloud-setup-site")


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def commit(path, message):
    git(path, "add", ".")
    git(path, "-c", "user.name=Deploy Test", "-c", "user.email=deploy@example.test", "commit", "-qm", message)
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def deployment(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    remotes = tmp_path / "remotes"
    remotes.mkdir()
    sources = {}
    for name in ("cloud", *SITES):
        source = tmp_path / f"source-{name}"
        source.mkdir()
        git(source, "init", "-q", "-b", "main")
        (source / "content.txt").write_text("initial\n")
        if name == "cloud":
            # The regular-update fixture aliases ROOT_DIR to this checkout.
            helper = source / "scripts/deploy/native_build_platform.sh"
            helper.parent.mkdir(parents=True)
            helper.write_text((SCRIPT.parent / helper.name).read_text())
            (source / "docker").mkdir()
            (source / "config").mkdir()
            (source / "docker/docker-compose.product-sites.yml").write_text("services: {}\n")
            (source / "docker/docker-compose.caddy.yml").write_text("services: {}\n")
            (source / "config/cloud_gateway_service.env").write_text("TEST_VALUE=fixture\n")
            (source / ".gitignore").write_text("config/product_sites_gateway.env\n")
        commit(source, "initial")
        remote = remotes / f"{name}.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(source), str(remote)], check=True)
        git(source, "remote", "add", "origin", str(remote))
        subprocess.run(["git", "clone", "-q", "--branch", "main", str(remote), str(workspace / name)], check=True)
        sources[name] = source
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "flock": "exit 0\n",
        "docker": '''printf '%s ' "$@" >> "$DOCKER_CALLS"
printf '\\n' >> "$DOCKER_CALLS"
if [[ "${FAIL_BUILD:-0}" == 1 && " $* " == *" build "* ]]; then exit 17; fi
if [[ "${FAIL_NGINX:-0}" == 1 && " $* " == *" nginx -t "* ]]; then exit 19; fi
''',
    }.items():
        target = bin_dir / name
        target.write_text("#!/usr/bin/env bash\n" + body)
        target.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "WORKSPACE_DIR": str(workspace),
        "CLOUD_DIR": str(workspace / "cloud"),
        "DEPLOY_LOG_DIR": str(tmp_path / "logs"),
        "DEPLOY_LOCK_FILE": str(tmp_path / "update.lock"),
        "PRODUCT_DEPLOY_LOCK": str(tmp_path / "products.lock"),
        "PRODUCT_SITES_REVISION_FILE": str(tmp_path / "deployed-revisions"),
        "DOCKER_CALLS": str(tmp_path / "docker-calls"),
    }
    return workspace, sources, env


def run(deployment, *args, script=SCRIPT):
    return subprocess.run(["bash", str(script), *args], env=deployment[2], text=True, capture_output=True)


def advance(deployment, name):
    source = deployment[1][name]
    (source / "content.txt").write_text("updated\n")
    revision = commit(source, "update")
    git(source, "push", "-q", "origin", "main")
    return revision


def docker_calls(deployment):
    path = Path(deployment[2]["DOCKER_CALLS"])
    return path.read_text() if path.exists() else ""


def test_scoped_update_advances_all_three_detached_releases(deployment):
    workspace, _, env = deployment
    revisions = {}
    for name in SITES:
        git(workspace / name, "checkout", "-q", "--detach")
        revisions[name] = advance(deployment, name)
    result = run(deployment, "--product-sites")
    assert result.returncode == 0, result.stdout + result.stderr
    manifest = Path(env["PRODUCT_SITES_REVISION_FILE"]).read_text()
    for name, revision in revisions.items():
        assert git(workspace / name, "branch", "--show-current") == "main"
        assert git(workspace / name, "rev-parse", "HEAD") == revision
        assert f"{name} {revision}\n" in manifest
    calls = docker_calls(deployment)
    assert all(service in calls for service in FRONTENDS)
    assert "cloud-edge-under-test" in calls
    assert "caddy validate" in calls
    assert "cloud-platform" not in calls
    assert "cloud-strategy-studio-service" not in calls
    assert "algo-trader" not in calls


def test_dirty_frontend_stops_before_docker_or_overwriting_files(deployment):
    path = deployment[0] / "edge-under-test/content.txt"
    path.write_text("local unpublished edits\n")
    result = run(deployment, "--product-sites")
    assert result.returncode != 0
    assert "dirty edge-under-test" in result.stdout + result.stderr
    assert path.read_text() == "local unpublished edits\n"
    assert docker_calls(deployment) == ""


def test_unpublished_frontend_commit_is_not_replaced(deployment):
    path = deployment[0] / "setup-atlas"
    (path / "local.txt").write_text("keep me\n")
    revision = commit(path, "unpublished local work")
    result = run(deployment, "--product-sites")
    assert result.returncode != 0
    assert "commits outside origin/main" in result.stdout + result.stderr
    assert git(path, "rev-parse", "HEAD") == revision
    assert docker_calls(deployment) == ""


def test_scoped_dry_run_does_not_fetch_checkout_deploy_or_record(deployment):
    workspace, _, env = deployment
    before = {name: git(workspace / name, "rev-parse", "HEAD") for name in ("cloud", *SITES)}
    refs_before = {name: git(workspace / name, "rev-parse", "origin/main") for name in ("cloud", *SITES)}
    for name in ("cloud", *SITES):
        advance(deployment, name)
    result = run(deployment, "--dry-run", "--product-sites")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Would verify three website responses" in result.stdout + result.stderr
    for name in before:
        assert git(workspace / name, "rev-parse", "HEAD") == before[name]
        assert git(workspace / name, "rev-parse", "origin/main") == refs_before[name]
    assert docker_calls(deployment) == ""
    assert not Path(env["PRODUCT_SITES_REVISION_FILE"]).exists()
    assert not (workspace / "cloud/config/product_sites_gateway.env").exists()


@pytest.mark.parametrize("failure", ["FAIL_BUILD", "FAIL_NGINX"])
def test_failed_deploy_preserves_previous_release_for_retry(deployment, failure):
    result = run(deployment, "--product-sites")
    assert result.returncode == 0, result.stdout + result.stderr
    manifest = Path(deployment[2]["PRODUCT_SITES_REVISION_FILE"])
    previous = manifest.read_text()
    revision = advance(deployment, "edge-under-test")
    deployment[2][failure] = "1"
    result = run(deployment, "--product-sites")
    assert result.returncode != 0
    assert manifest.read_text() == previous
    deployment[2].pop(failure)
    result = run(deployment, "--product-sites", "--skip-git")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"edge-under-test {revision}" in manifest.read_text()


def test_cloud_update_recreates_adapters_for_bind_mounted_sources(deployment):
    assert run(deployment, "--product-sites").returncode == 0
    Path(deployment[2]["DOCKER_CALLS"]).write_text("")
    advance(deployment, "cloud")
    result = run(deployment, "--product-sites")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "up -d --force-recreate cloud-edge-under-test cloud-setup-atlas cloud-product-gateway" in docker_calls(deployment)


def test_regular_update_handles_frontend_change_without_core_restart(deployment, tmp_path):
    assert run(deployment, "--product-sites").returncode == 0
    cloud = deployment[0] / "cloud"
    env = deployment[2]
    # Other deployment dependencies remain unchanged. Keep the real main(),
    # Git updater, product builder, change detection and release recording.
    for key in ("ROOT_DIR", "SDK_DIR", "IB_DIR", "WEBSITE_DIR"):
        env[key] = str(cloud)
    env["WEBSITE_BRANCH"] = "main"
    env["SDK_IMAGE_REVISION_FILE"] = str(tmp_path / "sdk-revision")
    env["STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE"] = str(tmp_path / "sdk-fingerprint")
    Path(env["SDK_IMAGE_REVISION_FILE"]).write_text(git(cloud, "rev-parse", "HEAD"))
    Path(env["STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE"]).write_text("unchanged")
    source = SCRIPT.read_text().rsplit('main "$@"', 1)[0]
    source += '''
ensure_external_repo_links() { :; }
refresh_deploy_entrypoint() { :; }
update_root_submodules() { :; }
submodule_state() { :; }
install_runtime_log_prune_task() { :; }
verify_all_submodules() { :; }
strategy_studio_dependency_fingerprint() { printf unchanged; }
frontend_dependency_images_changed() { return 1; }
deploy_cloud() { echo CORE_RESTART >> "$DOCKER_CALLS"; }
main "$@"
'''
    script = tmp_path / "regular-update.sh"
    script.write_text(source)
    revision = advance(deployment, "broyustudio")
    Path(env["DOCKER_CALLS"]).write_text("")
    result = run(deployment, script=script)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = docker_calls(deployment)
    assert "build cloud-broyustudio-site cloud-edge-site cloud-setup-site" in calls
    assert "up -d --no-deps cloud-broyustudio-site cloud-edge-site cloud-setup-site" in calls
    assert "CORE_RESTART" not in calls
    assert "system prune" not in calls
    assert "--force-recreate" not in calls
    assert f"broyustudio {revision}" in Path(env["PRODUCT_SITES_REVISION_FILE"]).read_text()
    Path(env["DOCKER_CALLS"]).write_text("")
    result = run(deployment, script=script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "build" not in docker_calls(deployment)
    assert "No product website change" in result.stdout + result.stderr

