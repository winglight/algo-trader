import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/deploy/weekly_public_release.sh"
BUILD_SCRIPT = ROOT / "scripts/deploy/build_and_push_public_images.sh"
BACKEND_DOCKERFILE = ROOT / "docker/Dockerfile"
PUBLIC_SETUP_SCRIPT = ROOT / "public/setup_and_run.sh"
PUBLIC_SCHEMA = ROOT / "public/algo_trader.sql"


def test_weekly_release_script_has_image_and_runtime_health_gates() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "git -C \"$repo\" pull --ff-only origin main" in source
    assert "submodule update --init --recursive --checkout" in source
    assert "submodule status --recursive | grep -Eq '^[-+U]'" in source
    assert "from src.server.application import create_app" in source
    assert "from tools.service_watchdog import main as watchdog_main" in source
    assert "from tools.watchdog_events import WatchdogEvents" in source
    assert "assert callable(watchdog_main)" in source
    assert "from src.strategy_spec_service.application import create_app" in source
    assert "from src.strategy_service.application import create_app" not in source
    assert "from src.audit_service.application import create_app" in source
    assert "from src.orders.performance_service import PerformanceScopeError" in source
    assert "from src.broker_runner.performance_scope import PerformanceAccountScopeError" in source
    assert source.index("PerformanceScopeError('ACCOUNT_SCOPE_UNVERIFIED', 'ACCOUNT_UNBOUND')") < source.index('set_release_stage "installer"')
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
    assert "set -euo pipefail" in source
    assert "trap stop_on_error ERR" in source
    assert "print_error" in source
    assert "Public release stopped during" in source
    assert "rollback_application_services" not in source
    assert "run_public_installer_with_retry" not in source
    assert "start_and_validate_release_with_retry" not in source
    assert source.count('bash "${PUBLIC_SOURCE_DIR}/scripts/install.sh" --non-interactive --update') == 1
    assert "release_stage" in source
    assert "release_reason" in source
    assert "log_file=" in source
    assert "retry_command=" in source
    assert "bash -o pipefail -c" in source
    assert "normalize_log_directory_permissions" in source
    assert 'find "$log_dir" -xdev -type d ! -writable' in source
    assert 'sudo -n find "$log_dir" -xdev -type d -exec chown' in source
    assert "release remains healthy" not in source
    assert '"$BUILD_SCRIPT" --owner "$OWNER" --version "$next_version" --platforms "$(native_build_platform)"' in source
    assert "load_app_settings().version == '${next_version}'" in source
    assert source.index('validate_all_services "$next_version"') < source.index(
        "Recorded validated running version"
    )


def test_weekly_release_normalizes_clean_submodule_drift_before_parent_pull() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    sync_sequence = source.split('echo "Synchronizing release source repositories..."', 1)[
        1
    ].split('current_version="$(read_current_version)"', 1)[0]

    normalize = "sync_project_submodules"
    pull_parent = 'sync_repository "$PROJECT_ROOT" "Algo Trader"'

    assert sync_sequence.count(normalize) == 2
    assert sync_sequence.index(normalize) < sync_sequence.index(pull_parent)
    assert sync_sequence.rindex(normalize) > sync_sequence.index(pull_parent)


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


def test_public_release_builds_and_validates_audit_and_screeners() -> None:
    release_source = SCRIPT.read_text(encoding="utf-8")
    build_source = BUILD_SCRIPT.read_text(encoding="utf-8")
    audit_dockerfile = (ROOT / "docker/Dockerfile.audit-service").read_text(
        encoding="utf-8"
    )

    assert '"audit-service|docker/Dockerfile.audit-service"' in build_source
    assert '"screeners-service|docker/Dockerfile.screeners"' in build_source
    assert "  audit-service\n" in release_source
    assert "  screeners-service\n" in release_source
    assert "COPY docker/start_managed_service.sh" in audit_dockerfile
    assert "COPY src/server ./src/server" not in audit_dockerfile
    assert "COPY --from=ati_shared_sdk" in audit_dockerfile
    assert "ARG BASE_IMAGE=" in audit_dockerfile


def test_broker_runner_image_exposes_app_as_an_import_root() -> None:
    dockerfile = (ROOT / "docker/Dockerfile.broker_runner").read_text(encoding="utf-8")

    assert "ENV PYTHONPATH=/app:/app/packages/ati-shared-sdk/src:/app/src" in dockerfile


def test_public_schema_uses_writable_singleton_guard_for_mariadb_11() -> None:
    source = PUBLIC_SCHEMA.read_text(encoding="utf-8")
    profile_table = source.split("CREATE TABLE IF NOT EXISTS broker_adapter_profiles", 1)[1].split(
        "CREATE TABLE IF NOT EXISTS broker_adapter_profile_secrets",
        1,
    )[0]

    assert "singleton_adapter_type VARCHAR(64) NULL" in profile_table
    assert "GENERATED ALWAYS" not in profile_table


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


def test_weekly_release_prints_preflight_errors_in_red(tmp_path: Path) -> None:
    version_file = tmp_path / "version"
    version_file.write_text("not-a-version\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(SCRIPT), "--show-next-version"],
        cwd=ROOT,
        env={**os.environ, "ATI_PUBLIC_VERSION_FILE": str(version_file)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "\x1b[31mERROR:" in result.stderr
    assert "Invalid version" in result.stderr


def test_weekly_release_supports_ssh_safe_detached_execution() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "--detach) start_detached" in source
    assert "--status) show_status" in source
    assert "--follow) follow_release" in source
    assert "nohup setsid env" in source
    assert "ATI_PUBLIC_RELEASE_LOG_FILE" in source
    assert "PID_FILE=" in source
    assert 'retry_command=%s' in source
    assert '"${SCRIPT_PATH} --detach"' in source


def test_weekly_release_status_does_not_start_a_release(tmp_path: Path) -> None:
    status_file = tmp_path / "status"
    pid_file = tmp_path / "pid"
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    status_file.write_text(
        "status=success\nversion=1.2.3\nstage=completed\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", str(SCRIPT), "--status"],
        cwd=ROOT,
        env={
            **os.environ,
            "ATI_PUBLIC_RELEASE_STATUS_FILE": str(status_file),
            "ATI_PUBLIC_RELEASE_PID_FILE": str(pid_file),
            "ATI_PUBLIC_RELEASE_LOG_DIR": str(log_dir),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "running=no" in result.stdout
    assert "status=success" in result.stdout
    assert "version=1.2.3" in result.stdout


def test_weekly_release_reports_disappeared_worker(tmp_path: Path) -> None:
    status = tmp_path / "status"
    status.write_text("status=running\nstage=build_images\nreason=release in progress\n")
    result = subprocess.run(
        ["bash", str(SCRIPT), "--status"],
        env={**os.environ, "ATI_PUBLIC_RELEASE_STATUS_FILE": str(status),
             "ATI_PUBLIC_RELEASE_PID_FILE": str(tmp_path / "missing-pid"),
             "ATI_PUBLIC_RELEASE_LOG_DIR": str(tmp_path)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0
    assert "status=interrupted" in result.stdout
    assert "stage=build_images" in result.stdout


@pytest.mark.parametrize("failure", ["health", "command"])
def test_weekly_release_status_preserves_validation_failure(tmp_path: Path, failure: str) -> None:
    source = SCRIPT.read_text()
    # Execute the real status/trap and health functions without running a release.
    functions = "write_status() {" + source.split("write_status() {", 1)[1].split(
        "trap write_status EXIT", 1
    )[0]
    functions += "wait_for_service() {" + source.split("wait_for_service() {", 1)[1].split(
        "validate_running_version() {", 1
    )[0]
    status = tmp_path / "status"
    script = '''
set -eEuo pipefail
release_stage=runtime_validation
release_version=0.1.55
release_started_at=test
release_failure_detail=""
release_reason="release command exited before completion"
print_error() { printf '%s\\n' "$*" >&2; }
sleep() { :; }
docker() {
  case "$1" in
    inspect) echo 'restarting|11' ;;
    logs) echo "ModuleNotFoundError: No module named 'tools.studio_worker_desired'" >&2 ;;
    *) return 1 ;;
  esac
}
'''
    command = (
        "validate_all_services() { "
        "wait_for_service algo-trader-service-watchdog 8110 /watchdog/collect/healthz || return 1; "
        "}\nvalidate_all_services"
        if failure == "health" else "false"
    )
    result = subprocess.run(
        ["bash", "-c", script + functions + '\ntrap write_status EXIT\ntrap stop_on_error ERR\n' + command],
        env={**os.environ, "STATUS_FILE": str(status), "PID_FILE": str(tmp_path / "pid"),
             "SCRIPT_PATH": str(SCRIPT), "RELEASE_LOG_FILE": str(tmp_path / "release.log")},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    state = status.read_text()
    assert "status=failed\n" in state
    assert "exit_code=1\n" in state
    assert "stage=runtime_validation\n" in state
    if failure == "health":
        assert "reason=Health check failed: algo-trader-service-watchdog (restarting|11)" in state
        assert "endpoint=http://127.0.0.1:8110/watchdog/collect/healthz" in state
        assert "ModuleNotFoundError" in result.stderr
    else:
        assert "reason=command failed at line" in state
        assert ": false\n" in state


def test_default_release_survives_launcher_session_hangup(tmp_path: Path) -> None:
    # Exercise the real launcher, replacing only the destructive release body.
    deploy_dir = tmp_path / "project/scripts/deploy"
    deploy_dir.mkdir(parents=True)
    worker = deploy_dir / SCRIPT.name
    worker.write_text(
        SCRIPT.read_text().split("for command_name in bash docker flock git tee;", 1)[0]
        + '\nprintf "%s\\n" "$$" > "$PID_FILE"\n'
        + 'sleep 2\necho worker-finished\nprintf "completed\\n" > "$TEST_COMPLETED"\n'
    )
    for helper in ("retry_network.sh", "native_build_platform.sh"):
        (deploy_dir / helper).write_text((SCRIPT.parent / helper).read_text())
    pid_file = tmp_path / "pid"
    completed = tmp_path / "completed"
    log = tmp_path / "release.log"
    launcher = subprocess.Popen(
        ["bash", str(worker)], start_new_session=True,
        env={**os.environ, "ATI_PUBLIC_RELEASE_PID_FILE": str(pid_file),
             "ATI_PUBLIC_RELEASE_LOG_FILE": str(log),
             "ATI_PUBLIC_RELEASE_LOG_DIR": str(tmp_path),
             "TEST_COMPLETED": str(completed)},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists(), log.read_text() if log.exists() else "No worker"
        os.killpg(launcher.pid, signal.SIGHUP)
        launcher.wait(timeout=5)
        while not completed.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert completed.read_text() == "completed\n"
        assert "worker-finished" in log.read_text()
    finally:
        if launcher.poll() is None:
            launcher.terminate()
            launcher.wait(timeout=5)


def test_network_retry_backoff_and_failure_exit_code(tmp_path: Path) -> None:
    helper = SCRIPT.parent / "retry_network.sh"
    installer_helper = ROOT / "public/scripts/installer_lib.sh"
    # Test both helpers, with fake transfers and sleep; no real network or wait.
    for source, function in [(helper, "retry_network"),
                             (installer_helper, "retry_image_transfer")]:
        for failures, expected_rc, expected_calls in [(2, 0, 3), (9, 23, 4)]:
            count = tmp_path / "count"
            waits = tmp_path / "waits"
            count.write_text("0")
            waits.write_text("")
            script = '''
set -euo pipefail
source "$1"
sleep() { echo "$1" >> "$TEST_WAITS"; }
transfer() {
  local count
  count=$(cat "$TEST_COUNT")
  count=$((count + 1))
  echo "$count" > "$TEST_COUNT"
  [ "$1" = "image with spaces" ] || return 99
  if [ "$count" -le "$TEST_FAILURES" ]; then return 23; fi
}
'''
            invocation = (f'{function} "transfer" transfer "image with spaces"'
                          if function == "retry_network"
                          else f'{function} transfer "image with spaces"')
            result = subprocess.run(
                ["bash", "-c", script + invocation + '\necho gate-passed\n', "test", str(source)],
                env={**os.environ, "TEST_COUNT": str(count), "TEST_WAITS": str(waits),
                     "TEST_FAILURES": str(failures), "ATI_RELEASE_RETRY_ATTEMPTS": "4",
                     "ATI_RELEASE_RETRY_DELAY_SECONDS": "1"},
                capture_output=True, text=True, check=False,
            )
            assert result.returncode == expected_rc, result.stderr
            assert int(count.read_text()) == expected_calls
            assert waits.read_text().splitlines() == ["1", "2", "4"][:expected_calls - 1]
            assert ("gate-passed" in result.stdout) == (expected_rc == 0)


@pytest.mark.parametrize("always_fail", [False, True])
def test_build_retries_only_the_failed_image(tmp_path: Path, always_fail: bool) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    failed_once = tmp_path / "failed-once"
    docker = bin_dir / "docker"
    docker.write_text('''#!/usr/bin/env bash
if [ "$1 $2" = "buildx build" ]; then
  printf '%s\\n' "$*" >> "$TEST_CALLS"
  if [[ "$*" == *Dockerfile.frontend* ]] && { [ "$TEST_ALWAYS_FAIL" = 1 ] || [ ! -e "$TEST_FAILED_ONCE" ]; }; then
    touch "$TEST_FAILED_ONCE"
    exit 23
  fi
fi
''')
    docker.chmod(0o755)
    gh = bin_dir / "gh"
    gh.write_text("#!/usr/bin/env bash\nexit 1\n")
    gh.chmod(0o755)
    result = subprocess.run(
        ["bash", str(BUILD_SCRIPT), "--version", "1.2.3", "--no-prune", "--load"],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
             "TEST_CALLS": str(calls), "TEST_FAILED_ONCE": str(failed_once),
             "TEST_ALWAYS_FAIL": "1" if always_fail else "0",
             "BUILDER_NAME": "algo-trader-builder",
             "ATI_RELEASE_RETRY_ATTEMPTS": "3", "ATI_RELEASE_RETRY_DELAY_SECONDS": "0"},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == (23 if always_fail else 0), result.stderr
    builds = calls.read_text().splitlines()
    assert len(builds) == (13 if always_fail else 12)  # Only frontend is retried.
    assert sum("-f docker/Dockerfile.base " in line for line in builds) == 1
    assert sum("-f docker/Dockerfile " in line for line in builds) == 1
    assert sum("-f docker/Dockerfile.frontend " in line for line in builds) == (3 if always_fail else 2)
    assert all("--builder algo-trader-builder " in line for line in builds)
    assert "Build finished: Build/push" in result.stdout
    assert f"frontend:1.2.3 status={'failed' if always_fail else 'success'} elapsed_seconds=" in result.stdout


@pytest.mark.parametrize("exists,bootstrap_rc", [(True, 0), (False, 0), (True, 17)])
def test_public_build_uses_the_requested_builder_without_switching_global_selection(
    tmp_path: Path, exists: bool, bootstrap_rc: int,
) -> None:
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    docker = binary / "docker"
    docker.write_text('''#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$TEST_CALLS"
if [ "$1 $2" = "buildx inspect" ]; then
  if [ "${4:-}" = "--bootstrap" ]; then exit "$TEST_BOOTSTRAP_RC"; fi
  exit "$TEST_INSPECT_RC"
fi
''')
    docker.chmod(0o755)
    gh = binary / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n")
    gh.chmod(0o755)
    result = subprocess.run(
        ["bash", str(BUILD_SCRIPT), "--version", "1.2.3", "--no-prune", "--load"],
        env={**os.environ, "PATH": f"{binary}:{os.environ['PATH']}",
             "BUILDER_NAME": "warm-cache-builder", "BUILDX_BUILDER": "unrelated-builder",
             "TEST_CALLS": str(calls), "TEST_INSPECT_RC": "0" if exists else "1",
             "TEST_BOOTSTRAP_RC": str(bootstrap_rc)},
        capture_output=True, text=True, check=False, timeout=30,
    )
    commands = calls.read_text().splitlines()
    assert result.returncode == bootstrap_rc, result.stdout + result.stderr
    assert "buildx inspect warm-cache-builder --bootstrap" in commands
    assert not any(line.startswith("buildx use ") or "--use" in line for line in commands)
    creates = [line for line in commands if line.startswith("buildx create ")]
    assert bool(creates) is not exists
    builds = [line for line in commands if line.startswith("buildx build ")]
    if bootstrap_rc:
        assert builds == []
    else:
        assert len(builds) == 11
        assert all("--builder warm-cache-builder " in line for line in builds)


@pytest.mark.parametrize("machine,platforms,expected", [
    ("x86_64", None, "linux/amd64"),
    ("aarch64", None, "linux/arm64"),
    ("x86_64", "linux/amd64,linux/arm64", "linux/amd64,linux/arm64"),
])
def test_unchanged_base_is_reused_across_release_versions(
    tmp_path: Path, machine: str, platforms: str | None, expected: str,
) -> None:
    binary = tmp_path / "bin"
    binary.mkdir()
    uname = binary / "uname"
    uname.write_text('#!/bin/sh\nprintf "%s\\n" "$TEST_MACHINE"\n')
    uname.chmod(0o755)
    calls = tmp_path / "calls"
    ready = tmp_path / "cache-ready"
    docker = binary / "docker"
    docker.write_text('''#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$TEST_CALLS"
if [ "$1 $2 ${3:-}" = "buildx imagetools inspect" ]; then
  [ -e "$TEST_CACHE_READY" ]; exit $?
fi
if [ "$1 $2" = "buildx build" ] && [[ "$*" == *"-f docker/Dockerfile.base "* ]]; then
  touch "$TEST_CACHE_READY"
fi
exit 0
''')
    docker.chmod(0o755)
    gh = binary / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n")
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{binary}:{os.environ['PATH']}",
           "TEST_CALLS": str(calls), "TEST_CACHE_READY": str(ready),
           "BUILDER_NAME": "algo-trader-builder", "TEST_MACHINE": machine}
    env.pop("PLATFORMS", None)
    runs = []
    for version in ("1.2.3", "1.2.4"):
        calls.write_text("")
        args = ["bash", str(BUILD_SCRIPT), "--version", version, "--no-prune"]
        if platforms:
            args += ["--platforms", platforms]
        result = subprocess.run(
            args,
            env=env, capture_output=True, text=True, check=False, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        runs.append(calls.read_text().splitlines())
    first, second = runs
    assert sum("-f docker/Dockerfile.base " in line for line in first) == 1
    assert not any("-f docker/Dockerfile.base " in line for line in second)
    cache_refs = set(re.findall(r"ghcr\.io/winglight/algo-trader/algo-trader-base:build-[a-f0-9]{64}",
                               "\n".join(first + second)))
    assert len(cache_refs) == 1
    base = cache_refs.pop()
    for run in runs:
        builds = [line for line in run if line.startswith("buildx build ")]
        assert all(f"--platform {expected} " in line for line in builds)
        if platforms is None:
            assert not any("--platform linux/amd64,linux/arm64" in line for line in builds)
        services = [line for line in run if line.startswith("buildx build ")
                    and "-f docker/Dockerfile.base " not in line
                    and "-f docker/Dockerfile.frontend " not in line]
        assert len(services) == 9
        assert all(f"--build-arg BASE_IMAGE={base} " in line for line in services)
    aliases = [line for line in second if line.startswith("buildx imagetools create ")]
    assert len(aliases) == 1
    assert "--prefer-index=false" in aliases[0]
    assert "-t ghcr.io/winglight/algo-trader/algo-trader-base:1.2.4 " in aliases[0]
    assert aliases[0].endswith(base)
    # Single-platform trading releases preserve Studio's separately managed base.
    latest = "-t ghcr.io/winglight/algo-trader/algo-trader-base:latest "
    assert any(latest in line for line in first) is bool(platforms)
    assert (latest in aliases[0]) is bool(platforms)
