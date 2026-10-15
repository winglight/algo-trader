"""Target-scoped Phase 5 mark/index/funding cache."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
import logging
from typing import Any, NoReturn

from pydantic import ValidationError

from ati_shared_sdk.common.risk_domains import evaluate_risk_domain_data_gate
from ati_shared_sdk.common.schemas import InstrumentRefV1, MarketDataObjectEnvelopeV1


LOGGER = logging.getLogger(__name__)


class PerpetualMarketDataError(RuntimeError):
    pass


class PerpetualMarketDataCache:
    """Keep only validated, monotonic objects from the dedicated target."""

    def __init__(self, *, target_id: str, source: str, instrument_ids: Iterable[str]) -> None:
        self.target_id, self.source = str(target_id).strip(), str(source).strip()
        self.instrument_ids = frozenset(instrument_ids)
        if not self.target_id or not self.source or not self.instrument_ids:
            raise PerpetualMarketDataError("explicit perpetual market-data scope is required")
        self.scope = (self.target_id, self.source, self.instrument_ids)
        self._objects: dict[tuple[str, str], MarketDataObjectEnvelopeV1] = {}
        self._last_sequence: dict[tuple[str, str], int] = {}
        self._metadata_hashes: dict[str, str] = {}

    @staticmethod
    def _reject(
        message: str,
        row: Mapping[str, Any] | MarketDataObjectEnvelopeV1,
    ) -> NoReturn:
        if isinstance(row, MarketDataObjectEnvelopeV1):
            instrument_id = row.instrument_id
            target_id = row.market_data_target_id
            object_type = row.object_type
        else:
            instrument_id = str(row.get("instrumentId") or "")
            target_id = str(row.get("marketDataTargetId") or "")
            object_type = str(row.get("objectType") or "")
        LOGGER.warning(
            "Rejected perpetual market-data event",
            extra={
                "event": "market_data.perpetual_event_rejected",
                "alert": True,
                "reason": message,
                "instrument_id": instrument_id,
                "market_data_target_id": target_id,
                "object_type": object_type,
            },
        )
        raise PerpetualMarketDataError(message)

    def ingest(self, rows: Iterable[Mapping[str, Any]]) -> int:
        accepted = 0
        for row in rows:
            try:
                envelope = MarketDataObjectEnvelopeV1.model_validate(row)
            except ValidationError:
                self._reject("invalid perpetual market-data envelope", row)
            if envelope.market_data_target_id != self.target_id:
                self._reject("perpetual market-data target mismatch", envelope)
            if envelope.instrument_id not in self.instrument_ids:
                self._reject("perpetual instrument is not allowlisted", envelope)
            if envelope.object_type not in {"mark", "index", "funding"}:
                self._reject("unexpected perpetual market-data object", envelope)
            if envelope.source != self.source:
                self._reject("perpetual market-data source mismatch", envelope)
            previous_hash = self._metadata_hashes.get(envelope.instrument_id)
            if previous_hash is not None and previous_hash != envelope.metadata_hash:
                self._reject(
                    "perpetual market-data metadata hash changed", envelope
                )
            self._metadata_hashes[envelope.instrument_id] = str(
                envelope.metadata_hash
            )
            if envelope.sequence is None:
                self._reject("perpetual market-data sequence is required", envelope)
            key = (envelope.instrument_id, envelope.object_type)
            previous = self._last_sequence.get(key)
            if previous is not None and envelope.sequence <= previous:
                self._reject("perpetual market-data sequence regressed", envelope)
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
        if instrument.asset_class != "CRYPTO_PERPETUAL" or instrument.instrument_id not in self.instrument_ids:
            raise PerpetualMarketDataError("perpetual snapshot instrument scope mismatch")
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
            "marketDataTargetId": self.target_id,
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
