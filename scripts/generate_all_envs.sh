#!/usr/bin/env python3
"""Run all environment generation scripts and prepare YAML configs."""

from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
from typing import Iterable

DEFAULT_GENERATORS: tuple[str, ...] = (
    "generate_root_env.py",
    "generate_account_env.py",
    "generate_market_data_env.py",
    "generate_optimizer_env.py",
    "generate_orders_env.py",
    "generate_risk_env.py",
    "generate_strategy_env.py",
)


def _run_generators(generator_scripts: Iterable[str], overwrite: bool) -> None:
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
        command = [python_executable, str(script_path)]
        if overwrite:
            command.append("--overwrite")
        subprocess.run(command, check=True, env=env)

    print(f"Environment files generated in {script_dir.parent / 'config'}")


def _copy_yaml_templates(overwrite: bool) -> None:
    script_dir = pathlib.Path(__file__).resolve().parent
    config_dir = script_dir.parent / "config"
    templates = (
        ("ai_model_ops.yml.example", "ai_model_ops.yml"),
        ("news_service.yml.example", "news_service.yml"),
        ("integration.yml.example", "integration.yml"),
    )

    for example_name, target_name in templates:
        example_path = config_dir / example_name
        target_path = config_dir / target_name

        if not example_path.exists():
            print(f"Warning: missing template {example_path}")
            continue

        if target_path.exists() and not overwrite:
            print(f"Skipping existing config {target_path} (use --overwrite to replace)")
            continue

        shutil.copy2(example_path, target_path)
        print(f"Copied {example_name} -> {target_name}")


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Run all environment generation scripts and copy YAML configs from their "
            "*.example templates."
        )
    )
    parser.add_argument(
        "--overwrite",
        dest="overwrite",
        action="store_true",
        help="Overwrite existing environment and YAML config files.",
    )
    parser.add_argument(
        "--no-overwrite",
        dest="overwrite",
        action="store_false",
        help="Skip copying when the target file already exists.",
    )
    parser.set_defaults(overwrite=True)
    parser.add_argument(
        "generators",
        nargs="*",
        help="Specific generator scripts to run (defaults to all supported scripts).",
    )

    args = parser.parse_args(argv)

    if args.generators:
        generators = tuple(args.generators)
    else:
        generators = DEFAULT_GENERATORS

    _run_generators(generators, overwrite=args.overwrite)
    _copy_yaml_templates(overwrite=args.overwrite)


if __name__ == "__main__":
    main(sys.argv[1:])
