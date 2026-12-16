"""Validate the market-data service's canonical latest price."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class LatestPrice:
    time: datetime
    price: Decimal

    @classmethod
    def from_payload(cls, payload):
        source = payload.get("price_source")
        if (payload.get("status") not in (None, "ok") or payload.get("heartbeat")
                or not isinstance(source, str) or not source or source == "close"):
            raise ValueError("latest price unavailable")
        raw_time = payload.get("timestamp")
        if not isinstance(raw_time, str):
            raise ValueError("source timestamp required")
        time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        price = Decimal(str(payload["price"]))
        if time.tzinfo is None or not price.is_finite() or price <= 0:
            raise ValueError("valid source time and positive finite price required")
        return cls(time.astimezone(UTC), price)

    def is_current(self, now, max_age):
        return timedelta(0) <= now - self.time <= max_age
