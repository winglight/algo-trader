"""Persist cloud-derived Local Runtime configuration in MariaDB."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ati_shared_sdk.database import BaseRepository

__all__ = [
    "CloudRuntimeConfigRepository",
    "normalize_pnl_review_credit_estimate",
]


def _coerce_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def normalize_pnl_review_credit_estimate(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    credits = _coerce_int(value.get("credits"), 0)
    min_credits = _coerce_int(value.get("minCredits"), credits)
    max_credits = _coerce_int(value.get("maxCredits"), credits)
    if credits <= 0 or min_credits < 0 or max_credits < 0 or min_credits > max_credits:
        return None
    return {
        "code": "pnl_review",
        "label": str(value.get("label") or "PnL review AI generation"),
        "credits": credits,
        "minCredits": min_credits,
        "maxCredits": max_credits,
        "description": str(value.get("description") or ""),
        "source": "cloud_platform",
    }


class CloudRuntimeConfigRepository(BaseRepository):
    """Store cloud configuration snapshots in the shared local config table."""

    CONFIG_KEY = "cloud.credit_estimates"
    DESCRIPTION = "Cloud-provided Local Runtime AI credit estimates"

    async def load_pnl_review_credit_estimate(self) -> dict[str, Any] | None:
        row = await self.fetch_one(
            "SELECT config_value FROM config WHERE config_key = ?",
            (self.CONFIG_KEY,),
        )
        if row is None:
            return None
        raw_value = row.get("config_value") if isinstance(row, Mapping) else None
        if isinstance(raw_value, (bytes, bytearray)):
            raw_value = raw_value.decode("utf-8")
        try:
            payload = json.loads(str(raw_value)) if raw_value not in (None, "") else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        value = payload.get("pnl_review") if isinstance(payload, Mapping) else None
        return normalize_pnl_review_credit_estimate(value)

    async def save_pnl_review_credit_estimate(self, value: Any) -> None:
        estimate = normalize_pnl_review_credit_estimate(value)
        if estimate is None:
            await self.execute(
                "DELETE FROM config WHERE config_key = ?",
                (self.CONFIG_KEY,),
            )
            return
        serialized = json.dumps({"pnl_review": estimate}, ensure_ascii=False)
        await self.execute(
            """
            INSERT INTO config (config_key, config_value, description)
            VALUES (?, ?, ?)
            ON DUPLICATE KEY UPDATE
                config_value = VALUES(config_value),
                description = VALUES(description)
            """,
            (self.CONFIG_KEY, serialized, self.DESCRIPTION),
        )
