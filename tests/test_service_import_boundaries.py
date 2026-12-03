"""Exercise the service boundary and the source layout shipped in public images."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SDK = (ROOT / "packages/ati-shared-sdk").resolve()
_spec = importlib.util.spec_from_file_location("service_import_check", ROOT / "scripts/run/check_service_imports.py")
_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_check)


def test_runtime_services_do_not_import_other_service_implementations():
    assert _check.violations(ROOT / "src", SDK / "src/ati_shared_sdk/common") == []


def test_all_dockerfiles_copy_existing_local_sources():
    assert _check.docker_copy_violations(ROOT) == []


def test_docker_source_check_rejects_deleted_sources_and_unmatched_globs(tmp_path):
    docker = tmp_path / "docker"
    docker.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    (config / "service.env.example").touch()
    (docker / "Dockerfile.market_data").write_text(
        "FROM base\n"
        "COPY src/dom ./src/dom\n"
        "COPY config/*.env.example ./config/\n"
        "COPY scripts/missing*.py ./scripts/\n"
        "COPY --from=ati_shared_sdk . ./packages/ati-shared-sdk\n"
        "COPY --from=build /wheelhouse /tmp/wheelhouse\n"
    )

    failures = _check.docker_copy_violations(tmp_path)

    assert failures == [
        "docker/Dockerfile.market_data:2: COPY source does not exist: src/dom",
        "docker/Dockerfile.market_data:4: COPY source does not exist: scripts/missing*.py",
    ]


def test_boundary_check_rejects_nested_and_dynamic_imports(tmp_path):
    source = tmp_path / "src"
    (source / "strategy_spec_service").mkdir(parents=True)
    (source / "strategy_spec_service/service.py").write_text(
        'def load():\n    from src.orders.performance_attribution import allocate_order\n'
        '    return import_module("src.account.service")\n'
    )
    failures = _check.violations(source, tmp_path / "sdk")
    assert len(failures) == 2
    assert "orders" in failures[0]
    assert "account" in failures[1]


IMAGES = [
    ("Dockerfile", "server"),
    ("Dockerfile.orders", "orders"),
    ("Dockerfile.account", "account"), ("Dockerfile.market_data", "market_data"),
    ("Dockerfile.broker_runner", "broker_runner"), ("Dockerfile.risk", "risk_service"),
    ("Dockerfile.strategy-spec-service", "strategy_spec_service"),
    ("Dockerfile.copilot-service", "copilot_service"),
    ("Dockerfile.audit-service", "audit_service"),
    ("Dockerfile.screeners", "screeners"),
]


@pytest.mark.parametrize("dockerfile,package", IMAGES)
def test_image_build_steps_and_application_import_with_only_packaged_source(tmp_path, dockerfile, package):
    env = {**os.environ, "DOCKER_CONTAINER": "1", "PYTHONPATH": os.pathsep.join([
        str(tmp_path), str(SDK / "src"), str(ROOT / "packages/broker-sdk/src"),
        *[str(Path(item).resolve()) for item in sys.path if item and Path(item).is_dir()
          and not Path(item).resolve().is_relative_to(ROOT.parent)],
    ])}
    executed_generators = set()

    def run_python(arguments, step):
        completed = subprocess.run(
            [sys.executable, *arguments], cwd=tmp_path, env=env,
            capture_output=True, text=True, timeout=45,
        )
        assert completed.returncode == 0, f"{dockerfile}: {step}\n{completed.stdout}{completed.stderr}"

    # Preserve Dockerfile order: cleanup changes the source before the env RUN.
    # Execute only repository Python build scripts, never pip or shell RUNs.
    for line in (ROOT / "docker" / dockerfile).read_text().splitlines():
        if line.strip().startswith("RUN python ./"):
            arguments = shlex.split(line)[2:]
            if arguments[0] == "./cleanup_source.py":
                arguments.append(str(tmp_path / "src"))
            run_python(arguments, line)
            if arguments[0].startswith("./scripts/env/generate_"):
                executed_generators.add(Path(arguments[0]).name)
            continue
        if not line.strip().startswith("COPY "):
            continue
        parts = shlex.split(line)
        if parts[1].startswith("--"):
            continue
        destination = parts[-1].removeprefix("./").removeprefix("/app/")
        if destination.startswith("/"):
            continue
        target = tmp_path / destination
        for pattern in parts[1:-1]:
            sources = list(ROOT.glob(pattern))
            assert sources, f"{dockerfile}: COPY source does not exist: {pattern}"
            for source in sources:
                if source.is_dir():
                    shutil.copytree(source, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
                else:
                    if destination.endswith("/") or len(parts) > 3 or "*" in pattern:
                        target.mkdir(parents=True, exist_ok=True)
                        output = target / source.name
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        output = target
                    shutil.copy2(source, output)

    # Managed services generate their env on first startup rather than build.
    for generator in sorted((tmp_path / "scripts/env").glob("generate_*env.py")):
        if generator.name in executed_generators:
            continue
        output = tmp_path / "config" / (generator.stem + ".env")
        run_python([str(generator), "--output", str(output), "--overwrite"], f"startup env generator: {generator.name}")
        assert output.is_file()
    if package == "risk_service":
        assert not (tmp_path / "src/risk").exists()
        assert (tmp_path / "config/risk_service.env").is_file()
    if package == "copilot_service":
        run_python(["-c", "from src.copilot_service.bootstrap import create_runtime"], "runtime import")
    else:
        run_python(["-c", f"from src.{package}.application import create_app; assert callable(create_app)"], "application import")
    if package == "orders":
        run_python(["-c", """
from src.orders.performance_service import PerformanceScopeError
error = PerformanceScopeError('ACCOUNT_SCOPE_UNVERIFIED', 'ACCOUNT_UNBOUND')
assert error.detail == {
    'code': 'ACCOUNT_SCOPE_UNVERIFIED', 'reason': 'ACCOUNT_UNBOUND',
    'message': 'ACCOUNT_SCOPE_UNVERIFIED: ACCOUNT_UNBOUND',
}
"""], "daily metrics account scope diagnostics")
    if package == "broker_runner":
        run_python(["-c", """
from src.broker_runner.performance_scope import PerformanceAccountScopeError
error = PerformanceAccountScopeError('ACCOUNT_SCOPE_UNVERIFIED', 'ACCOUNT_UNBOUND')
assert error.status_code == 409
assert error.detail['reason'] == 'ACCOUNT_UNBOUND'
"""], "persisted account scope diagnostics")


def test_compatibility_imports_preserve_shared_class_identity():
    from src.risk.models import RiskAction as legacy_action
    from src.risk import RiskAction as legacy_export
    from ati_shared_sdk.common.risk.models import RiskAction
    from src.orders.models import OrderType as legacy_order_type
    from ati_shared_sdk.common.orders import OrderType
    assert legacy_action is legacy_export is RiskAction
    assert legacy_order_type is OrderType


def test_boundary_check_includes_build_and_startup_env_generators(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    scripts = tmp_path / "scripts/env"
    scripts.mkdir(parents=True)
    (scripts / "generate_risk_env.py").write_text("from src.risk.config import load_risk_settings\n")
    (scripts / "generate_strategy_spec_service_env.py").write_text("from src.market_data.config import load_market_data_example_defaults\n")
    failures = _check.violations(source, tmp_path / "sdk")
    assert len(failures) == 2
    assert any("moved shared code: src.risk.config" in failure for failure in failures)
    assert any("strategy-spec env generator imports market-data" in failure for failure in failures)


@pytest.mark.parametrize("module", ["src.strategy_service.client", "src.news_service.api", "src.ai.inference", "src.sim_service.application"])
def test_boundary_check_rejects_retired_modules_from_helpers(tmp_path, module):
    source = tmp_path / "src"
    source.mkdir()
    (source / "helper.py").write_text(f"import {module}\n")
    failures = _check.violations(source, tmp_path / "sdk")
    assert len(failures) == 1
    assert "retired local module" in failures[0]


def test_public_image_excludes_private_operations_helpers():
    dockerfile = (ROOT / "docker/Dockerfile").read_text()
    for filename in ("service_watchdog.py", "watchdog_events.py", "studio_worker_desired.py"):
        assert not (ROOT / "tools" / filename).exists()
        assert filename not in dockerfile
    for filename in ("docker-compose.yml", "docker-compose.ghcr.yml"):
        assert "  service-watchdog:" not in (ROOT / "docker" / filename).read_text()
