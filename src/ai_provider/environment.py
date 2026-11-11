"""Retain the deployed encryption key when moving settings to the backend."""
import os
from pathlib import Path
from ati_shared_sdk.common.env_shared import parse_env_file


def encryption_secret() -> str:
    key = "STRATEGY_SPEC_BUNDLE_SIGNATURE_SECRET"
    if key in os.environ:
        return os.environ[key]
    candidate = Path(__file__).resolve().parents[2] / "config" / "strategy_spec_service.env"
    if candidate.exists():
        value = parse_env_file(candidate).get(key)
        if value is not None:
            return value
    return "strategy-studio-dev-signing-secret"
