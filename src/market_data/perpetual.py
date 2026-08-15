"""Target-scoped Phase 5 mark/index/funding cache."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from ati_shared_sdk.common.risk_domains import evaluate_risk_domain_data_gate
from ati_shared_sdk.common.schemas import InstrumentRefV1, MarketDataObjectEnvelopeV1


class PerpetualMarketDataError(RuntimeError):
    pass


class PerpetualMarketDataCache:
    """Keep only validated, monotonic objects from the dedicated target."""

    TARGET_ID = "okx-perpetual-demo-market-1"
    INSTRUMENT_IDS = frozenset(
        {
            "crypto-perpetual:BTC-USDT:USDT:OKX",
            "crypto-perpetual:ETH-USDT:USDT:OKX",
        }
    )

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], MarketDataObjectEnvelopeV1] = {}
        self._last_sequence: dict[tuple[str, str], int] = {}
        self._metadata_hashes: dict[str, str] = {}

    def ingest(self, rows: Iterable[Mapping[str, Any]]) -> int:
        accepted = 0
        for row in rows:
            envelope = MarketDataObjectEnvelopeV1.model_validate(row)
            if envelope.market_data_target_id != self.TARGET_ID:
                raise PerpetualMarketDataError("perpetual market-data target mismatch")
            if envelope.instrument_id not in self.INSTRUMENT_IDS:
                raise PerpetualMarketDataError("perpetual instrument is not allowlisted")
            if envelope.object_type not in {"mark", "index", "funding"}:
                raise PerpetualMarketDataError("unexpected perpetual market-data object")
            if envelope.source != "OKX":
                raise PerpetualMarketDataError("perpetual market-data source mismatch")
            previous_hash = self._metadata_hashes.get(envelope.instrument_id)
            if previous_hash is not None and previous_hash != envelope.metadata_hash:
                raise PerpetualMarketDataError(
                    "perpetual market-data metadata hash changed"
                )
            self._metadata_hashes[envelope.instrument_id] = str(
                envelope.metadata_hash
            )
            if envelope.sequence is None:
                raise PerpetualMarketDataError("perpetual market-data sequence is required")
            key = (envelope.instrument_id, envelope.object_type)
            previous = self._last_sequence.get(key)
            if previous is not None and envelope.sequence <= previous:
                raise PerpetualMarketDataError("perpetual market-data sequence regressed")
            self._last_sequence[key] = envelope.sequence
            self._objects[key] = envelope
            accepted += 1
        return accepted

    def snapshot(
        self,
        *,
        instrument: InstrumentRefV1,
        evaluated_at: datetime | None = None,
    ) -> dict[str, Any]:
        now = evaluated_at or datetime.now(UTC)
        rows = {
            object_type: self._objects.get((instrument.instrument_id, object_type))
            for object_type in ("mark", "index", "funding")
        }
        available = {
            object_type: row.available_at
            for object_type, row in rows.items()
            if row is not None
        }
        decision = evaluate_risk_domain_data_gate(
            domain_id="crypto_perpetual_24x7",
            instrument=instrument,
            data_available_at=available,
            evaluated_at=now,
            risk_increasing=True,
        )
        return {
            "schemaVersion": "perpetual-market-risk-snapshot.v1",
            "marketDataTargetId": self.TARGET_ID,
            "instrumentId": instrument.instrument_id,
            "objects": {
                object_type: (
                    row.model_dump(by_alias=True, mode="json") if row else None
                )
                for object_type, row in rows.items()
            },
            "riskDecision": decision.model_dump(by_alias=True, mode="json"),
            "ready": decision.decision == "ALLOW",
        }
