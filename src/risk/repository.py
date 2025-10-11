"""Database persistence helpers for risk rules."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Mapping

from ..database import BaseRepository
from .models import LossLimit, PositionLimit, RiskRule, TrailingStopConfig

__all__ = ["RiskRuleRepository"]


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _load_mapping(raw: Any) -> Mapping[str, Any] | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, Mapping):
        return raw
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(data, Mapping):
        return data
    return None


def _serialize_dataclass(instance: Any) -> str | None:
    if instance is None:
        return None
    payload = {key: value for key, value in asdict(instance).items() if value is not None}
    if not payload:
        return None
    return json.dumps(payload)


def _deserialize_position_limit(raw: Any) -> PositionLimit | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return PositionLimit(
        max_net=_coerce_float(data.get("max_net")),
        max_long=_coerce_float(data.get("max_long")),
        max_short=_coerce_float(data.get("max_short")),
    )


def _deserialize_loss_limit(raw: Any) -> LossLimit | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return LossLimit(
        max_unrealized=_coerce_float(data.get("max_unrealized")),
        max_unrealized_pct=_coerce_float(data.get("max_unrealized_pct")),
    )


def _deserialize_trailing_stop(raw: Any) -> TrailingStopConfig | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return TrailingStopConfig(
        price_distance=_coerce_float(data.get("price_distance")),
        percent=_coerce_float(data.get("percent")),
    )


class RiskRuleRepository(BaseRepository):
    """Persist and retrieve :class:`RiskRule` entities."""

    async def list_rules(self) -> list[RiskRule]:
        rows = await self.fetch_all("SELECT * FROM risk_rules ORDER BY rule_id ASC")
        return [self._from_row(row) for row in rows]

    async def get_rule(self, rule_id: str) -> RiskRule | None:
        row = await self.fetch_one("SELECT * FROM risk_rules WHERE rule_id = ?", (rule_id,))
        if row is None:
            return None
        return self._from_row(row)

    async def upsert_rule(self, rule: RiskRule) -> RiskRule:
        payload = self._serialize(rule)

        update_sql = (
            "UPDATE risk_rules SET "
            "symbol = ?, "
            "enabled = ?, "
            "position_limit = ?, "
            "loss_limit = ?, "
            "stop_loss_offset = ?, "
            "take_profit_offset = ?, "
            "trailing_stop = ?, "
            "notes = ?, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE rule_id = ?"
        )
        update_params = [
            payload["symbol"],
            payload["enabled"],
            payload["position_limit"],
            payload["loss_limit"],
            payload["stop_loss_offset"],
            payload["take_profit_offset"],
            payload["trailing_stop"],
            payload["notes"],
            payload["rule_id"],
        ]
        result = await self.execute(update_sql, update_params)
        if result.rowcount == 0:
            existing = await self.get_rule(rule.rule_id)
            if existing is not None:
                return existing
            insert_sql = (
                "INSERT INTO risk_rules ("
                "rule_id, symbol, enabled, position_limit, loss_limit, "
                "stop_loss_offset, take_profit_offset, trailing_stop, notes"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            insert_params = [
                payload["rule_id"],
                payload["symbol"],
                payload["enabled"],
                payload["position_limit"],
                payload["loss_limit"],
                payload["stop_loss_offset"],
                payload["take_profit_offset"],
                payload["trailing_stop"],
                payload["notes"],
            ]
            await self.execute(insert_sql, insert_params)

        refreshed = await self.get_rule(rule.rule_id)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Risk rule {rule.rule_id} was not persisted")
        return refreshed

    async def delete_rule(self, rule_id: str) -> None:
        await self.execute("DELETE FROM risk_rules WHERE rule_id = ?", (rule_id,))

    def _serialize(self, rule: RiskRule) -> dict[str, Any]:
        return {
            "rule_id": rule.rule_id,
            "symbol": rule.symbol,
            "enabled": 1 if rule.enabled else 0,
            "position_limit": _serialize_dataclass(rule.position_limit),
            "loss_limit": _serialize_dataclass(rule.loss_limit),
            "stop_loss_offset": rule.stop_loss_offset,
            "take_profit_offset": rule.take_profit_offset,
            "trailing_stop": _serialize_dataclass(rule.trailing_stop),
            "notes": rule.notes,
        }

    def _from_row(self, row: Mapping[str, Any]) -> RiskRule:
        data = dict(row)
        enabled_raw = data.get("enabled", 1)
        enabled = bool(int(enabled_raw)) if not isinstance(enabled_raw, bool) else enabled_raw
        symbol = data.get("symbol") or None
        return RiskRule(
            rule_id=str(data.get("rule_id")),
            symbol=symbol,
            enabled=enabled,
            position_limit=_deserialize_position_limit(data.get("position_limit")),
            loss_limit=_deserialize_loss_limit(data.get("loss_limit")),
            stop_loss_offset=_coerce_float(data.get("stop_loss_offset")),
            take_profit_offset=_coerce_float(data.get("take_profit_offset")),
            trailing_stop=_deserialize_trailing_stop(data.get("trailing_stop")),
            notes=data.get("notes") or None,
        )
