from __future__ import annotations

import os
from pathlib import Path

from src.server.environment import load_server_environment


def test_screeners_gateway_settings_override_root_placeholders(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_env = tmp_path / ".env"
    screeners_env = tmp_path / "screeners_service.env"
    missing = tmp_path / "missing.env"
    root_env.write_text(
        "SCREENERS_ADMIN_PREVIEW_ENABLED=false\n"
        "SCREENERS_GATEWAY_SHARED_SECRET=\n",
        encoding="utf-8",
    )
    screeners_env.write_text(
        "SCREENERS_ADMIN_PREVIEW_ENABLED=true\n"
        "SCREENERS_GATEWAY_SHARED_SECRET=shared-secret\n"
        "LOG_LEVEL=SHOULD_NOT_OVERRIDE\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LOG_LEVEL", "INFO")

    load_server_environment(
        root_primary_paths=(root_env,),
        root_fallback_paths=(missing,),
        server_primary_paths=(missing,),
        server_fallback_paths=(missing,),
        screeners_primary_paths=(screeners_env,),
    )

    assert os.environ["SCREENERS_ADMIN_PREVIEW_ENABLED"] == "true"
    assert os.environ["SCREENERS_GATEWAY_SHARED_SECRET"] == "shared-secret"
    assert os.environ["LOG_LEVEL"] == "INFO"
