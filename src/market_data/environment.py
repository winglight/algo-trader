"""Environment loader utilities for the Market Data service."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Mapping

__all__ = [
    "ensure_market_data_env_loaded",
    "load_market_data_environment",
    "parse_env_file",
    "ROOT_ENV_PRIMARY_PATHS",
    "ROOT_ENV_FALLBACK_PATHS",
    "MARKET_DATA_ENV_PRIMARY_PATHS",
    "MARKET_DATA_ENV_FALLBACK_PATHS",
]


_MODULE_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_DIR = _MODULE_ROOT / "config"


def _cwd_config_dir() -> Path:
    return Path.cwd() / "config"


def _root_env_primary_paths() -> tuple[Path, ...]:
    return (Path.cwd() / ".env", _MODULE_ROOT / ".env")


def _root_env_fallback_paths() -> tuple[Path, ...]:
    return (Path.cwd() / ".env.example", _MODULE_ROOT / ".env.example")


def _market_env_primary_paths() -> tuple[Path, ...]:
    config_dir = _cwd_config_dir()
    return (
        Path.cwd() / ".env.market_data",
        _MODULE_ROOT / ".env.market_data",
        config_dir / "market_data_service.env",
        _CONFIG_DIR / "market_data_service.env",
    )


def _market_env_fallback_paths() -> tuple[Path, ...]:
    config_dir = _cwd_config_dir()
    return (
        Path.cwd() / ".env.market_data.example",
        _MODULE_ROOT / ".env.market_data.example",
        config_dir / "market_data_service.env.example",
        _CONFIG_DIR / "market_data_service.env.example",
    )


ROOT_ENV_PRIMARY_PATHS: tuple[Path, ...] = _root_env_primary_paths()
ROOT_ENV_FALLBACK_PATHS: tuple[Path, ...] = _root_env_fallback_paths()
MARKET_DATA_ENV_PRIMARY_PATHS: tuple[Path, ...] = _market_env_primary_paths()
MARKET_DATA_ENV_FALLBACK_PATHS: tuple[Path, ...] = _market_env_fallback_paths()


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse dotenv-formatted key/value pairs from ``path``."""

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        if not key:
            continue
        if value and value[0] == value[-1] and value[0] in {"\"", "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def _apply_env(values: Mapping[str, str], *, overwrite: bool) -> None:
    for key, value in values.items():
        if overwrite or key not in os.environ:
            os.environ[key] = value


def _existing_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[Path] = set()
    existing: list[Path] = []
    for path in paths:
        try:
            resolved = path.resolve()
        except FileNotFoundError:  # pragma: no cover - defensive guard
            resolved = path
        if resolved in seen:
            continue
        seen.add(resolved)
        if path.exists():
            existing.append(path)
    return existing


def load_market_data_environment(
    *,
    root_primary_paths: Iterable[Path] | None = None,
    root_fallback_paths: Iterable[Path] | None = None,
    market_primary_paths: Iterable[Path] | None = None,
    market_fallback_paths: Iterable[Path] | None = None,
) -> dict[str, dict[str, str]]:
    """Load dotenv configuration for the Market Data service into ``os.environ``."""

    loaded: dict[str, dict[str, str]] = {}

    root_primary_paths = tuple(root_primary_paths or ROOT_ENV_PRIMARY_PATHS)
    root_fallback_paths = tuple(root_fallback_paths or ROOT_ENV_FALLBACK_PATHS)
    market_primary_paths = tuple(market_primary_paths or MARKET_DATA_ENV_PRIMARY_PATHS)
    market_fallback_paths = tuple(market_fallback_paths or MARKET_DATA_ENV_FALLBACK_PATHS)

    for path in _existing_paths(root_primary_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=True)
        loaded[str(path)] = values

    for path in _existing_paths(root_fallback_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=False)
        loaded.setdefault(str(path), values)

    for path in _existing_paths(market_primary_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=True)
        loaded[str(path)] = values

    for path in _existing_paths(market_fallback_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=False)
        loaded.setdefault(str(path), values)

    return loaded


_ENV_LOADED = False


def ensure_market_data_env_loaded() -> None:
    """Load market data environment files exactly once per process."""

    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_market_data_environment()
    _ENV_LOADED = True

