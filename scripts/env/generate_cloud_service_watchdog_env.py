#!/usr/bin/env python3
"""Generate the Cloud Service Watchdog env without reading the root .env."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    format_env_value,
    load_env_file,
)

CLOUD_ENV_PATH = ROOT_DIR / "cloud" / ".env"
TEMPLATE_PATH = ROOT_DIR / "config" / "cloud_service_watchdog.env.example"
DEFAULT_OUTPUT_PATH = ROOT_DIR / "config" / "cloud_service_watchdog.env"


def _container_url(value: str) -> str:
    return value.replace("127.0.0.1", "host.docker.internal").replace(
        "localhost", "host.docker.internal"
    )


def _upsert(content: str, key: str, value: str) -> str:
    rendered_value = format_env_value(value, quote='"')
    rendered = f"{key}={rendered_value}"
    pattern = re.compile(rf"^{re.escape(key)}=.*$", flags=re.MULTILINE)
    if pattern.search(content):
        return pattern.sub(rendered, content, count=1)
    separator = "" if not content or content.endswith("\n") else "\n"
    return f"{content}{separator}{rendered}\n"


def generate_cloud_service_watchdog_env(
    path: Path = DEFAULT_OUTPUT_PATH,
) -> Path:
    cloud_values = load_env_file(CLOUD_ENV_PATH)
    redis_url = os.environ.get("CLOUD_REDIS_URL") or cloud_values.get(
        "CLOUD_REDIS_URL"
    )
    if not redis_url:
        raise RuntimeError(
            f"CLOUD_REDIS_URL is not configured in {CLOUD_ENV_PATH}"
        )

    content = (
        path.read_text(encoding="utf-8")
        if path.exists()
        else TEMPLATE_PATH.read_text(encoding="utf-8")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        _upsert(content, "REDIS_URL", _container_url(redis_url)),
        encoding="utf-8",
    )
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH)
    args = parser.parse_args()
    path = generate_cloud_service_watchdog_env(args.output)
    print(f"Generated Cloud Service Watchdog environment file at: {path}")


if __name__ == "__main__":
    main()
