"""Regression coverage for package initialisation dependencies."""

from __future__ import annotations

import subprocess
import sys


def test_server_application_import_has_no_shared_common_cycle() -> None:
    """The server must import in a fresh process without circular imports."""

    result = subprocess.run(
        [sys.executable, "-c", "import src.server.application"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
