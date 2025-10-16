"""Database persistence helpers for risk rules."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Mapping

from ..database import BaseRepository
from .models import AtrTrailingConfig, LossLimit, PositionLimit, RiskRule, TrailingStopConfig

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


def _coerce_optional_int(value: Any) -> int | None:
    if value in (None, "", b""):
        return None
    try:
        return int(value)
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


def _serialize_mapping(mapping: Mapping[str, Any] | None) -> str | None:
    if mapping is None:
        return None
    if not isinstance(mapping, Mapping):
        return None
    payload = {key: value for key, value in mapping.items() if value is not None}
    if not payload:
        return None
    return json.dumps(payload)


def _serialize_atr_params(
    params: AtrTrailingConfig | Mapping[str, Any] | None,
) -> str | None:
    if params is None:
        return None
    if isinstance(params, AtrTrailingConfig):
        payload = {
            key: value
            for key, value in asdict(params).items()
            if value is not None
        }
        if not payload:
            return None
        return json.dumps(payload)
    if isinstance(params, Mapping):
        return _serialize_mapping(params)
    return None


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
        atr_multiplier=_coerce_float(
            data.get("atr_multiplier") or data.get("atrMultiplier")
        ),
    )


def _deserialize_atr_params(raw: Any) -> AtrTrailingConfig | None:
    data = _load_mapping(raw)
    if not data:
        return None
    return AtrTrailingConfig(
        multiplier=_coerce_float(
            data.get("multiplier")
            or data.get("multiplier_sl")
            or data.get("multiplierSl")
        ),
        take_profit_multiplier=_coerce_float(
            data.get("take_profit_multiplier")
            or data.get("multiplier_tp")
            or data.get("multiplierTp")
        ),
        lookback=_coerce_optional_int(data.get("lookback")),
        bar_minutes=_coerce_optional_int(
            data.get("bar_minutes") or data.get("barMinutes")
        ),
        stream_interval=_coerce_optional_int(
            data.get("stream_interval") or data.get("streamInterval")
        ),
        update_throttle=_coerce_float(
            data.get("update_throttle") or data.get("updateThrottle")
        ),
        delta_threshold=_coerce_float(
            data.get("delta_threshold") or data.get("deltaThreshold")
        ),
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
            "stop_loss_price = ?, "
            "take_profit_price = ?, "
            "max_loss_percent = ?, "
            "max_time_span = ?, "
            "trailing_stop = ?, "
            "auto_trailing = ?, "
            "atr_params = ?, "
            "rule_type = ?, "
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
            payload["stop_loss_price"],
            payload["take_profit_price"],
            payload["max_loss_percent"],
            payload["max_time_span"],
            payload["trailing_stop"],
            payload["auto_trailing"],
            payload["atr_params"],
            payload["rule_type"],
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
                "stop_loss_offset, take_profit_offset, stop_loss_price, take_profit_price, "
                "max_loss_percent, max_time_span, trailing_stop, auto_trailing, atr_params, "
                "rule_type, notes"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            insert_params = [
                payload["rule_id"],
                payload["symbol"],
                payload["enabled"],
                payload["position_limit"],
                payload["loss_limit"],
                payload["stop_loss_offset"],
                payload["take_profit_offset"],
                payload["stop_loss_price"],
                payload["take_profit_price"],
                payload["max_loss_percent"],
                payload["max_time_span"],
                payload["trailing_stop"],
                payload["auto_trailing"],
                payload["atr_params"],
                payload["rule_type"],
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
            "stop_loss_price": rule.stop_loss_price,
            "take_profit_price": rule.take_profit_price,
            "max_loss_percent": rule.max_loss_percent,
            "max_time_span": rule.max_time_span,
            "trailing_stop": _serialize_dataclass(rule.trailing_stop),
            "auto_trailing": 1 if rule.auto_trailing else 0,
            "atr_params": _serialize_atr_params(rule.atr_params),
            "rule_type": (rule.rule_type or "fixed").lower(),
            "notes": rule.notes,
        }

    def _from_row(self, row: Mapping[str, Any]) -> RiskRule:
        data = dict(row)
        enabled_raw = data.get("enabled", 1)
        enabled = bool(int(enabled_raw)) if not isinstance(enabled_raw, bool) else enabled_raw
        symbol = data.get("symbol") or None
        auto_raw = data.get("auto_trailing", 0)
        auto_trailing = bool(int(auto_raw)) if not isinstance(auto_raw, bool) else auto_raw
        max_time_span_raw = data.get("max_time_span")
        try:
            max_time_span = int(max_time_span_raw) if max_time_span_raw is not None else None
        except (TypeError, ValueError):
            max_time_span = None
        return RiskRule(
            rule_id=str(data.get("rule_id")),
            symbol=symbol,
            enabled=enabled,
            position_limit=_deserialize_position_limit(data.get("position_limit")),
            loss_limit=_deserialize_loss_limit(data.get("loss_limit")),
            stop_loss_offset=_coerce_float(data.get("stop_loss_offset")),
            take_profit_offset=_coerce_float(data.get("take_profit_offset")),
            stop_loss_price=_coerce_float(data.get("stop_loss_price")),
            take_profit_price=_coerce_float(data.get("take_profit_price")),
            max_loss_percent=_coerce_float(data.get("max_loss_percent")),
            max_time_span=max_time_span,
            trailing_stop=_deserialize_trailing_stop(data.get("trailing_stop")),
            auto_trailing=auto_trailing,
            atr_params=_deserialize_atr_params(data.get("atr_params")),
            rule_type=(data.get("rule_type") or "fixed").lower(),
            notes=data.get("notes") or None,
            db_id=_coerce_optional_int(data.get("id")),
        )
