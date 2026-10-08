"""Recoverable opening saga. Risk owns exits; Orders owns broker dispatch."""

import asyncio
import logging

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.entry_client import OptionEntryOutcome, OptionEntryPrepared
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

    async def cancel(self, round_id, request, subject, command_id):
        await self.repository.round(round_id, subject)
        await self.guard.guard(request.context)
        return await self.repository.cancel(round_id, request, subject, command_id)

    async def advance(self, round_id):
        async with self.worker_lock:
            current = await self.repository.round(round_id)
            entry = OptionEntryRequest.model_validate(current["entry_request"])
            await self.guard.guard(entry.context)
            if current["state"] == "PREPARING":
                # Prepare recovers its original receipt before reassessing.
                # Re-evaluating first could reject a reservation whose response
                # was lost and incorrectly free this basket for another round.
                resolution = (await self.risk.cancel_preparation(entry) if current.get("cancel_requested")
                              else await self.risk.prepare_outcome(entry))
                resolution = OptionEntryOutcome.model_validate(resolution.model_dump(mode="json"))
                require(resolution.request == entry, "ENTRY_OUTCOME_INVALID", "Risk resolved another round.")
                if resolution.state != "PREPARED":
                    current.update(state="BLOCKED" if resolution.state == "REJECTED" else "CANCELED",
                        resolution=resolution.model_dump(mode="json"), reasons=resolution.reasons, entry_counted=False)
                    current["grant"]["status"] = "REVOKED"
                    await self.repository.transition(round_id, "PREPARING", current)
                    return await self.repository.round(round_id)
                preparation = resolution.preparation.check(entry)
                current.update(state="OPEN_REQUESTED", preparation=preparation.model_dump(mode="json"))
                current["grant"]["status"] = "CONSUMED"
                await self.repository.transition(round_id, "PREPARING", current)
                current = await self.repository.round(round_id)
            if current.get("cancel_requested") and current["state"] not in {"CLOSED", "BLOCKED", "CANCELED", "PREPARING"}:
                return await self._cancel_prepared(current, entry)
            if current["state"] == "OPEN_REQUESTED":
                preparation = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
                if self.protection is not None:
                    details = await self.protection.get(preparation.protection.session.protection_session_id, entry.context)
                    if details.session.status == "CLOSED" or details.close_reason is not None:
                        current["state"] = "OPEN_CANCEL_REQUESTED"
                        await self.repository.transition(round_id, "OPEN_REQUESTED", current)
                        return await self.reconcile(round_id)
                command = preparation.protection.entry_authorization.command
                # Intake retries use exactly the retained command. This never
                # invokes native submit; Orders alone controls that boundary.
                accepted = CommandAccepted.model_validate((await self.orders.submit_group(command)).model_dump(mode="json"))
                require(accepted.command_id == command.order_group.command_id and accepted.resource_id == command.order_group.order_group_id,
                        "ORDERS_RESPONSE_INVALID", "Orders accepted another group.")
                current.update(state="OPEN_ACCEPTED", accepted=accepted.model_dump(mode="json"))
                await self.repository.transition(round_id, "OPEN_REQUESTED", current)
            return await self.repository.round(round_id)

    async def _cancel_prepared(self, current, entry):
        from ati_shared_sdk.common.options.protection import ProtectionCloseRequest
        require(self.protection is not None, "PROTECTION_UNAVAILABLE", "Prepared cancellation requires Guardian controls.")
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        identity = prepared.protection.session.protection_session_id
        details = await self.protection.get(identity, entry.context)
        if details.session.status == "CLOSED":
            if current["state"] == "OPEN_REQUESTED":
                expected = current["state"]
                current["state"] = "OPEN_CANCEL_REQUESTED"
                await self.repository.transition(current["round_id"], expected, current)
            return await self.reconcile(current["round_id"])
        if not current.get("cancel_close_request"):
            request = ProtectionCloseRequest(context=entry.context, command_id=current["cancel_requested"]["command_id"],
                expected_version=details.session.resource_version, reason="USER")
            expected = current["state"]
            current.update(state="OPEN_CANCEL_REQUESTED", cancel_close_request=request.model_dump(mode="json"))
            if not await self.repository.transition(current["round_id"], expected, current):
                return await self.repository.round(current["round_id"])
            current = await self.repository.round(current["round_id"])
        request = ProtectionCloseRequest.model_validate(current["cancel_close_request"])
        try:
            await self.protection.request_close(identity, request)
        except Exception as exc:
            if getattr(exc, "code", None) == "VERSION_CONFLICT":
                # An explicit CAS rejection has no effect; only then may the
                # same user intent refresh its internally derived Risk version.
                details = await self.protection.get(identity, entry.context)
                current = await self.repository.round(current["round_id"])
                current["cancel_close_request"] = {**request.model_dump(mode="json"), "expected_version": details.session.resource_version}
                await self.repository.transition(current["round_id"], current["state"], current)
                return current
            raise
        # Guardian independently cancels/intake-fences, reconciles and releases.
        # Persisted close request IDs and versions survive response loss.
        return await self.reconcile(current["round_id"])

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
        if current["state"] in {"PREPARING", "OPEN_REQUESTED", "BLOCKED", "CLOSED", "CANCELED"} or self.protection is None:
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
            proof = details.terminal_receipt
            if proof.request.unaccepted_command is not None or (proof.terminal_groups and
                    all(group.unsent_cancellation is not None for group in proof.terminal_groups)):
                current["entry_counted"] = False
                current["grant"]["status"] = "REVOKED"
        expected = current["state"]
        current.update(state=state, protection=details.model_dump(mode="json"), reasons=details.health_reasons)
        await self.repository.transition(round_id, expected, current)
        return await self.repository.round(round_id)
