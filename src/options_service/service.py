"""Recoverable opening saga. Risk owns exits; Orders owns broker dispatch."""

import asyncio
import logging

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.entry_client import OptionEntryPrepared
from ati_shared_sdk.common.options.entry_risk import OptionEntryDecision, OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import CommandAccepted


class LocalOptionsService:
    def __init__(self, repository, *, risk, orders, guard, protection=None):
        self.repository, self.risk, self.orders, self.guard = repository, risk, orders, guard
        self.worker_lock = asyncio.Lock()
        self.protection = protection

    async def create(self, request, subject, command_id):
        await self.guard.guard(request.execution_target)
        return await self.repository.create(request, subject, command_id)

    async def review(self, request, subject, command_id):
        require(request.spec.confirmation.confirmed_by == subject,
                "CONFIRMATION_SUBJECT_CHANGED", "The plan must identify the authenticated user.")
        current = await self.repository.read(request.spec.basket_id, subject)
        require(current["execution_target"] == request.spec.execution_target.model_dump(mode="json"),
                "EXECUTION_TARGET_CHANGED", "Plan context differs from the basket.")
        await self.guard.guard(request.spec.execution_target)
        identity = self.repository.operation_id(request.spec.basket_id, subject, command_id)
        entry = OptionEntryRequest(context=request.spec.execution_target, spec=request.spec,
            command_id="review_" + identity, round_id="preview_" + identity,
            order_group_id="preview_group_" + identity, intent_id="preview_intent_" + identity)
        decision = OptionEntryDecision.model_validate((await self.risk.evaluate(entry)).model_dump(mode="json"))
        require(decision.request_hash == digest(entry.model_dump(mode="json")), "ENTRY_RESPONSE_INVALID", "Risk reviewed another plan.")
        await self.guard.guard(request.spec.execution_target)
        return await self.repository.save_review(request, subject, command_id, decision)

    async def confirm(self, basket_id, request, subject, command_id):
        current = await self.repository.read(basket_id, subject)
        from ati_shared_sdk.common.options.models import ExecutionTarget
        await self.guard.guard(ExecutionTarget.model_validate(current["execution_target"]))
        return await self.repository.confirm(basket_id, request, subject, command_id)

    async def start(self, basket_id, request, subject, command_id):
        await self.guard.guard(request.execution_target)
        return await self.repository.start(basket_id, request, subject, command_id)

    async def advance(self, round_id):
        async with self.worker_lock:
            current = await self.repository.round(round_id)
            entry = OptionEntryRequest.model_validate(current["entry_request"])
            await self.guard.guard(entry.context)
            if current["state"] == "PREPARING":
                # Prepare recovers its original receipt before reassessing.
                # Re-evaluating first could reject a reservation whose response
                # was lost and incorrectly free this basket for another round.
                preparation = OptionEntryPrepared.model_validate((await self.risk.prepare(entry)).model_dump(mode="json")).check(entry)
                current.update(state="OPEN_REQUESTED", preparation=preparation.model_dump(mode="json"))
                current["grant"]["status"] = "CONSUMED"
                await self.repository.transition(round_id, "PREPARING", current)
                current = await self.repository.round(round_id)
            if current["state"] == "OPEN_REQUESTED":
                preparation = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
                command = preparation.protection.entry_authorization.command
                # Intake retries use exactly the retained command. This never
                # invokes native submit; Orders alone controls that boundary.
                accepted = CommandAccepted.model_validate((await self.orders.submit_group(command)).model_dump(mode="json"))
                require(accepted.command_id == command.order_group.command_id and accepted.resource_id == command.order_group.order_group_id,
                        "ORDERS_RESPONSE_INVALID", "Orders accepted another group.")
                current.update(state="OPEN_ACCEPTED", accepted=accepted.model_dump(mode="json"))
                await self.repository.transition(round_id, "OPEN_REQUESTED", current)
            return await self.repository.round(round_id)

    async def run_once(self):
        for identity in await self.repository.pending():
            try:
                await self.advance(identity)
                await self.reconcile(identity)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # One unavailable round must not stop other baskets. Never
                # reinterpret a lost preparation/intake response as no effect.
                code = getattr(exc, "code", "LOCAL_OPENING_UNAVAILABLE")
                current = await self.repository.round(identity)
                if current["state"] in {"PREPARING", "OPEN_REQUESTED"}:
                    current["reasons"] = [code]
                    await self.repository.transition(identity, current["state"], current)
                logging.getLogger(__name__).warning("Local round %s remains pending: %s", identity, code)

    async def reconcile(self, round_id):
        from ati_shared_sdk.common.options.protection import ProtectionDetails
        current = await self.repository.round(round_id)
        if current["state"] in {"PREPARING", "OPEN_REQUESTED", "BLOCKED", "CLOSED"} or self.protection is None:
            return current
        entry = OptionEntryRequest.model_validate(current["entry_request"])
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        identity = prepared.protection.session.protection_session_id
        await self.guard.guard(entry.context)
        details = ProtectionDetails.model_validate((await self.protection.get(identity, entry.context)).model_dump(mode="json"))
        require(details.spec == entry.spec and details.session.round_id == round_id
                and details.session.execution_target == entry.context and details.session.protection_session_id == identity,
                "PROTECTION_SCOPE_CHANGED", "Risk returned another protected round.")
        await self.guard.guard(entry.context)
        state = "OPEN_ACCEPTED" if details.session.status == "PREPARED" else details.session.status
        if state == "CLOSED":
            require(details.terminal_receipt is not None and details.session.active_close_group_id is None,
                    "ROUND_TERMINAL_PROOF_REQUIRED", "Closure requires Risk's retained terminal reconciliation.")
        expected = current["state"]
        current.update(state=state, protection=details.model_dump(mode="json"), reasons=details.health_reasons)
        await self.repository.transition(round_id, expected, current)
        return await self.repository.round(round_id)
