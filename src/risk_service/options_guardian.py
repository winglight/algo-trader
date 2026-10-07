"""Independent Risk Guardian lease recovery; never depends on Options liveness."""

import asyncio
import logging
from datetime import datetime, timezone
from uuid import uuid4

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim, WriterLeaseRenew

LOGGER = logging.getLogger(__name__)


class OptionGuardian:
    def __init__(self, repository, *, orders=None, instance_id=None):
        self.repository, self.orders = repository, orders
        self.instance_id = instance_id or "guardian-" + str(uuid4())
        self._task = None

    def _orders(self):
        require(self.orders is not None, "GUARDIAN_ORDERS_UNAVAILABLE", "Guardian needs the authenticated Orders client.")
        return self.orders

    async def prepare(self, estimate, spec, *, orders_checkpoint):
        identity = self.repository.session_id(spec.execution_target, estimate.owner_id)
        lease = await self._orders().claim_writer(identity, WriterLeaseClaim(context=spec.execution_target,
            guardian_instance_id=self.instance_id, command_id="prepare-" + str(uuid4())))
        return await self.repository.prepare(estimate, spec, orders_checkpoint=orders_checkpoint, lease=lease)

    async def heartbeat(self, details):
        state, orders = details.session, self._orders()
        # Orders DB decides validity. Local time only chooses claim versus renewal.
        if state.guardian_owner == self.instance_id and state.lease_expires_at is not None and utc_datetime(state.lease_expires_at) > datetime.now(timezone.utc):
            lease = await orders.renew_writer(state.protection_session_id, WriterLeaseRenew(context=state.execution_target,
                guardian_instance_id=self.instance_id, guardian_epoch=state.guardian_epoch, command_id="renew-" + str(uuid4())))
        else:
            lease = await orders.claim_writer(state.protection_session_id, WriterLeaseClaim(context=state.execution_target,
                guardian_instance_id=self.instance_id, expected_epoch=state.guardian_epoch, command_id="recover-" + str(uuid4())))
        return await self.repository.record_lease(lease)

    async def run_once(self):
        after = ""
        while True:
            batch = await self.repository.active(after=after)
            for details in batch:
                try:
                    await self.heartbeat(details)
                except OptionDomainError as exc:
                    LOGGER.warning("Option Guardian session %s unavailable: %s", details.session.protection_session_id, exc.code)
            if len(batch) < 100:
                return
            after = batch[-1].session.protection_session_id

    async def _run(self):
        while True:
            started = asyncio.get_running_loop().time()
            try:
                await self.run_once()
            except Exception:
                LOGGER.exception("Option Guardian recovery pass failed")
            await asyncio.sleep(max(0, 5 - (asyncio.get_running_loop().time() - started)))

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="option-guardian")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
