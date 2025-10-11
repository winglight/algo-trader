#!/usr/bin/env python3
"""Synchronise service environment files with shared connection settings."""

from __future__ import annotations

import argparse
import shutil
from collections import OrderedDict
from pathlib import Path
from typing import Iterable, Mapping

ROOT_DIR = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT_DIR / "config"
DEFAULT_SERVICES = (
    "orders",
    "market_data",
    "risk",
    "optimizer",
    "strategy",
)
SHARED_PREFIXES = ("IB_", "MARIADB_", "REDIS_")


def _load_env_values(path: Path) -> OrderedDict[str, str]:
    values: OrderedDict[str, str] = OrderedDict()
    if not path.exists():
        return values

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _shared_connection_values(env: Mapping[str, str]) -> OrderedDict[str, str]:
    shared: OrderedDict[str, str] = OrderedDict()
    for key, value in env.items():
        if any(key.startswith(prefix) for prefix in SHARED_PREFIXES):
            shared[key] = value
    return shared


def _update_shared_settings(path: Path, shared: Mapping[str, str]) -> None:
    if not shared:
        return

    lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    updated_lines: list[str] = []

    for line in lines:
        stripped = line.lstrip()
        if "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0]
            if key in shared:
                updated_lines.append(f"{key}={shared[key]}")
                seen.add(key)
                continue
        updated_lines.append(line)

    missing = [key for key in shared if key not in seen]
    if missing:
        if updated_lines and updated_lines[-1].strip():
            updated_lines.append("")
        updated_lines.append("# Shared connection settings copied from project .env")
        for key in missing:
            updated_lines.append(f"{key}={shared[key]}")

    path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")


def _sync_service(service: str, *, overwrite: bool, shared: Mapping[str, str]) -> Path:
    template = CONFIG_DIR / f"{service}.env.example"
    if not template.exists():
        raise SystemExit(f"Missing template for service '{service}': {template}")

    destination = ROOT_DIR / f".env.{service}"
    if destination.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {destination}. Use --overwrite to replace it."
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template, destination)
    _update_shared_settings(destination, shared)
    return destination


def main(argv: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "services",
        nargs="*",
        choices=DEFAULT_SERVICES,
        default=DEFAULT_SERVICES,
        help="Services to synchronise (default: all services)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing .env.<service> files if present",
    )
    args = parser.parse_args(argv)

    root_env = ROOT_DIR / ".env"
    fallback_env = ROOT_DIR / ".env.example"
    source_env = root_env if root_env.exists() else fallback_env
    if not source_env.exists():
        raise SystemExit("No .env or .env.example file found at project root")

    env_values = _load_env_values(source_env)
    shared = _shared_connection_values(env_values)

    if not shared:
        raise SystemExit(
            "No shared connection settings found in .env/.env.example for prefixes: "
            + ", ".join(SHARED_PREFIXES)
        )

    for service in args.services:
        path = _sync_service(service, overwrite=args.overwrite, shared=shared)
        print(f"Updated {path}")


if __name__ == "__main__":
    main()
