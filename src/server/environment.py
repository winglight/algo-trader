"""Utilities for loading backend server environment files."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Mapping

__all__ = [
    "ensure_server_env_loaded",
    "load_server_environment",
    "parse_env_file",
    "SERVER_ENV_PRIMARY_PATHS",
    "SERVER_ENV_FALLBACK_PATHS",
    "SCREENERS_ENV_PRIMARY_PATHS",
    "ROOT_ENV_PRIMARY_PATHS",
    "ROOT_ENV_FALLBACK_PATHS",
]


_MODULE_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_DIR = _MODULE_ROOT / "config"


def _cwd_config_dir() -> Path:
    return Path.cwd() / "config"


ROOT_ENV_PRIMARY_PATHS: tuple[Path, ...] = (
    Path.cwd() / ".env",
    _MODULE_ROOT / ".env",
)
ROOT_ENV_FALLBACK_PATHS: tuple[Path, ...] = (
    Path.cwd() / ".env.example",
    _MODULE_ROOT / ".env.example",
)

_SERVER_ENV_FILENAMES = ("server.env", "backend.env", "app.env")
_SERVER_ENV_EXAMPLE_FILENAMES = (
    "server.env.example",
    "backend.env.example",
    "app.env.example",
)


def _build_candidate_paths(*filenames: str) -> tuple[Path, ...]:
    paths: list[Path] = []
    config_dir = _cwd_config_dir()
    for name in filenames:
        paths.append(config_dir / name)
        paths.append(_CONFIG_DIR / name)
    return tuple(paths)


SERVER_ENV_PRIMARY_PATHS: tuple[Path, ...] = _build_candidate_paths(*_SERVER_ENV_FILENAMES)
SERVER_ENV_FALLBACK_PATHS: tuple[Path, ...] = _build_candidate_paths(
    *_SERVER_ENV_EXAMPLE_FILENAMES
)
SCREENERS_ENV_PRIMARY_PATHS: tuple[Path, ...] = _build_candidate_paths(
    "screeners_service.env"
)
_SCREENERS_GATEWAY_KEYS = frozenset(
    {"SCREENERS_ENABLED", "SCREENERS_ADMIN_PREVIEW_ENABLED", "SCREENERS_GATEWAY_SHARED_SECRET"}
)


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv-style file into a dictionary."""

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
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
        except FileNotFoundError:  # pragma: no cover - defensive
            resolved = path
        if resolved in seen:
            continue
        seen.add(resolved)
        if path.exists():
            existing.append(path)
    return existing


def load_server_environment(
    *,
    root_primary_paths: Iterable[Path] | None = None,
    root_fallback_paths: Iterable[Path] | None = None,
    server_primary_paths: Iterable[Path] | None = None,
    server_fallback_paths: Iterable[Path] | None = None,
    screeners_primary_paths: Iterable[Path] | None = None,
) -> dict[str, dict[str, str]]:
    """Load backend environment configuration files into ``os.environ``.

    Returns a mapping of file paths to their parsed key-value dictionaries to
    aid diagnostics during startup and testing.
    """

    loaded: dict[str, dict[str, str]] = {}

    root_primary_paths = root_primary_paths or ROOT_ENV_PRIMARY_PATHS
    root_fallback_paths = root_fallback_paths or ROOT_ENV_FALLBACK_PATHS
    server_primary_paths = server_primary_paths or SERVER_ENV_PRIMARY_PATHS
    server_fallback_paths = server_fallback_paths or SERVER_ENV_FALLBACK_PATHS
    screeners_primary_paths = screeners_primary_paths or SCREENERS_ENV_PRIMARY_PATHS

    for path in _existing_paths(root_primary_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=True)
        loaded[str(path)] = values

    for path in _existing_paths(root_fallback_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=False)
        loaded.setdefault(str(path), values)

    for path in _existing_paths(server_primary_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=True)
        loaded[str(path)] = values

    for path in _existing_paths(server_fallback_paths):
        values = parse_env_file(path)
        _apply_env(values, overwrite=False)
        loaded.setdefault(str(path), values)

    # The API Gateway and Screeners service authenticate with one shared
    # secret. The root .env intentionally contains an empty placeholder, so
    # load only the shared gateway fields from the service-specific file last.
    for path in _existing_paths(screeners_primary_paths):
        values = parse_env_file(path)
        gateway_values = {
            key: value for key, value in values.items() if key in _SCREENERS_GATEWAY_KEYS
        }
        _apply_env(gateway_values, overwrite=True)
        loaded.setdefault(str(path), values)

    return loaded


_ENV_LOADED = False


def ensure_server_env_loaded() -> None:
    """Load backend environment configuration files once per process."""

    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_server_environment()
    _ENV_LOADED = True
