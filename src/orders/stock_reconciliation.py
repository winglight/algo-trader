"""Resume admitted cash-order terminal reconciliation independently of requests."""

import asyncio
import logging
from datetime import datetime, timezone

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError

from .stock_control import CashControlRepository, reconcile_admitted
from .stock_reflection import CashReflectionRepository
from .cash_flat import CashFlatRepository
from ati_shared_sdk.common.options.cash_reduction import CashFlatQuery
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.exposure import ExposureRelease

LOGGER = logging.getLogger(__name__)


class CashOrderReconciler:
    def __init__(self, service):
        self.service = service
        self.admission, self.runner = service._exposure_admission, service._guarded_runner_client
        self.repository = CashControlRepository(self.admission.repository)
        self._account, self._after_id = None, 0
        self._after_entry_id = 0
        self.last_errors = {}

    async def tick(self):
        target = await self.runner.current_option_context()
        await self.admission.guard.guard(target)
        key = account_key(target)
        if key != self._account:
            self._account, self._after_id = key, 0
            self._after_entry_id = 0
            self.last_errors = {}
        orders = await self.repository.pending(target, after_order_id=self._after_id)
        completed, failures = [], {}
        for order_id in orders:
            try:
                previous = await self.service._repository.get_by_id(order_id)
                await reconcile_admitted(self.admission, order_id, self.runner, target=target)
                retained = await self.admission.repository.get(target, order_id)
                if retained.get("settlement") is not None or await CashReflectionRepository(self.admission.repository).reflected(target, order_id) is not None:
                    record = await self.service._repository.get_by_id(order_id)
                    await self.service._maybe_publish_status(record, datetime.now(timezone.utc),
                        True, None, previous_record=previous)
                    self.service._clear_fill_markers(order_id)
                    self.service._cancel_market_timeout(order_id)
                    completed.append(order_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Never infer no exposure from a failed read or service outage.
                code = exc.code if isinstance(exc, OptionDomainError) else type(exc).__name__
                failures[order_id] = code
                if self.last_errors.get(order_id) != code:
                    LOGGER.warning("Cash terminal reconciliation pending for order %s: %s", order_id, code)
        self._after_id = orders[-1] if len(orders) == 100 else 0
        flat = CashFlatRepository(self.admission.repository)
        entries = await flat.candidates(target, self._after_entry_id)
        for entry_id in entries:
            try:
                proof = await flat.flat(CashFlatQuery(context=target, entry_order_id=entry_id))
                reservation = await self.admission.risk.get(proof.entry.query.reservation_id, target)
                if reservation.status != "RELEASED":
                    reservation = await self.admission.risk.release(reservation.reservation_id,
                        ExposureRelease(context=target, command_id="cash-flat-" + digest([reservation.reservation_id, proof.evidence_ref]),
                            expected_version=reservation.resource_version, reason="OWNED_CASH_FLAT", orders_evidence_ref=proof.evidence_ref))
                await self.admission.guard.guard(target)
                await flat.record_release(proof, reservation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = exc.code if isinstance(exc, OptionDomainError) else type(exc).__name__
                if code == "CASH_POSITION_NOT_FLAT":
                    continue  # Partial closes retain original risk without a failure notification.
                failures[entry_id] = code
                if self.last_errors.get(entry_id) != code:
                    LOGGER.warning("Cash position-risk release pending for entry %s: %s", entry_id, code)
        self._after_entry_id = entries[-1] if len(entries) == 100 else 0
        self.last_errors = failures
        return completed

    async def run(self):
        last_error = None
        while True:
            try:
                await self.tick()
                last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = exc.code if isinstance(exc, OptionDomainError) else type(exc).__name__
                if code != last_error:
                    LOGGER.warning("Cash terminal reconciliation unavailable: %s", code)
                last_error = code
            await asyncio.sleep(2)
