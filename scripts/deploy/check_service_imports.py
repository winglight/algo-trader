#!/usr/bin/env python3
"""Reject implementation imports across service boundaries before image builds."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import shlex

SERVICE_OWNERS = {
    "options_service": "options",
    "server": "backend", "indicator_library": "backend",
    "account": "account", "orders": "orders", "market_data": "market-data",
    "risk_service": "risk", "strategy_spec_service": "strategy-spec",
    "audit_service": "audit", "screeners": "screeners",
    "ml_inference_runtime": "ml-inference-runtime",
    "broker_runner": "broker-runner", "broker_adapters": "broker-runner", "ib": "broker-runner",
}


RETIRED_PACKAGES = frozenset({
    "ai", "ai_model_ops", "news_service", "strategy_service", "strategy", "strategies",
    "dom", "sim_service", "optimizer_service", "strategy_studio_service", "agents_service", "llm",
})

def is_retired_import(module: str) -> bool:
    return module.startswith("src.") and module.split(".")[1] in RETIRED_PACKAGES


ENV_GENERATOR_OWNERS = {
    "generate_account_env.py": "account", "generate_orders_env.py": "orders",
    "generate_market_data_env.py": "market-data", "generate_risk_env.py": "risk",
    "generate_strategy_spec_service_env.py": "strategy-spec",
    "generate_audit_service_env.py": "audit", "generate_screeners_env.py": "screeners",
    "generate_broker_runner_env.py": "broker-runner",
}
LEGACY_SHARED_MODULES = (
    "src.risk", "src.market_data.storage", "src.market_data.pricing",
    "src.strategy.types", "src.strategy.schedule", "src.strategy.base",
    "src.broker_runner.execution_settings",
)


def imported_modules(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module
        elif isinstance(node, ast.Import):
            for name in node.names:
                yield node.lineno, name.name
        elif isinstance(node, ast.Call) and node.args:
            function = node.func
            if ((isinstance(function, ast.Name) and function.id in {"import_module", "__import__"})
                or (isinstance(function, ast.Attribute) and function.attr == "import_module")):
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    yield node.lineno, arg.value


def violations(source_root: Path, sdk_root: Path) -> list[str]:
    problems = []
    for path in sorted(source_root.rglob("*.py")):
        package = path.relative_to(source_root).parts[0]
        owner = SERVICE_OWNERS.get(package)
        for line, module in imported_modules(path):
            if is_retired_import(module):
                problems.append(f"{path}:{line}: imports retired local module: {module}")
                continue
            target = SERVICE_OWNERS.get(module.removeprefix("src.").split(".")[0])
            if owner and target and owner != target:
                problems.append(f"{path.relative_to(source_root)}:{line}: {owner} imports {target}: {module}")
    # Build/startup generators are consumers too, even though they live outside src.
    scripts_root = source_root.parent / "scripts"
    for path in sorted(scripts_root.rglob("*.py")):
        owner = ENV_GENERATOR_OWNERS.get(path.name) if path.parent.name == "env" else None
        for line, module in imported_modules(path):
            if is_retired_import(module):
                problems.append(f"{path}:{line}: imports retired local module: {module}")
                continue
            if any(module == legacy or module.startswith(legacy + ".") for legacy in LEGACY_SHARED_MODULES):
                problems.append(f"{path.relative_to(source_root.parent)}:{line}: script imports moved shared code: {module}")
                continue
            target = SERVICE_OWNERS.get(module.removeprefix("src.").split(".")[0])
            if owner and target and owner != target:
                problems.append(f"{path.relative_to(source_root.parent)}:{line}: {owner} env generator imports {target}: {module}")
    for path in sorted(sdk_root.rglob("*.py")):
        for line, module in imported_modules(path):
            if module.startswith("src.") or module.split(".")[0] in SERVICE_OWNERS:
                problems.append(f"{path}:{line}: shared SDK imports application code: {module}")
    return problems


def docker_copy_violations(project: Path) -> list[str]:
    """Catch stale local COPY paths before starting expensive image builds."""
    problems = []
    for dockerfile in sorted((project / "docker").glob("Dockerfile*")):
        for number, line in enumerate(dockerfile.read_text().splitlines(), 1):
            if not line.lstrip().upper().startswith("COPY "):
                continue
            parts = shlex.split(line, comments=True)
            # Stage and named-context sources are not in the main context.
            if any(part.startswith("--from=") for part in parts[1:]):
                continue
            sources = [part for part in parts[1:-1] if not part.startswith("--")]
            for source in sources:
                if not any(project.glob(source)):
                    problems.append(
                        f"{dockerfile.relative_to(project)}:{number}: COPY source does not exist: {source}"
                    )
    return problems


def main() -> int:
    project = Path(__file__).resolve().parents[2]
    sdk_package = Path(os.environ.get("ATI_SHARED_SDK_DIR", str(project / "packages" / "ati-shared-sdk")))
    sdk = sdk_package / "src" / "ati_shared_sdk" / "common"
    if not sdk.is_dir():
        print(f"Shared SDK common package not found: {sdk}")
        return 1
    problems = violations(project / "src", sdk)
    problems.extend(docker_copy_violations(project))
    if problems:
        print("Service import or Docker source violations:\n" + "\n".join(problems))
        return 1
    print("Service import boundaries and Docker COPY sources validated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
