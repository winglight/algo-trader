#!/usr/bin/env python3
"""Build the four local Options wheels and retain their exact source/lock set."""

import argparse
from email.parser import BytesParser
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
WORKSPACE = ROOT.parent
REPOSITORIES = {
    "local": ROOT,
    "adapters": ROOT / "adapters",
    "local_frontend": ROOT / "frontend",
    "shared_sdk": WORKSPACE / "ati-shared-sdk",
    "cloud": WORKSPACE / "cloud",
    "public": WORKSPACE / "algo-trader-ib",
    "orchestrator": WORKSPACE / "ati-worker-orchestrator",
}
PACKAGES = (
    ROOT / "packages/broker-sdk",
    WORKSPACE / "ati-shared-sdk",
    ROOT / "adapters/packages/alpaca-paper",
    ROOT / "adapters/packages/ibkr-paper",
)


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def checksum(path):
    return sha256(path.read_bytes()).hexdigest()


def feature_manifest():
    """Retain checked-in defaults, never installed credentials or activation."""
    sources = {
        "options": (ROOT / "config/options_service.env.example", ("ATI_OPTIONS_NEW_ENTRY_ENABLED",)),
        "risk": (ROOT / "config/risk_service.env.example", ("ATI_OPTIONS_NEW_ENTRY_ENABLED", "RISK_OPTIONS_GUARDIAN_ENABLED")),
        "orders": (ROOT / "config/orders_service.env.example", ("ORDERS_OPTIONS_DISPATCH_ENABLED",)),
        "ui": (ROOT / ".env.example", ("VITE_OPTIONS_UI_ENABLED",)),
        "runner": (ROOT / "config/broker_runner_service.env.example", ("BROKER_RUNNER_OPTIONS_CERTIFICATES", "BROKER_RUNNER_OPTIONS_CALENDAR_RULES")),
        "studio": (WORKSPACE / "cloud/config/strategy_studio_service.env.example", ("STRATEGY_STUDIO_OPTION_EXPERIMENT_BACKEND", "STRATEGY_STUDIO_OPTION_EXPERIMENT_DISPATCH_ENABLED")),
    }
    defaults, hashes = {}, {}
    for name, (path, keys) in sources.items():
        values = dict(re.findall(r"^([A-Z][A-Z0-9_]*)=(.*)$", path.read_text(), re.M))
        defaults[name] = {}
        hashes[name] = checksum(path)
        for key in keys:
            if key not in values:
                raise ValueError(f"Missing reviewed feature default: {name}/{key}")
            value = values[key].strip().strip("\"'")
            if key.endswith("_ENABLED"):
                if value not in {"true", "false"}:
                    raise ValueError(f"Feature default must be true or false: {key}")
                defaults[name][key] = value == "true"
            elif key.endswith(("_CERTIFICATES", "_RULES")):
                parsed = json.loads(value)
                if parsed != []:
                    raise ValueError(f"Example must not enable reviewed account scopes: {key}")
                defaults[name][key] = parsed
            else:
                if value not in {"disabled", "orchestrator"}:
                    raise ValueError(f"Unsupported experiment backend default: {value}")
                defaults[name][key] = value
    return dict(scope="CHECKED_IN_CONFIGURATION_DEFAULTS", defaults=defaults,
                configuration_example_sha256=hashes, runtime_activation_proven=False)


def source_set(allow_dirty):
    result = {}
    for name, path in REPOSITORIES.items():
        dirty = bool(git(path, "status", "--porcelain"))
        if dirty and not allow_dirty:
            raise ValueError(f"{name} has uncommitted changes; commit the verified stage first")
        result[name] = dict(commit=git(path, "rev-parse", "HEAD"),
                            branch=git(path, "branch", "--show-current"), dirty=dirty)
    pinned = json.loads((WORKSPACE / "cloud/config/repositories/ati-worker-orchestrator.lock.json").read_text())
    if result["orchestrator"]["commit"] != pinned["commit"]:
        raise ValueError("Orchestrator HEAD differs from the existing Cloud repository lock")
    return result


def build(output, allow_dirty=False):
    if sys.version_info[:2] != (3, 11):
        raise ValueError("The local Options lock requires Python 3.11")
    if (sys.platform, platform.machine()) != ("darwin", "arm64"):
        raise ValueError("This validated local lock targets macOS arm64; resolve another target explicitly")
    sources = source_set(allow_dirty)
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Use an empty artifact directory to avoid mixing source versions")
    wheelhouse = output / "wheels"
    wheelhouse.mkdir()
    wheels = []
    for package in PACKAGES:
        project = tomllib.loads((package / "pyproject.toml").read_text())["project"]
        # Pin timestamps to this package's last source change, so a documentation
        # or tooling commit does not change otherwise identical wheel bytes.
        env = {**os.environ, "SOURCE_DATE_EPOCH": git(package, "log", "-1", "--format=%ct", "--", "."),
               "UV_NO_INDEX": "1"}
        subprocess.run(["uv", "build", "--wheel", "--no-build-isolation", "--python", sys.executable,
                        "--out-dir", str(wheelhouse), str(package)], check=True, env=env)
        expected = project["name"].replace("-", "_") + "-" + project["version"] + "-"
        found = list(wheelhouse.glob(expected + "*.whl"))
        if len(found) != 1:
            raise ValueError(f"Expected one wheel for {project['name']}")
        wheel = found[0]
        with ZipFile(wheel) as archive:
            metadata = BytesParser().parsebytes(archive.read(next(name for name in archive.namelist()
                if name.endswith(".dist-info/METADATA"))))
        if (metadata["Name"], metadata["Version"]) != (project["name"], project["version"]):
            raise ValueError("Wheel metadata differs from the source project")
        wheels.append(dict(name=project["name"], version=project["version"],
                           file="wheels/" + wheel.name, sha256=checksum(wheel)))
    # Reject source changes during the build, including a changed submodule.
    if source_set(allow_dirty) != sources:
        raise ValueError("Repository state changed during the build; discard this artifact directory")
    paths = {
        "local_python": ROOT / "requirements-options.lock",
        "local_requirements": ROOT / "requirements.txt",
        "local_lock_input": ROOT / "requirements-options.in",
        "shared_package": WORKSPACE / "ati-shared-sdk/pyproject.toml",
        "cloud_python": WORKSPACE / "cloud/backend/uv.lock",
        "local_ui": ROOT / "frontend-options/package-lock.json",
        "main_ui": ROOT / "frontend/package-lock.json",
        "studio_ui": WORKSPACE / "cloud/frontend-studio/package-lock.json",
        "platform_ui": WORKSPACE / "cloud/frontend/package-lock.json",
    }
    schemas = {}
    for name, path in (("local", ROOT / "data/algo_trader.sql"),
                       ("public", WORKSPACE / "algo-trader-ib/algo_trader.sql"),
                       ("cloud", WORKSPACE / "cloud/data/cloud_platform.sql")):
        text = path.read_text()
        version = re.search(r"ATI_OPTIONS_SCHEMA_VERSION:\s*(\d+)", text)
        schemas[name] = dict(sha256=checksum(path), options_schema_version=int(version[1]) if version else None,
            initialization_blocks=re.findall(r"ATI_OPTIONS_V9_([A-Z0-9_]+)_BEGIN", text))
    shutil.copyfile(paths["local_python"], output / "requirements-options.lock")
    wheel_lock = output / "requirements-wheels.lock"
    wheel_lock.write_text("".join(f"./{item['file']} --hash=sha256:{item['sha256']}\n" for item in wheels))
    manifest = dict(schema_version="options-local-artifacts/1", scope="LOCAL_ENGINEERING",
        repositories=sources, wheels=wheels, locks={name: checksum(path) for name, path in paths.items()},
        wheel_lock_sha256=checksum(wheel_lock), schemas=schemas,
        runtime=dict(python=platform.python_version(), platform=sys.platform, machine=platform.machine()),
        feature_manifest=feature_manifest(),
        options_protocol="options/1.0", image_digests=[], public_options_images=False,
        certified_broker_account_scopes=[], execution_authority=False, production_release_ready=False)
    (output / "options-release-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(f"Built {len(wheels)} local wheels; manifest: {output / 'options-release-manifest.json'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-dirty", action="store_true", help="Engineering inspection only; retain dirty flags")
    args = parser.parse_args()
    build(args.output.resolve(), args.allow_dirty)


if __name__ == "__main__":
    main()
