"""Regression coverage for package initialisation dependencies."""

from __future__ import annotations

import subprocess
import sys
import os
from pathlib import Path


def test_server_application_import_has_no_shared_common_cycle() -> None:
    """The server must import in a fresh process without circular imports."""

    result = subprocess.run(
        [sys.executable, "-c", "import src.server.application"],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "PYTHONPATH": str(
                Path(__file__).resolve().parents[2] / "packages/ati-shared-sdk/src"
            ),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
