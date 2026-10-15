"""Account evidence collection across explicit broker and Orders ports."""

from typing import Protocol
import asyncio
import logging
from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.options.account_evidence import account_key

from ati_shared_sdk.common.options.account_evidence import BrokerAccountObservation, OptionAccountCapabilities, OrdersOwnershipEvidence
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.canonical import utc_datetime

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

    async def collect_source(self, keys=None):
        require(self.broker is not None and callable(getattr(self.broker, 'current_target', None)),
            'ACCOUNT_BROKER_EVIDENCE_UNAVAILABLE', 'Native source collection requires the selected Runner context.')
        target = await self.broker.current_target()
        if keys is None or account_key(target) in keys:
            await self.snapshot(target, refresh=True)

    async def run_source_updates(self, signals):
        # Closed rounds still receive later native fees/corrections. Account
        # owns their collection independently of active Guardian sessions.
        # Its own options.account output never causes another native read.
        await run_change_worker(signals, self.collect_source,
            topics={'runner.options.financial', 'runner.options.context'},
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
        from ati_shared_sdk.common.options.account_evidence import account_key
        key = account_key(target)
        lock = self._snapshot_locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._snapshot(target, refresh=refresh, max_age_ms=max_age_ms)

    async def _snapshot(self, target: ExecutionTarget, *, refresh: bool, max_age_ms: int) -> dict:
        await self.guard(target)
        if refresh:
            if self.orders is None:
                raise OptionDomainError("ACCOUNT_OWNERSHIP_UNAVAILABLE", "An Orders ownership evidence source is required.", status=503)
            # Native activity reconciliation can take longer than the short
            # ownership freshness window. Collect Orders after that read so
            # its timestamp reflects the orders retained during collection.
            observation = await self.broker.option_account_observation(target)
            capabilities, ownership = await asyncio.gather(
                self.broker.option_account_capabilities(target), self.orders.option_ownership(target))
            require(observation.execution_target == ownership.execution_target == capabilities.execution_target == target,
                    "EXECUTION_TARGET_CHANGED", "Collected evidence differs from the requested scope.")
            await self.guard(target)
            await self.repository.record(observation, ownership, capabilities)
        payload = await self.repository.latest(target, max_age_ms=max_age_ms)
        await self.guard(target)
        return payload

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

    async def fees(self, target: ExecutionTarget, *, cursor: int, limit: int):
        # Fee pages are retained reporting evidence. The repository requires a
        # previously captured account/profile/generation; reconnecting or
        # losing the current broker socket must not hide closed-round fees.
        return await self.repository.fees(target, after_cursor=cursor, limit=limit)

    async def import_flex_statement(self, request):
        await self.guard(request.context)
        result = await self.broker.import_flex_statement(request)
        require(result.context == request.context and result.file_hash == request.file_hash,
                "FLEX_RECEIPT_INVALID", "Statement receipt changed context or file.")
        await self.guard(request.context)
        # The normal snapshot collector still owns Account financial projection.
        # Importing source evidence does not bypass fresh positions/ownership.
        return result.model_dump(mode="json")
