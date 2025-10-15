"""Shared helpers for environment generation scripts."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterable

ROOT_DIR = Path(__file__).resolve().parents[1]

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_SHARED_DEFAULTS: dict[str, str] = {
    "IB_GATEWAY_HOST": "127.0.0.1",
    "IB_GATEWAY_PORT": "4002",
    "REDIS_URL": "redis://127.0.0.1:6379/0",
    "MARIADB_URL": "mariadb://app_user:change_me@127.0.0.1:3306/algo_trader",
    "MARIADB_POOL_SIZE": "10",
    "MARIADB_MAX_OVERFLOW": "5",
    "MARIADB_POOL_RECYCLE": "1800",
    "MARIADB_RETRY_ATTEMPTS": "3",
    "MARIADB_RETRY_BASE_DELAY": "0.2",
    "LOG_DIR": "logs",
    "LOG_LEVEL": "WARNING",
    "LOG_STREAM": "1",
    "BACKFILL_QUEUE_NAME": "backfill",
}


def _strip_inline_comment(value: str) -> str:
    """Remove inline ``#`` comments while keeping literal hashes inside values."""

    if "#" not in value:
        return value

    result: list[str] = []
    quote: str | None = None
    escaped = False
    prev_char: str | None = None

    for char in value:
        if escaped:
            result.append(char)
            escaped = False
            prev_char = char
            continue

        if char == "\\" and quote is not None:
            result.append(char)
            escaped = True
            prev_char = char
            continue

        if char in {"'", '"'}:
            if quote == char:
                quote = None
            elif quote is None:
                quote = char
            result.append(char)
            prev_char = char
            continue

        if (
            char == "#"
            and quote is None
            and (prev_char is None or prev_char.isspace())
        ):
            break

        result.append(char)
        prev_char = char

    return "".join(result).rstrip()


def _parse_env_file(path: Path, *, keep_quotes: bool = False) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("\ufeff"):
            line = line.lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lstrip("\ufeff")
        if key.lower().startswith("export "):
            key = key[7:].strip()
        value = _strip_inline_comment(value).strip()
        if not key:
            continue
        if (
            not keep_quotes
            and value
            and value[0] == value[-1]
            and value[0] in {"\"", "'"}
        ):
            value = value[1:-1]
        values[key] = value
    return values


def _load_candidate_envs(*, keep_quotes: bool = False) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    for name in (".env", ".env.example"):
        path = ROOT_DIR / name
        if path.exists():
            candidates.append(_parse_env_file(path, keep_quotes=keep_quotes))
    return candidates


def _value_from_environ(key: str) -> str | None:
    """Return the value for ``key`` from ``os.environ`` if it is meaningful."""

    value = os.environ.get(key)
    if value is None or value == "":
        return None
    return value


def load_shared_env_values(
    keys: Iterable[str] | None = None,
    *,
    keep_quotes: bool = False,
    prefer_env: bool = True,
) -> dict[str, str]:
    """Load selected values from the root ``.env`` file or fall back to defaults.

    Parameters
    ----------
    keys:
        Optional subset of keys to resolve. When omitted the shared defaults are
        used.
    keep_quotes:
        When ``True`` the helper preserves surrounding single or double quotes
        found in ``.env`` files. This is useful for values such as URLs that may
        contain ``&`` or other shell-sensitive characters and need to remain
        quoted verbatim in generated environment files.
    prefer_env:
        When ``True`` (the default) values explicitly exported via
        ``os.environ`` take precedence over entries defined in ``.env`` files.
        Set this to ``False`` when the literal formatting of the ``.env`` value
        must be preserved (for example when retaining surrounding quotes).
    """

    keys = tuple(keys) if keys is not None else tuple(_SHARED_DEFAULTS.keys())
    env_sources = _load_candidate_envs(keep_quotes=keep_quotes)
    resolved: dict[str, str] = {}

    for key in keys:
        env_value = _value_from_environ(key)

        if prefer_env and env_value is not None:
            resolved[key] = env_value
            continue

        found = False
        for source in env_sources:
            candidate = source.get(key)
            if candidate is not None and candidate != "":
                resolved[key] = candidate
                found = True
                break

        if found:
            continue

        if not prefer_env and env_value is not None:
            resolved[key] = env_value
        else:
            resolved[key] = _SHARED_DEFAULTS.get(key, "")

    return resolved

