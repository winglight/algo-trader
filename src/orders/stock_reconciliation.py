"""Resume admitted cash-order terminal reconciliation independently of requests."""

import asyncio
import logging
import time
from datetime import datetime, timezone
from ati_shared_sdk.common.change_workers import run_change_worker

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError

from .stock_control import CashControlRepository, reconcile_admitted
from .stock_reflection import CashReflectionRepository
from .cash_flat import CashFlatRepository
from .options_store import row
from ati_shared_sdk.common.options.cash_reduction import CashFlatQuery
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.exposure import ExposureRelease

LOGGER = logging.getLogger(__name__)


class CashOrderReconciler:
    def __init__(self, service):
        self.service = service
        self.admission, self.runner = service._exposure_admission, service._guarded_runner_client
        self.repository = CashControlRepository(self.admission.repository)
        self.last_errors = {}
        self.context_wait = None
        self._context_wait_logged_at = None

    async def tick(self, keys=None):
        try:
            target = await self.runner.current_option_context()
        except OptionDomainError as exc:
            # This read does not authorize work. Retain the durable commands and
            # retry only on committed source notifications; never bypass guards.
            # Authentication, malformed responses and unknown failures still fail
            # loudly through run_change_worker. Do not log remote error payloads.
            if exc.code != "BROKER_CONNECTION_UNAVAILABLE" or exc.status not in (422, 503):
                raise
            now = time.monotonic()
            if self.context_wait is None:
                self.context_wait = {
                    "state": "WAITING_CONTEXT", "reason": exc.code,
                    "since": datetime.now(timezone.utc).isoformat(),
                }
            if self._context_wait_logged_at is None or now - self._context_wait_logged_at >= 60:
                LOGGER.warning("Cash reconciliation WAITING_CONTEXT: BROKER_CONNECTION_UNAVAILABLE; "
                    "durable work retained until a committed source notification",
                    extra={"reconciliation_state": "WAITING_CONTEXT",
                           "reason_code": "BROKER_CONNECTION_UNAVAILABLE",
                           "waiting_since": self.context_wait["since"]})
                self._context_wait_logged_at = now
            return []
        if self.context_wait is not None:
            LOGGER.info("Cash reconciliation context restored; retrying retained work",
                extra={"reconciliation_state": "CONTEXT_RESTORED",
                       "previous_reason_code": self.context_wait["reason"]})
            self.context_wait = None
            self._context_wait_logged_at = None
        key = account_key(target)
        if keys is not None and key not in keys:
            return []
        await self.admission.guard.guard(target)
        async with self.admission.repository.sessions() as session:
            head = await row(session, 'SELECT MAX(order_id) AS head FROM order_exposure_dispatch WHERE account_key=:key', {'key':key})
        through = head['head'] or 0
        completed, failures = [], {}
        async for orders in self.pages(target, through):
            completed.extend(await self.reconcile_orders(target, orders, failures))
        flat = CashFlatRepository(self.admission.repository)
        async for entries in self.pages(target, through, flat=flat):
            await self.release_entries(target, entries, flat, failures)
        self.last_errors = failures
        return completed

    async def pages(self, target, through, *, flat=None):
        after = 0
        while True:
            values = (await self.repository.pending(target, after_order_id=after, through_order_id=through)
                if flat is None else await flat.candidates(target, after, through_order_id=through))
            yield values
            if len(values) < 100:
                return
            after = values[-1]

    async def reconcile_orders(self, target, orders, failures):
        completed = []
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
        return completed

    async def release_entries(self, target, entries, flat, failures):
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

    async def run(self):
        await run_change_worker(self.service._change_signals, self.tick,
            topics={'orders.cash.command', 'orders.cash.native', 'runner.options.context', 'runner.options.financial'},
            registry_services={'broker-runner', 'account', 'risk', 'orders'}, logger=LOGGER)
