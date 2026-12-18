"""Read the persisted EE asset limits at the native order-admission boundary."""

import json
from decimal import Decimal, InvalidOperation

from ati_shared_sdk.common.options.errors import OptionDomainError
from sqlalchemy.exc import SQLAlchemyError


async def load_asset_position_limits(sessions, symbol) -> dict[str, Decimal]:
    if sessions is None:
        return {}
    try:
        async with sessions() as session:
            result = await session.execute(
                """SELECT enabled, position_limit, notes FROM risk_rules
                   WHERE symbol = ? AND rule_type = 'strategy_exit'
                   ORDER BY enabled DESC, updated_at DESC, id DESC""",
                (symbol,),
            )
            rows = result.mappings().all()
        for row in rows:
            prefix, _, payload = (row["notes"] or "").strip().partition(":")
            config = json.loads(payload) if prefix == "exit_config" else {}
            if any(config.get(owner) for owner in ("strategy_id", "metrics_owner_id", "strategy_name")):
                continue
            if not (row["enabled"] or config.get("asset_position_limits_only") is True):
                return {}
            fields = json.loads(row["position_limit"] or "{}") or {}
            limits = {key: Decimal(str(fields[key])) for key in ("max_net", "max_long", "max_short")
                      if fields.get(key) is not None}
            if any(not value.is_finite() or value < 0 for value in limits.values()):
                raise ValueError("Invalid EE position limit")
            return limits
        return {}
    except (SQLAlchemyError, AttributeError, TypeError, ValueError, InvalidOperation) as exc:
        raise OptionDomainError("EE_POSITION_LIMIT_UNAVAILABLE", "EE asset position limits could not be verified.",
                                status=503) from exc
