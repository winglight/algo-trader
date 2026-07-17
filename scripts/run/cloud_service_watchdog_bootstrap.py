#!/usr/bin/env python3
"""Load the generated Cloud watchdog env and replace this process with it."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import load_env_file  # noqa: E402

WATCHDOG_ENV_PATH = ROOT_DIR / "config" / "cloud_service_watchdog.env"


def main() -> None:
    watchdog_values = load_env_file(WATCHDOG_ENV_PATH)
    redis_url = watchdog_values.get("REDIS_URL")
    if not redis_url:
        raise SystemExit(
            "cloud-service-watchdog requires REDIS_URL generated from CLOUD_REDIS_URL"
        )

    environment = os.environ.copy()
    environment.update(watchdog_values)
    environment["REDIS_URL"] = redis_url
    os.execvpe(
        sys.executable,
        [sys.executable, "tools/service_watchdog.py"],
        environment,
    )


if __name__ == "__main__":
    main()
