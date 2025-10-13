#!/usr/bin/env python3
"""Generate environment files for all services.

This script intentionally uses a Python interpreter so it can be executed via
``python scripts/generate_all_envs.sh`` without raising a syntax error.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
from typing import Iterable


DEFAULT_GENERATORS: tuple[str, ...] = (
    "generate_account_env.py",
    "generate_market_data_env.py",
    "generate_optimizer_env.py",
    "generate_orders_env.py",
    "generate_risk_env.py",
    "generate_strategy_env.py",
)


def _run_generators(generator_scripts: Iterable[str]) -> None:
    script_dir = pathlib.Path(__file__).resolve().parent
    project_root = script_dir.parent
    python_executable = sys.executable

    for script_name in generator_scripts:
        script_path = script_dir / script_name
        if not script_path.exists():
            raise FileNotFoundError(f"Cannot find generator script: {script_path}")
        print(f"Running {script_name}...")
        subprocess.run([python_executable, str(script_path), "--overwrite"], check=True)

    print(f"Environment files generated in {project_root / 'config'}")


def main(args: list[str]) -> None:
    if args:
        generators = tuple(args)
    else:
        generators = DEFAULT_GENERATORS

    _run_generators(generators)


if __name__ == "__main__":
    main(sys.argv[1:])
