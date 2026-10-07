"""Accept Guardian closes using independent Risk authority and owned-lot locks."""

from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand


class OptionGroupService:
    def __init__(self, repository, *, guard, risk):
        self.repository, self.guard, self.risk = repository, guard, risk

    async def accept_close(self, command):
        command = OptionOrderGroupCommand.model_validate(command.model_dump(mode="json"))
        group = command.order_group
        require(group.action != "OPEN", "SERVICE_SCOPE_DENIED", "Guardian may submit only closing commands.")
        require(self.guard is not None, "ORDERS_CONTEXT_UNAVAILABLE", "A current Runner guard is required.")
        await self.guard.guard(group.execution_target)
        receipt = await self.repository.accepted(command)
        if receipt is None:
            require(self.risk is not None, "PROTECTION_UNAVAILABLE", "Orders must independently query Risk authority.")
            details = await self.risk.get(group.protection_session_id, group.execution_target)
            authority = details.close_authorization
            require(authority is not None and authority.command == command,
                    "CLOSE_PERMIT_MISMATCH", "Risk has not authorized this exact closing command.")
            permit = await self.risk.close_permit(group.intent_id, group.close_permit_id, group.execution_target)
            receipt = await self.repository.accept(command, details.spec, issuer="risk",
                guardian_instance_id=authority.guardian_instance_id, close_permit=permit)
        await self.guard.guard(group.execution_target)
        return receipt
