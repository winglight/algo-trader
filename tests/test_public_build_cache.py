"""Release inputs and cleanup must preserve reusable multi-platform builds."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from string import Template


ROOT = Path(__file__).resolve().parents[1]


def test_python_base_is_pinned_to_a_manifest_digest() -> None:
    source = (ROOT / "docker/Dockerfile.base").read_text()
    base = next(line for line in source.splitlines() if line.startswith("FROM "))
    assert re.fullmatch(r"FROM python:3\.11-slim@sha256:[0-9a-f]{64} AS base", base)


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


def test_release_version_does_not_invalidate_dependency_install_layers() -> None:
    for filename, dependency in [("Dockerfile", "python -m pip install"),
                                 ("Dockerfile.frontend", "npm ci")]:
        source = (ROOT / "docker" / filename).read_text()
        # An ARG is implicitly part of every later RUN's environment, even if
        # the shell command never mentions it. Bumping only APP_VERSION must
        # not change the dependency-install layer's cache key.
        assert source.index("ARG APP_VERSION=") > source.index(dependency), filename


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
