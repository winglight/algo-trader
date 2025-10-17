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

ENV_OUTPUT_PATHS: tuple[pathlib.Path, ...] = (
    pathlib.Path("config/account.env"),
    pathlib.Path("config/market_data_service.env"),
    pathlib.Path("config/optimizer_service.env"),
    pathlib.Path("config/orders_service.env"),
    pathlib.Path("config/risk_service.env"),
    pathlib.Path("config/strategy_service.env"),
)

_IB_SETTING_KEYS: tuple[str, ...] = (
    "IB_CLIENT_ID",
    "IB_CONNECT_TIMEOUT",
    "IB_READ_ONLY",
    "IB_ACCOUNT",
    "IB_MARKET_DATA_DEPTH_ROWS",
    "IB_MARKET_DATA_QUEUE_SIZE",
)

_ORDERS_ROOT_KEYS: tuple[str, ...] = (
    "ORDERS_SERVICE_URL",
    "ORDERS_SERVICE_TIMEOUT",
)

_ORDERS_REDIS_ROOT_KEYS: tuple[str, ...] = (
    "ORDERS_REDIS_CHANNEL_PREFIX",
    "ORDERS_REDIS_STATUS_CHANNEL",
    "ORDERS_REDIS_FILL_CHANNEL",
)

_MARKET_DATA_ROOT_KEYS: tuple[str, ...] = (
    "MARKET_DATA_SERVICE_URL",
    "MARKET_DATA_SERVICE_TIMEOUT",
)


def _extract_values(path: pathlib.Path, keys: Iterable[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if not raw_line or raw_line.lstrip().startswith("#"):
            continue
        key, sep, value = raw_line.partition("=")
        key = key.strip()
        if not sep or key not in keys:
            continue
        values[key] = value.strip()
    return values


def _apply_replacements(path: pathlib.Path, replacements: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    updated = False

    existing_keys = {line.split("=", 1)[0].strip() for line in lines if "=" in line}

    for index, line in enumerate(lines):
        if "=" not in line:
            continue
        key, _, _ = line.partition("=")
        key = key.strip()
        if key in replacements:
            new_line = f"{key}={replacements[key]}"
            if new_line != line:
                lines[index] = new_line
                updated = True

    missing_keys = [key for key in replacements if key not in existing_keys]
    for key in missing_keys:
        lines.append(f"{key}={replacements[key]}")
        updated = True

    if updated:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _copy_ib_settings(project_root: pathlib.Path, env_paths: Iterable[pathlib.Path]) -> None:
    for relative_path in env_paths:
        env_path = project_root / relative_path
        if not env_path.exists():
            continue
        example_path = env_path.with_suffix(env_path.suffix + ".example")
        if not example_path.exists():
            continue
        replacements = _extract_values(example_path, _IB_SETTING_KEYS)
        if not replacements:
            continue
        _apply_replacements(env_path, replacements)


def _load_root_env_values(
    project_root: pathlib.Path, keys: Iterable[str]
) -> dict[str, str]:
    env_path = project_root / ".env"
    if not env_path.exists():
        return {}
    return _extract_values(env_path, keys)


def _apply_strategy_orders_settings(project_root: pathlib.Path) -> None:
    strategy_env_path = project_root / "config/strategy_service.env"
    if not strategy_env_path.exists():
        return

    root_values = _load_root_env_values(project_root, _ORDERS_ROOT_KEYS)
    if not root_values:
        return

    replacements: dict[str, str] = {}
    orders_base_url = root_values.get("ORDERS_SERVICE_URL", "").strip()
    if orders_base_url:
        replacements["STRATEGY_ORDERS_BASE_URL"] = orders_base_url

    orders_timeout = root_values.get("ORDERS_SERVICE_TIMEOUT", "").strip()
    if orders_timeout:
        replacements["STRATEGY_ORDERS_TIMEOUT"] = orders_timeout

    if replacements:
        _apply_replacements(strategy_env_path, replacements)


def _apply_strategy_orders_channels(project_root: pathlib.Path) -> None:
    strategy_env_path = project_root / "config/strategy_service.env"
    if not strategy_env_path.exists():
        return

    root_values = _load_root_env_values(project_root, _ORDERS_REDIS_ROOT_KEYS)
    if not root_values:
        return

    replacements: dict[str, str] = {}

    channel_prefix = root_values.get("ORDERS_REDIS_CHANNEL_PREFIX", "").strip()
    if channel_prefix:
        replacements["STRATEGY_ORDERS_CHANNEL_PREFIX"] = channel_prefix

    status_channel = root_values.get("ORDERS_REDIS_STATUS_CHANNEL", "").strip()
    if status_channel:
        replacements["STRATEGY_ORDERS_STATUS_CHANNEL"] = status_channel

    fill_channel = root_values.get("ORDERS_REDIS_FILL_CHANNEL", "").strip()
    if fill_channel:
        replacements["STRATEGY_ORDERS_FILL_CHANNEL"] = fill_channel

    if replacements:
        _apply_replacements(strategy_env_path, replacements)


def _apply_risk_market_data_settings(project_root: pathlib.Path) -> None:
    risk_env_path = project_root / "config/risk_service.env"
    if not risk_env_path.exists():
        return

    root_values = _load_root_env_values(project_root, _MARKET_DATA_ROOT_KEYS)
    if not root_values:
        return

    replacements: dict[str, str] = {}
    market_base_url = root_values.get("MARKET_DATA_SERVICE_URL", "").strip()
    if market_base_url:
        replacements["RISK_MARKET_DATA_BASE_URL"] = market_base_url

    market_timeout = root_values.get("MARKET_DATA_SERVICE_TIMEOUT", "").strip()
    if market_timeout:
        replacements["RISK_MARKET_DATA_TIMEOUT"] = market_timeout

    if replacements:
        _apply_replacements(risk_env_path, replacements)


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
    _copy_ib_settings(project_root, ENV_OUTPUT_PATHS)
    _apply_strategy_orders_settings(project_root)
    _apply_strategy_orders_channels(project_root)
    _apply_risk_market_data_settings(project_root)


def main(args: list[str]) -> None:
    if args:
        generators = tuple(args)
    else:
        generators = DEFAULT_GENERATORS

    _run_generators(generators)


if __name__ == "__main__":
    main(sys.argv[1:])
