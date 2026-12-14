"""Orders-owned writer leases and Runner context checks for financial actions."""

import asyncio
from typing import Protocol

from algo_trader_broker_sdk.options import OptionScope
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.options.account_evidence import account_key, execution_account_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim, WriterLeaseRenew

from .options_leases import OptionWriterLeaseRepository


CONTEXT_GUARD_TIMEOUT_SECONDS = .75


class OptionContextGuard(Protocol):
    async def guard(self, target: ExecutionTarget) -> None: ...


class RunnerOptionContextGuard:
    def __init__(self, client: BrokerRunnerClient):
        self.client = client

    async def execution_target(self, target: ExecutionTarget) -> ExecutionTarget:
        try:
            async with asyncio.timeout(CONTEXT_GUARD_TIMEOUT_SECONDS):
                current = await self.client.current_option_context()
        except TimeoutError as error:
            raise OptionDomainError("BROKER_OPTIONS_TRANSPORT_UNAVAILABLE",
                "Broker Runner did not verify the option account within the guard deadline.", status=503) from error
        require(execution_account_key(current) == execution_account_key(target),
                'EXECUTION_TARGET_CHANGED', 'The selected option account or profile changed.')
        return current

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


async def current_execution_target(guard, target):
    resolve = getattr(guard, 'execution_target', None)
    if resolve is not None:
        return await resolve(target)
    await guard.guard(target)
    return target


class OptionWriterLeaseService:
    def __init__(self, repository: OptionWriterLeaseRepository, guard: OptionContextGuard | None):
        self.repository, self.guard = repository, guard

    async def _guard(self, target):
        if self.guard is None:
            raise OptionDomainError("ORDERS_CONTEXT_UNAVAILABLE", "A scoped Runner context guard is required.", status=503)
        await current_execution_target(self.guard, target)

    async def claim(self, session_id: str, request: WriterLeaseClaim):
        if request.expected_epoch:
            # A positive expected epoch can only reclaim an existing lease.
            # Orders fences the account, profile, epoch and emergency owner in
            # one transaction. Broker checks still apply to group admission
            # and dispatch, where the lease alone cannot authorize an order.
            return await self.repository.claim(session_id, request)
        await self._guard(request.context)
        receipt = await self.repository.claim(session_id, request)
        await self._guard(request.context)
        return receipt

    async def renew(self, session_id: str, request: WriterLeaseRenew):
        return await self.repository.renew(session_id, request)

    async def get(self, session_id: str, target: ExecutionTarget):
        # This is Orders' retained lease, not permission to send to a broker.
        # Reconnection cannot make local ownership evidence unreadable.
        return await self.repository.get(target, session_id)
