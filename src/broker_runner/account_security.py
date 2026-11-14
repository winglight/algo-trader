"""Keyless account fingerprints and display helpers for the local registry."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


def account_ref_hash(adapter_type: str, broker_account_ref: str) -> str:
    """Stable index for account separation; account values are stored directly."""
    normalized = f"{adapter_type.strip().lower()}\0{broker_account_ref.strip()}".encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()


def mask_broker_account_ref(value: str) -> str:
    normalized = value.strip()
    if len(normalized) <= 4:
        return "•" * max(len(normalized), 1)
    visible = 4 if len(normalized) >= 8 else 2
    return f"{'•' * min(len(normalized) - visible, 8)}{normalized[-visible:]}"


def config_fingerprint(config: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        dict(config), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def connection_config_fingerprint(config: Mapping[str, Any]) -> str:
    """Metadata assumptions do not select or reconnect a native broker client."""
    return config_fingerprint({key: value for key, value in config.items() if key not in {"ib_options_fees", "options_fee_source"}})
