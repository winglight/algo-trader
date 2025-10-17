"""Shared helpers for environment generation scripts."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterable, Mapping

ROOT_DIR = Path(__file__).resolve().parents[1]

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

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


def _load_env_file(path: Path, *, keep_quotes: bool = False) -> dict[str, str]:
    if not path.exists():
        return {}
    return _parse_env_file(path, keep_quotes=keep_quotes)


def load_env_file(path: Path, *, keep_quotes: bool = False) -> dict[str, str]:
    """Expose parsing of arbitrary ``.env``-style files for generators."""

    return _load_env_file(path, keep_quotes=keep_quotes)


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

    example_values = _load_env_file(ROOT_DIR / ".env.example", keep_quotes=keep_quotes)
    env_values = _load_env_file(ROOT_DIR / ".env", keep_quotes=keep_quotes)

    if keys is None:
        seen: dict[str, None] = {}
        for mapping in (env_values, example_values):
            for key in mapping:
                if key not in seen:
                    seen[key] = None
        keys = tuple(seen.keys())
    else:
        keys = tuple(keys)
    resolved: dict[str, str] = {}

    for key in keys:
        env_value = _value_from_environ(key)

        if prefer_env and env_value is not None:
            resolved[key] = env_value
            continue

        found = False
        for candidate_source in (env_values, example_values):
            candidate = candidate_source.get(key)
            if candidate is not None and candidate != "":
                resolved[key] = candidate
                found = True
                break

        if found:
            continue

        if not prefer_env and env_value is not None:
            resolved[key] = env_value
        else:
            resolved[key] = ""

    return resolved


def _infer_quote_style(template_value: str | None) -> str | None:
    if not template_value:
        return None
    if len(template_value) >= 2 and template_value[0] == template_value[-1]:
        if template_value[0] in {'"', "'"}:
            return template_value[0]
    return None


def format_env_value(value: object, *, quote: str | None = None) -> str:
    if isinstance(value, bool):
        result = "true" if value else "false"
    elif value is None:
        result = ""
    else:
        result = str(value)

    if quote:
        return f"{quote}{result}{quote}"
    return result


def set_value_from_template(
    target: dict[str, str],
    template_values: Mapping[str, str],
    key: str,
    value: object,
    *,
    quote: str | None = None,
) -> None:
    template_quote = _infer_quote_style(template_values.get(key))
    resolved_quote = quote if quote is not None else template_quote
    target[key] = format_env_value(value, quote=resolved_quote)


def apply_overrides(target: dict[str, str], overrides: Mapping[str, str]) -> None:
    for key, value in overrides.items():
        if value is None or value == "":
            continue
        target[key] = value


def apply_root_env_overrides(target: dict[str, str]) -> None:
    project_env = _load_env_file(ROOT_DIR / ".env", keep_quotes=True)
    for key in tuple(target.keys()):
        candidate = project_env.get(key)
        if candidate is not None and candidate != "":
            quote = _infer_quote_style(target.get(key))
            target[key] = (
                format_env_value(candidate, quote=quote)
                if quote
                else candidate
            )

    for key in tuple(target.keys()):
        env_value = _value_from_environ(key)
        if env_value is not None and env_value != "":
            quote = _infer_quote_style(target.get(key))
            target[key] = (
                format_env_value(env_value, quote=quote)
                if quote
                else env_value
            )


def render_env_template(template_path: Path, values: Mapping[str, str]) -> str:
    template_lines = template_path.read_text(encoding="utf-8").splitlines()
    rendered: list[str] = []
    seen_keys: set[str] = set()

    for raw_line in template_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw_line:
            rendered.append(raw_line)
            continue

        key, _, _ = raw_line.partition("=")
        key = key.strip()
        if key in values:
            rendered.append(f"{key}={values[key]}")
            seen_keys.add(key)
        else:
            rendered.append(raw_line)

    extra_keys = [key for key in values.keys() if key not in seen_keys]
    if extra_keys:
        if rendered and rendered[-1] != "":
            rendered.append("")
        for key in sorted(extra_keys):
            rendered.append(f"{key}={values[key]}")

    return "\n".join(rendered).rstrip() + "\n"

