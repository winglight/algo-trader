"""Orders-only transport for the conditional Paper futures writer."""
from asyncio import get_running_loop, timeout
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from secrets import compare_digest, token_urlsafe
from typing import Any

from algo_trader_broker_sdk import FutureOrderRequest
from algo_trader_broker_sdk.serialization import dataclass_from_payload, dataclass_to_payload
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from pydantic import Field

from src.copilot_conditional_service_auth import BindCommand, ReleaseAuthority

from .copilot_conditional_entry import bind_on_arm, bind_release, send_guarded

TOKEN_LIMIT = 256


class ReleaseCommand(ReleaseAuthority):
    command_id: str = Field(alias="commandId", pattern=r"^copilot-plan:[0-9a-f]{64}$")
    order: dict[str, Any]


@dataclass
class RetainedArm:
    token: str
    spec: BindCommand
    account: object
    consumed: bool = False


def utc_now():
    return datetime.now(timezone.utc)


class ConditionalDispatch:
    def __init__(self, *, clock=utc_now):
        self._armed = {}
        self.clock = clock

    def _lookup_control(self, app):
        control = getattr(app.state, "admission_control", None)
        require(control is not None and control.ordinary_context is not None,
                "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE", "The existing native writer lock is required.")
        return control

    async def bind(self, app, request):
        now = self.clock()
        self._armed = {key:value for key,value in self._armed.items()
                       if value.account.plan_expires_at > now}
        require(now.timestamp() < request.expires_at <= (now + timedelta(days=1)).timestamp(),
                "COPILOT_CONDITIONAL_EXPIRED", "Arm expiry is outside the permitted window.")
        control = self._lookup_control(app)
        original = self._armed.get(request.command_id)
        if original is None:
            require(len(self._armed) < TOKEN_LIMIT, "COPILOT_CONDITIONAL_CAPACITY_UNAVAILABLE",
                    "There are too many in-flight conditional arms.")
            account = await bind_on_arm(control.ordinary_context,
                                        datetime.fromtimestamp(request.expires_at, timezone.utc), clock=self.clock)
            if request.command_id not in self._armed:
                require(len(self._armed) < TOKEN_LIMIT, "COPILOT_CONDITIONAL_CAPACITY_UNAVAILABLE",
                        "There are too many in-flight conditional arms.")
                self._armed[request.command_id] = RetainedArm(token_urlsafe(32), request, account)
            original = self._armed[request.command_id]
        require(not original.consumed and original.spec == request,
                "COPILOT_CONDITIONAL_BINDING_CHANGED", "Cannot replace or reuse an existing arm.")
        control.ordinary_context.current(original.account.scope)
        return {"token":original.token, "nativeAccount":original.account.scope.native_account,
                "expiresAt":original.spec.expires_at}

    async def release(self, app, command):
        arm = self._armed.get(command.command_id)
        if arm is None or arm.consumed or not compare_digest(arm.token, command.token):
            require(False, "COPILOT_CONDITIONAL_BINDING_CHANGED", "Original conditional arm is unavailable.")
        arm.consumed = True  # Admit at most one attempt; never restore after loss/restart.
        require(set(command.order) <= {field.name for field in fields(FutureOrderRequest)},
                "COPILOT_CONDITIONAL_ENTRY_INVALID", "Unexpected native order fields.")
        try:
            order = dataclass_from_payload(FutureOrderRequest, command.order)
        except (TypeError, ValueError) as exc:
            raise OptionDomainError("COPILOT_CONDITIONAL_ENTRY_INVALID", "The native futures order is malformed.") from exc
        require(order.account == arm.account.scope.native_account and not order.adapter_parameters
                and order.contract_id == arm.spec.contract_id and order.local_symbol == arm.spec.local_symbol,
                "COPILOT_CONDITIONAL_BINDING_CHANGED", "Order differs from the private conditional arm.")
        now_stamp = self.clock().timestamp()
        require(all(now_stamp - 5 < value <= now_stamp
                    for value in (command.quote_checked_at, command.risk_checked_at)),
                "COPILOT_CONDITIONAL_EXPIRED", "Risk or price evidence is no longer fresh.")
        control = self._lookup_control(app)
        authority = control.ordinary_context
        active, native = await authority.guard(arm.account.scope)
        require(native == order.account, "COPILOT_CONDITIONAL_BINDING_CHANGED",
                "Native connection changed since arming.")
        release = bind_release(arm.account, order,
                               risk_checked_at=datetime.fromtimestamp(command.risk_checked_at, timezone.utc),
                               quote_checked_at=datetime.fromtimestamp(command.quote_checked_at, timezone.utc),
                               clock=self.clock)
        # The same writer lock and ordinary risk/quantity checks as any native futures write.
        # Before final consume, prevent an orphaned request from holding the
        # writer indefinitely. Native acknowledgement keeps its own budget.
        loop = get_running_loop()
        remaining = (release.expires_at - self.clock()).total_seconds()
        deadline = loop.time() + remaining
        budget = timeout(remaining)
        reached_native = False

        def handing_off():
            nonlocal reached_native
            require(loop.time() < deadline, "COPILOT_CONDITIONAL_EXPIRED", "Native write budget elapsed.")
            budget.reschedule(None)
            reached_native = True

        try:
            async with budget, control.ordinary(active, order) as selected:
                require(selected == arm.account.scope, "COPILOT_CONDITIONAL_BINDING_CHANGED",
                        "Writer admission did not return the armed native account.")

                async def authorize():
                    require(await control.verify_ordinary(active, order) == selected,
                            "COPILOT_CONDITIONAL_BINDING_CHANGED", "Ordinary writer account changed.")

                result = await send_guarded(authority, release, order, authorize=authorize,
                                            clock=self.clock, before_native_send=handing_off)
        except TimeoutError as exc:
            raise OptionDomainError("BROKER_ORDER_OUTCOME_UNKNOWN" if reached_native else
                                    "COPILOT_CONDITIONAL_EXPIRED",
                                    "Conditional release did not return a native receipt.") from exc
        return dataclass_to_payload(result)
