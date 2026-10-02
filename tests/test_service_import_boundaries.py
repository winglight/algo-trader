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
_spec = importlib.util.spec_from_file_location("service_import_check", ROOT / "scripts/deploy/check_service_imports.py")
_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_check)


def test_runtime_services_do_not_import_other_service_implementations():
    assert _check.violations(ROOT / "src", SDK / "src/ati_shared_sdk/common") == []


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
    ("Dockerfile", "server"), ("Dockerfile.orders", "orders"),
    ("Dockerfile.account", "account"), ("Dockerfile.market_data", "market_data"),
    ("Dockerfile.broker_runner", "broker_runner"), ("Dockerfile.risk", "risk_service"),
    ("Dockerfile.strategy-spec-service", "strategy_spec_service"),
    ("Dockerfile.strategy", "strategy_service"), ("Dockerfile.audit-service", "audit_service"),
    ("Dockerfile.screeners", "screeners"),
]


@pytest.mark.parametrize("dockerfile,package", IMAGES)
def test_image_application_imports_with_only_its_packaged_source(tmp_path, dockerfile, package):
    for line in (ROOT / "docker" / dockerfile).read_text().splitlines():
        if not line.strip().startswith("COPY "):
            continue
        parts = shlex.split(line)
        if not parts or parts[0] != "COPY" or parts[1].startswith("--"):
            continue
        destination = parts[-1].removeprefix("./").removeprefix("/app/")
        if destination.startswith("/"):
            continue
        target = tmp_path / destination
        for pattern in parts[1:-1]:
            for source in ROOT.glob(pattern):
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
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([
        str(tmp_path), str(SDK / "src"), str(ROOT / "packages/broker-sdk/src"),
        *[str(Path(item).resolve()) for item in sys.path if item and Path(item).is_dir()
          and not Path(item).resolve().is_relative_to(ROOT.parent)],
    ])}
    completed = subprocess.run(
        [sys.executable, "-c", f"from src.{package}.application import create_app; assert callable(create_app)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_compatibility_imports_preserve_shared_class_identity():
    from src.risk.models import RiskAction as legacy_action
    from src.risk import RiskAction as legacy_export
    from ati_shared_sdk.common.risk.models import RiskAction
    from src.orders.models import OrderType as legacy_order_type
    from ati_shared_sdk.common.orders import OrderType
    from src.strategy.base import BaseStrategy as legacy_base
    from ati_shared_sdk.common.strategy.base import BaseStrategy
    assert legacy_action is legacy_export is RiskAction
    assert legacy_order_type is OrderType
    assert legacy_base is BaseStrategy
