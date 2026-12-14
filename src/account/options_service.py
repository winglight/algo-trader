"""Account evidence collection across explicit broker and Orders ports."""

from typing import Protocol
from datetime import datetime, timedelta, timezone
import asyncio
import logging
from time import perf_counter

import httpx

from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.options.account_evidence import account_key

from ati_shared_sdk.common.options.account_evidence import BrokerAccountObservation, OptionAccountCapabilities, OrdersOwnershipEvidence
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.canonical import digest, utc_datetime

from .options_repository import OptionAccountRepository


class BrokerAccountEvidencePort(Protocol):
    async def guard_target(self, target: ExecutionTarget) -> None: ...
    async def option_account_capabilities(self, target: ExecutionTarget) -> OptionAccountCapabilities: ...
    async def option_account_observation(self, target: ExecutionTarget) -> BrokerAccountObservation: ...
    async def import_flex_statement(self, request): ...


class OrdersOwnershipPort(Protocol):
    async def option_ownership(self, target: ExecutionTarget) -> OrdersOwnershipEvidence: ...


class OptionAccountEvidenceService:
    def __init__(self, repository: OptionAccountRepository, *, broker: BrokerAccountEvidencePort | None,
                 orders: OrdersOwnershipPort | None):
        self.repository, self.broker, self.orders = repository, broker, orders
        self._snapshot_locks = {}
        self._collections = {}
        self._closed = False

    @staticmethod
    def collection_key(target):
        return digest(target.model_dump(mode='json'))

    async def collect_source(self, keys=None):
        require(self.broker is not None and callable(getattr(self.broker, 'current_target', None)),
            'ACCOUNT_BROKER_EVIDENCE_UNAVAILABLE', 'Native source collection requires the selected Runner context.')
        target = await self.broker.current_target()
        if keys is None or account_key(target) in keys:
            # An actual financial change arriving during an older capture
            # needs a capture starting after that event. Foreground readers
            # can share an in-flight capture; a newer source cannot disappear
            # into work that started before it was observed.
            previous = self._collections.get(self.collection_key(target)) if keys is not None else None
            if previous is not None:
                await asyncio.shield(asyncio.gather(previous, return_exceptions=True))
            return await self.snapshot(target, refresh=True)

    async def close(self):
        self._closed = True
        tasks = list(self._collections.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._collections.clear()

    async def run_source_updates(self, signals):
        # Closed rounds still receive later native fees/corrections. Account
        # owns their collection independently of active Guardian sessions.
        # Its own options.account output never causes another native read.
        await run_change_worker(signals, self.collect_source,
            topics={'runner.options.financial', 'runner.options.context', 'orders.options.external_close'},
            registry_services={'broker-runner', 'orders'}, logger=logging.getLogger(__name__))

    async def guard(self, target: ExecutionTarget):
        if self.broker is None:
            raise OptionDomainError("ACCOUNT_BROKER_EVIDENCE_UNAVAILABLE", "A scoped option broker evidence source is required.", status=503)
        await self.broker.guard_target(target)

    async def capabilities(self, target: ExecutionTarget) -> dict:
        await self.guard(target)
        capabilities = await self.broker.option_account_capabilities(target)
        require(capabilities.execution_target == target, "EXECUTION_TARGET_CHANGED", "Broker account capabilities changed scope.")
        now = self.repository.clock()
        require(utc_datetime(capabilities.snapshot_at) <= now < utc_datetime(capabilities.valid_until),
                "ACCOUNT_CAPABILITIES_EXPIRED", "Account capabilities need refresh.")
        await self.guard(target)
        return capabilities.model_dump(mode="json")

    async def snapshot(self, target: ExecutionTarget, *, refresh: bool, max_age_ms: int = 5000) -> dict:
        require(not self._closed, 'ACCOUNT_EVIDENCE_UNAVAILABLE', 'Account evidence service is closing.')
        require(type(max_age_ms) is int and 0 < max_age_ms <= 5000,
            'ACCOUNT_FRESHNESS_INVALID', 'Account evidence age is at most 5000ms.')
        require(not self._closed, 'ACCOUNT_EVIDENCE_UNAVAILABLE', 'Account evidence service is closing.')
        if refresh:
            key = self.collection_key(target)
            task = self._collections.get(key)
            if task is None:
                task = asyncio.create_task(self._collect(target))
                self._collections[key] = task
                def finished(done):
                    if self._collections.get(key) is done:
                        self._collections.pop(key, None)
                    # A cancelled HTTP waiter does not cancel the shared read.
                    # Retrieve any eventual failure even if no waiter remains.
                    if not done.cancelled():
                        done.exception()
                task.add_done_callback(finished)
            collected = await asyncio.shield(task)
        # Cached reads never queue behind a slow native activity collection.
        # Every caller still checks its own age limit against original evidence.
        # Another recovery generation can publish after our capture completes.
        # Return the exact persisted capture we awaited, with the same original
        # freshness checks, instead of accidentally switching its source scope.
        payload = await self.repository.latest(target, max_age_ms=max_age_ms, exact_context=True,
            **({'checkpoint': collected['checkpoint']} if refresh else {}))
        return payload

    async def _collect(self, target):
        # A profile/generation change must not let concurrent observations of
        # the same financial account race the durable source checkpoint.
        async with self._snapshot_locks.setdefault(account_key(target), asyncio.Lock()):
            started = perf_counter()
            await self.guard(target)
            if self.orders is None:
                raise OptionDomainError("ACCOUNT_OWNERSHIP_UNAVAILABLE", "An Orders ownership evidence source is required.", status=503)
            async def native():
                if target.broker == 'IBKR':
                    # Both native operations use the same callback lock.
                    capabilities = await self.broker.option_account_capabilities(target)
                    return await self.broker.option_account_observation(target), capabilities
                return await asyncio.gather(self.broker.option_account_observation(target),
                                            self.broker.option_account_capabilities(target))

            # Ownership and native balances have independent source clocks.
            # Neither should wait behind the other while both are working.
            async with asyncio.TaskGroup() as group:
                broker_read = group.create_task(self._timed_read(native()))
                orders_read = group.create_task(self._timed_read(self._read_ownership(target)))
            (observation, capabilities), captured = self._read_result(broker_read)
            ownership, owned = self._read_result(orders_read)
            if isinstance(observation, BrokerAccountObservation):
                # A slow source can outlive the other observation's original
                # window. Reread only the older source once, retaining each
                # real timestamp. Repository.latest still owns the age check.
                now = self.repository.clock()
                native_at = utc_datetime(observation.as_of)
                orders_at = utc_datetime(ownership.as_of)
                if min(native_at, orders_at) < now - timedelta(seconds=4):
                    if native_at < orders_at:
                        observation = await self.broker.option_account_observation(target)
                    else:
                        ownership = await self._read_ownership(target)
            valid_until = getattr(capabilities, 'valid_until', None)
            if valid_until is not None and (utc_datetime(valid_until)-datetime.now(timezone.utc)).total_seconds() <= 10:
                capabilities = await self.broker.option_account_capabilities(target)
            require(observation.execution_target == ownership.execution_target == capabilities.execution_target == target,
                    "EXECUTION_TARGET_CHANGED", "Collected evidence differs from the requested scope.")
            await self.guard(target)
            guarded = perf_counter()
            collected = await self.repository.record(observation, ownership, capabilities)
            if isinstance(observation, BrokerAccountObservation):
                age = (datetime.now(timezone.utc)-utc_datetime(observation.as_of)).total_seconds()*1000
                if age > 2000:
                    logging.getLogger(__name__).warning(
                        'Option account collection source age_ms=%s capture_ms=%s ownership_ms=%s total_ms=%s record_ms=%s',
                        int(age), int((captured-started)*1000), int((owned-started)*1000),
                        int((perf_counter()-started)*1000), int((perf_counter()-guarded)*1000))
            return collected

    @staticmethod
    async def _timed_read(operation):
        try:
            return await operation, perf_counter()
        except Exception as exc:
            return exc, perf_counter()

    @staticmethod
    def _read_result(task):
        value, finished_at = task.result()
        if isinstance(value, Exception):
            raise value
        return value, finished_at

    async def _read_ownership(self, target):
        try:
            return await self.orders.option_ownership(target)
        except OptionDomainError as exc:
            if (exc.code != 'ORDERS_CONTROL_TRANSPORT_UNAVAILABLE' or exc.status != 503
                    or not isinstance(exc.__cause__, (httpx.NetworkError, httpx.RemoteProtocolError))):
                raise
            try:
                async with asyncio.timeout(1):
                    return await self.orders.option_ownership(target)
            except TimeoutError:
                raise exc from None

    async def checkpoint(self, target: ExecutionTarget, checkpoint: str) -> dict:
        await self.guard(target)
        result = await self.repository.by_checkpoint(target, checkpoint)
        if result is None:
            raise OptionDomainError("RECONCILIATION_NOT_FOUND", "Account reconciliation not found.", status=404)
        await self.guard(target)
        return result

    async def activities(self, target: ExecutionTarget, *, cursor: int, limit: int):
        await self.guard(target)
        result = await self.repository.lifecycle_events(target, after_cursor=cursor, limit=limit)
        await self.guard(target)
        return result

    async def import_flex_statement(self, request):
        await self.guard(request.context)
        result = await self.broker.import_flex_statement(request)
        require(result.context == request.context and result.file_hash == request.file_hash,
                "FLEX_RECEIPT_INVALID", "Statement receipt changed context or file.")
        await self.guard(request.context)
        return result.model_dump(mode="json")
