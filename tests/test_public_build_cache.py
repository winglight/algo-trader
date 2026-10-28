"""Release inputs and cleanup must preserve reusable multi-platform builds."""
from __future__ import annotations

import re
import os
import shlex
import subprocess
import sys
from pathlib import Path
from string import Template
import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("machine,expected", [("x86_64", "linux/amd64"), ("aarch64", "linux/arm64")])
def test_shared_base_build_is_native_without_installing_emulation(
    tmp_path: Path, machine: str, expected: str,
) -> None:
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    commands = {
        "uname": 'printf "%s\\n" "$TEST_MACHINE"\n',
        "gh": 'if [ "$1" = api ]; then echo fixture-owner; fi\nexit 0\n',
        "docker": 'printf "%s\\n" "$*" >> "$TEST_CALLS"\n',
    }
    for name, body in commands.items():
        command = binary / name
        command.write_text("#!/bin/sh\n" + body)
        command.chmod(0o755)
    env = {**os.environ, "PATH": f"{binary}:{os.environ['PATH']}",
           "TEST_MACHINE": machine, "TEST_CALLS": str(calls)}
    env.pop("PLATFORMS", None)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/deploy/build_and_push_base.sh"), "--tag", "fixture"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    commands = calls.read_text().splitlines()
    builds = [line for line in commands if line.startswith("buildx build ")]
    assert len(builds) == 1
    assert f"--platform {expected} " in builds[0]
    assert not any("binfmt" in line or "--privileged" in line for line in commands)


def test_python_base_is_pinned_to_a_manifest_digest() -> None:
    source = (ROOT / "docker/Dockerfile.base").read_text()
    base = next(line for line in source.splitlines() if line.startswith("FROM "))
    assert re.fullmatch(r"FROM python:3\.11\.18-slim-bookworm@sha256:[0-9a-f]{64} AS base", base)


def test_pip_cache_locks_do_not_overlap_between_target_architectures() -> None:
    cache_ids = {"amd64": set(), "arm64": set()}
    cached_files = set()
    for dockerfile in (ROOT / "docker").glob("Dockerfile*"):
        if not dockerfile.is_file():
            continue
        stage_args = set()
        for number, line in enumerate(dockerfile.read_text().splitlines(), 1):
            if line.startswith("FROM "):
                stage_args = set()
            elif line.startswith("ARG "):
                stage_args.add(line.split()[1].split("=", 1)[0])
            elif line.startswith("RUN "):
                for options in re.findall(r"--mount=([^\s]+)", line):
                    mount = dict(part.split("=", 1) for part in options.split(","))
                    if mount.get("type") != "cache" or mount.get("target") != "/root/.cache/pip":
                        continue
                    cached_files.add(dockerfile.name)
                    cache_id = mount.get("id", mount["target"])
                    # BuildKit's automatic args must be redeclared inside each
                    # stage before a RUN can expand them, including broker's
                    # independent wheel-builder and runtime stages.
                    variables = set(re.findall(r"\$\{(\w+)\}", cache_id))
                    assert variables <= stage_args, f"{dockerfile.name}:{number}: cache args out of scope"
                    for arch in cache_ids:
                        cache_ids[arch].add(Template(cache_id).substitute(TARGETARCH=arch))
    assert cached_files >= {
        "Dockerfile.base", "Dockerfile", "Dockerfile.account", "Dockerfile.orders",
        "Dockerfile.market_data", "Dockerfile.risk", "Dockerfile.broker_runner",
        "Dockerfile.options-service",
    }
    assert cache_ids["amd64"].isdisjoint(cache_ids["arm64"])


def test_base_pip_installs_use_the_persistent_cache() -> None:
    source = (ROOT / "docker/Dockerfile.base").read_text()
    for instruction in source.replace("\\\n", " ").splitlines():
        if instruction.startswith("RUN ") and "pip install" in instruction:
            assert "--mount=type=cache," in instruction
            assert "--no-cache-dir" not in instruction


def test_base_registry_dependencies_cannot_fall_back_to_source_builds() -> None:
    source = (ROOT / "docker/Dockerfile.base").read_text().replace("\\\n", " ")
    registry_install = next(part for line in source.splitlines() if line.startswith("RUN ")
                            for part in line.split("&&") if "-r requirements.txt" in part)
    assert "--only-binary=:all:" in registry_install
    # 0.2.10 has no CPython 3.11 Linux ARM64 wheel and took 26 minutes to
    # compile under QEMU. Keep the wheel-capable pin shared by every image.
    lock = (ROOT / "requirements-options.lock").read_text()
    assert re.search(r"^asyncmy==0\.2\.16\s", lock, re.M)


def test_release_version_does_not_invalidate_dependency_install_layers() -> None:
    for filename, dependency in [("Dockerfile", "python -m pip install"),
                                 ("Dockerfile.frontend", "npm ci")]:
        source = (ROOT / "docker" / filename).read_text()
        # An ARG is implicitly part of every later RUN's environment, even if
        # the shell command never mentions it. Bumping only APP_VERSION must
        # not change the dependency-install layer's cache key.
        assert source.index("ARG APP_VERSION=") > source.index(dependency), filename


def test_base_and_services_generate_identical_runtime_constraints(tmp_path: Path) -> None:
    lock = (ROOT / "requirements-options.lock").read_text()
    lock_path = tmp_path / "requirements-options.lock"
    lock_path.write_text(lock)
    output = tmp_path / "constraints.txt"
    expected = [line.split()[0] for line in lock.splitlines()
                if re.match(r"^[A-Za-z0-9_.-]+==", line)]
    assert expected
    for name in ["Dockerfile.base", "Dockerfile", "Dockerfile.account",
                 "Dockerfile.orders", "Dockerfile.market_data", "Dockerfile.risk",
                 "Dockerfile.broker_runner", "Dockerfile.options-service"]:
        source = (ROOT / "docker" / name).read_text().replace("\\\n", " ")
        programs = [shlex.split(line) for line in source.splitlines()
                    if line.startswith("RUN ") and "write_text" in line
                    and "options-runtime-constraints.txt" in line]
        assert len(programs) == 1, name
        program = programs[0][programs[0].index("-c") + 1]
        program = program.replace("/tmp/requirements-options.lock", str(lock_path)).replace(
            "/tmp/options-runtime-constraints.txt", str(output)
        )
        subprocess.run([sys.executable, "-c", program], check=True)
        assert output.read_text().splitlines() == expected, name
    # Every base install must honor the same constraints as the service installs.
    source = (ROOT / "docker/Dockerfile.base").read_text().replace("\\\n", " ")
    installs = [part for line in source.splitlines() if line.startswith("RUN ")
                for part in line.split("&&") if "pip install" in part]
    assert installs
    assert all("--constraint /tmp/options-runtime-constraints.txt" in part for part in installs)


def test_broker_application_and_sdk_changes_do_not_invalidate_adapter_install() -> None:
    source = (ROOT / "docker/Dockerfile.broker_runner").read_text()
    runtime = source.split("AS broker-runner-base", 1)[1]
    adapter_install = runtime.index("RUN python -m pip install")
    sdk_copy = runtime.index("COPY --from=ati_shared_sdk")
    sdk_install = runtime.index("--constraint /tmp/options-runtime-constraints.txt")
    application_copy = runtime.index("COPY src/")
    assert adapter_install < sdk_copy < sdk_install < application_copy


def test_base_fingerprint_tracks_build_inputs_not_application_or_timestamps(tmp_path: Path) -> None:
    (tmp_path / "docker").mkdir()
    package = tmp_path / "packages/broker-sdk"
    package.mkdir(parents=True)
    (tmp_path / "docker/Dockerfile.base").write_text(
        "FROM python:3.11-slim\nCOPY requirements.txt ./\n"
        "COPY requirements-options.lock /tmp/lock\nCOPY packages/broker-sdk /sdk\n"
    )
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("numpy>=1.26\n")
    lock = tmp_path / "requirements-options.lock"
    lock.write_text("numpy==2.3.4\n")
    (package / "pyproject.toml").write_text("[project]\nname='broker-sdk'\n")

    def fingerprint(platforms="linux/amd64,linux/arm64"):
        return subprocess.check_output(
            [sys.executable, str(ROOT / "scripts/deploy/public_base_fingerprint.py"),
             "--project", str(tmp_path), "--platforms", platforms], text=True,
        ).strip()

    initial = fingerprint()
    assert fingerprint("linux/arm64,linux/amd64") == initial
    assert fingerprint("linux/amd64") != initial
    (tmp_path / "app.py").write_text("new application version\n")
    requirements.touch()
    assert fingerprint() == initial
    for path, content in [(requirements, "numpy>=2\n"), (lock, "numpy==2.4.0\n"),
                          (package / "new.py", "changed protocol\n")]:
        before = fingerprint()
        path.write_text(content)
        assert fingerprint() != before
    before = fingerprint()
    (package / "new.py").chmod(0o755)
    assert fingerprint() != before


def test_successful_release_cleanup_keeps_build_cache() -> None:
    source = (ROOT / "scripts/deploy/weekly_public_release.sh").read_text()
    cleanup = source.split('set_release_stage "cleanup"\n', 1)[1].split(
        'echo "Removing rotated logs', 1
    )[0]
    result = subprocess.run(
        ["bash", "-c", 'set -euo pipefail\ndocker() { printf "DOCKER %s\\n" "$*"; }\n' + cleanup],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert [line for line in result.stdout.splitlines() if line.startswith("DOCKER ")] == [
        "DOCKER image prune --all --force"
    ]
