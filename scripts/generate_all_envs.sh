#!/usr/bin/env python3
"""Run all environment generation scripts."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
from typing import Iterable

DEFAULT_GENERATORS: tuple[str, ...] = (
    "generate_root_env.py",
    "generate_ai_model_ops_env.py",
    "generate_news_service_env.py",
    "generate_account_env.py",
    "generate_market_data_env.py",
    "generate_optimizer_env.py",
    "generate_orders_env.py",
    "generate_risk_env.py",
    "generate_strategy_env.py",
)


def _run_generators(generator_scripts: Iterable[str]) -> None:
    script_dir = pathlib.Path(__file__).resolve().parent
    python_executable = sys.executable
    # Client IDs increase by 10 per service to avoid accidental reuse:
    # Account=10, Market Data=20, Optimizer=30, Orders=40, Risk=50, Strategy=60.
    client_id_mapping = {
        "generate_account_env.py": 10,
        "generate_market_data_env.py": 20,
        "generate_optimizer_env.py": 30,
        "generate_orders_env.py": 40,
        "generate_risk_env.py": 50,
        "generate_strategy_env.py": 60,
    }

    for script_name in generator_scripts:
        script_path = script_dir / script_name
        if not script_path.exists():
            raise FileNotFoundError(f"Cannot find generator script: {script_path}")
        print(f"Running {script_name}...")
        env = os.environ.copy()
        if script_name in client_id_mapping:
            env["IB_CLIENT_ID"] = str(client_id_mapping[script_name])
        subprocess.run(
            [python_executable, str(script_path), "--overwrite"],
            check=True,
            env=env,
        )

    print(f"Environment files generated in {script_dir.parent / 'config'}")


def main(args: list[str]) -> None:
    if args:
        generators = tuple(args)
    else:
        generators = DEFAULT_GENERATORS

    _run_generators(generators)


if __name__ == "__main__":
    main(sys.argv[1:])
