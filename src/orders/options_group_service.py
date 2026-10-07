"""Accept openings and Guardian closes using independent Risk authority."""

import asyncio
import logging

from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
from .options_dispatch import OptionGroupDispatchRepository

LOGGER = logging.getLogger(__name__)


class OptionGroupService:
    def __init__(self, repository, *, guard, risk, runner=None):
        self.repository, self.guard, self.risk = repository, guard, risk
        self.runner = runner
        self.dispatches = OptionGroupDispatchRepository(repository.sessions)

    async def _authority(self, command):
        group = command.order_group
        require(self.risk is not None, "PROTECTION_UNAVAILABLE", "Orders must independently query Risk authority.")
        details = await self.risk.get(group.protection_session_id, group.execution_target)
        require(details.close_authorization is not None and details.close_authorization.command == command,
                "CLOSE_PERMIT_MISMATCH", "Risk has not authorized this exact closing command.")
        permit = await self.risk.close_permit(group.intent_id, group.close_permit_id, group.execution_target)
        return details, permit

    async def authorize_dispatch(self, command):
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "A current Runner guard is required.")
        await self.guard.guard(command.order_group.execution_target)
        if command.order_group.action == "OPEN":
            require(self.risk is not None, "PROTECTION_UNAVAILABLE", "Risk opening authority is required.")
            approval = await self.dispatches.authorize_entry(command, await self.risk.authorize_entry(command))
        else:
            details, permit = await self._authority(command)
            approval = await self.dispatches.authorize(command, details, permit)
        await self.guard.guard(command.order_group.execution_target)
        return approval

    async def dispatch(self, command):
        require(self.runner is not None and self.guard is not None, "OPTION_DISPATCH_UNAVAILABLE", "An authenticated Runner transport is required.")
        group = command.order_group
        await self.guard.guard(group.execution_target)
        state = await self.repository.details(group.execution_target, group.order_group_id)
        recover = state["order_group"]["status"] in {"SENDING", "SUBMISSION_UNKNOWN"}
        if not recover:
            if group.action == "OPEN":
                require(self.risk is not None, "PROTECTION_UNAVAILABLE", "Risk opening authority is required.")
                reservation = await self.risk.entry_reservation(command)
                await self.risk.claim_entry(command, expected_version=reservation.resource_version)
                approval = await self.risk.authorize_entry(command)
                owner = approval.guardian_instance_id
            else:
                details, _ = await self._authority(command)
                owner = details.close_authorization.guardian_instance_id
            recover = not await self.dispatches.begin(command, owner)
        try:
            receipt = await self.runner.submit_option_group(command, recover=recover)
            await self.dispatches.finish(command, receipt)
            return receipt
        except BaseException:
            if not recover:
                await self.dispatches.finish(command)
            raise

    async def run_once(self):
        for command in await self.dispatches.pending():
            try:
                await self.dispatch(command)
            except OptionDomainError as exc:
                LOGGER.warning("Option group %s awaits dispatch/reconciliation: %s", command.order_group.order_group_id, exc.code)

    async def run(self):
        while True:
            try:
                await self.run_once()
            except Exception:
                LOGGER.exception("Option group dispatch pass failed")
            await asyncio.sleep(1)

    async def accept_close(self, command):
        command = OptionOrderGroupCommand.model_validate(command.model_dump(mode="json"))
        group = command.order_group
        require(group.action != "OPEN", "SERVICE_SCOPE_DENIED", "Guardian may submit only closing commands.")
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "A current Runner guard is required.")
        await self.guard.guard(group.execution_target)
        receipt = await self.repository.accepted(command)
        if receipt is None:
            details, permit = await self._authority(command)
            authority = details.close_authorization
            receipt = await self.repository.accept(command, details.spec, issuer="risk",
                guardian_instance_id=authority.guardian_instance_id, close_permit=permit)
        await self.guard.guard(group.execution_target)
        return receipt

    async def accept_open(self, command):
        command = OptionOrderGroupCommand.model_validate(command.model_dump(mode="json"))
        group = command.order_group
        require(group.action == "OPEN", "SERVICE_SCOPE_DENIED", "Options may submit only opening commands.")
        require(self.guard is not None and self.risk is not None, "PROTECTION_UNAVAILABLE", "Runner and Risk authority are required.")
        await self.guard.guard(group.execution_target)
        receipt = await self.repository.accepted(command)
        if receipt is None:
            details = await self.risk.get(group.protection_session_id, group.execution_target)
            require(details.entry_authorization is not None and details.entry_authorization.command == command
                    and details.reservation_id == group.reservation_id, "ENTRY_COMMAND_MISMATCH", "Risk did not prepare this exact opening.")
            receipt = await self.repository.accept(command, details.spec, issuer="options",
                guardian_instance_id=details.session.guardian_owner)
        await self.guard.guard(group.execution_target)
        return receipt
