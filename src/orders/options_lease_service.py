"""Authenticated lease orchestration with an explicit Runner context guard."""

import asyncio
from typing import Protocol

from algo_trader_broker_sdk.options import OptionScope
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim, WriterLeaseRenew

from .options_leases import OptionWriterLeaseRepository


CONTEXT_GUARD_TIMEOUT_SECONDS = .75


class OptionContextGuard(Protocol):
    async def guard(self, target: ExecutionTarget) -> None: ...


class RunnerOptionContextGuard:
    def __init__(self, client: BrokerRunnerClient):
        self.client = client

    async def guard(self, target: ExecutionTarget) -> None:
        scope = OptionScope(protocol_version="options/1.0", execution_target=account_key(target),
            profile_id=target.profile_id, account=target.account_id,
            environment=target.environment.lower(), expected_generation=target.expected_generation)
        deadline = asyncio.timeout(CONTEXT_GUARD_TIMEOUT_SECONDS)
        try:
            async with deadline:
                await self.client.guard_option_context(scope)
        except TimeoutError as error:
            if not deadline.expired():
                raise
            raise OptionDomainError("BROKER_OPTIONS_TRANSPORT_UNAVAILABLE",
                "Broker Runner did not verify the execution context within the guard deadline.", status=503) from error


class OptionWriterLeaseService:
    def __init__(self, repository: OptionWriterLeaseRepository, guard: OptionContextGuard | None):
        self.repository, self.guard = repository, guard

    async def _guard(self, target):
        if self.guard is None:
            raise OptionDomainError("ORDERS_CONTEXT_UNAVAILABLE", "A scoped Runner context guard is required.", status=503)
        await self.guard.guard(target)

    async def claim(self, session_id: str, request: WriterLeaseClaim):
        await self._guard(request.context)
        receipt = await self.repository.claim(session_id, request)
        await self._guard(request.context)
        return receipt

    async def renew(self, session_id: str, request: WriterLeaseRenew):
        await self._guard(request.context)
        receipt = await self.repository.renew(session_id, request)
        await self._guard(request.context)
        return receipt

    async def get(self, session_id: str, target: ExecutionTarget):
        # This is Orders' retained lease, not permission to send to a broker.
        # Reconnection cannot make local ownership evidence unreadable.
        return await self.repository.get(target, session_id)
