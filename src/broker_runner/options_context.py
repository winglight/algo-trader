"""Verify real adapter/profile identity before acquiring a durable option fence."""

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from algo_trader_broker_sdk.options import OptionConnectionContext, OptionContextRequest, OptionScope, OptionVerifiedAccount
from algo_trader_broker_sdk.options_capabilities import require_options_extension
from algo_trader_broker_sdk.options_events import OptionRawEvent
from algo_trader_broker_sdk.submission_gate import SubmissionGate, order_fingerprint
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget

from .account_observation import execution_account_environment
from .account_security import account_ref_hash
from .options_context_repository import OptionContextRepository, VerifiedOptionConnection


class RunnerOptionContext:
    def __init__(self, repository: OptionContextRepository, *, profile_service,
                 active_adapter: Callable, active_profile: Callable, selected_profile: Callable,
                 switch_guard: Callable,
                 runner_instance_id: str | None = None, journal=None, normalizer=None, certificates=None, calendar_rules=None,
                 ib_account_mode: str | None = None):
        self.repository = repository
        self.profiles = profile_service
        self.active_adapter, self.active_profile = active_adapter, active_profile
        self.selected_profile, self.switch_guard = selected_profile, switch_guard
        self.ib_account_mode = ib_account_mode
        self.instance = runner_instance_id or str(uuid4())
        self._nonce = str(uuid4())
        self._bound: tuple[VerifiedOptionConnection, ExecutionTarget, str] | None = None
        self._bound_adapter = None
        self._lock = asyncio.Lock()
        self._recoveries = {}
        self.journal = journal
        self.normalizer = normalizer
        self.activity_calendar_sink = None
        self._event_binding = None
        self.certificates = certificates  # Historical metadata; never trade authority.
        from .options_calendar_rules import BrokerCalendarRules
        self.calendar_rules = calendar_rules or BrokerCalendarRules()

    def connection_changed(self):
        # Called synchronously by the runner connection listener. In-flight
        # awaits cannot hide a disconnect/reconnect that reused a timestamp.
        self._nonce = str(uuid4())
        self._recoveries.clear()
        if self._event_binding is not None:
            adapter, verified = self._event_binding
            self._event_binding = None
            adapter.set_option_event_handler(verified, None)

    def connection_notice(self, state, payload):
        """IB 1102 preserves an existing physical session, not a new epoch.

        All other notices and any uncertain/changed session still invalidate.
        Profile revisions remain independently checked by _current/_matches.
        """
        try:
            if (state == "restored" and payload.get("code") == 1102
                    and payload.get("reconnect_reason") == "ib_error_1102"
                    and self._bound is not None and self._bound[0].broker == "IBKR"):
                proof = self._bound[0]
                active = self.active_adapter()
                if (active is self._bound_adapter and self._nonce == proof.connection_nonce
                        and self.active_profile() == proof.profile_id):
                    observed = active.connection_state_snapshot()
                    connected = observed.connected_since
                    notified = payload.get("connected_since")
                    if (observed.connected and isinstance(connected, datetime)
                            and connected.tzinfo is not None
                            and isinstance(notified, datetime) and notified.tzinfo is not None
                            and utc_string(connected) == proof.connected_at
                            and utc_string(notified) == proof.connected_at):
                        return
        except Exception:
            # Missing/unreliable telemetry must never suppress fencing.
            pass
        self.connection_changed()

    async def _current(self, profile_id):
        require(self.profiles is not None, "ACCOUNT_REGISTRY_UNAVAILABLE", "Account registry is required.")
        await self.switch_guard()
        require(self.active_profile() == profile_id and await self.selected_profile() == profile_id,
                "EXECUTION_TARGET_CHANGED", "The selected broker profile changed.")
        active = self.active_adapter()
        require_options_extension(active)
        profile = await self.profiles.repository.get_profile(profile_id)
        require(profile is not None and profile.enabled and profile.current_broker_account_id and profile.deleted_at is None,
                "ACCOUNT_REGISTRY_UNAVAILABLE", "The selected profile has no enabled account.")
        require(profile.configuration_status == "valid", "ACCOUNT_PROFILE_UNREADY", "Broker profile configuration is incomplete.")
        manifest = active.manifest()
        broker = getattr(manifest, "provider_id", None)
        require(broker is not None and active.adapter_id == profile.adapter_type and manifest.adapter_id == profile.adapter_type,
                "EXECUTION_TARGET_CHANGED", "Active adapter does not match the profile.")
        account = await self.profiles.repository.account_view(profile.current_broker_account_id)
        require(account is not None and account.get("deleted_at") is None and account["profile_id"] == profile.id,
                "ACCOUNT_REGISTRY_UNAVAILABLE", "The selected profile account binding is unavailable.")
        environment = execution_account_environment(profile.environment, account, self.ib_account_mode)
        require(manifest.environment == environment and environment in {"PAPER", "LIVE"},
                "EXECUTION_TARGET_CHANGED", "The native broker environment differs from the selected mode.")
        state = active.connection_state_snapshot()
        require(state.connected and state.connected_since is not None and state.connected_since.tzinfo is not None,
                "BROKER_CONNECTION_UNAVAILABLE", "An observed live broker connection is required.")
        require(state.connected_since <= datetime.now(timezone.utc), "BROKER_CONNECTION_UNAVAILABLE", "Broker connection timestamp is in the future.")
        require(self.active_adapter() is active and self.active_profile() == profile_id,
                "EXECUTION_TARGET_CHANGED", "Broker profile changed while checking identity.")
        return active, profile, account, broker, environment, utc_string(state.connected_since), self._nonce

    @staticmethod
    def _matches(proof, current):
        _, profile, _, broker, environment, connected, nonce = current
        return (proof.profile_id, proof.profile_account_id,
                proof.connection_revision if proof.connection_revision is not None else proof.profile_revision, proof.broker,
                proof.environment, proof.connected_at, proof.connection_nonce) == (
                profile.profile_id, profile.current_broker_account_id, getattr(profile, "effective_connection_revision", profile.revision), broker,
                environment, connected, nonce)

    async def establish(self, request: OptionContextRequest) -> OptionConnectionContext:
        async with self._lock:
            current = await self._current(request.profile_id)
            if self._bound is not None and current[0] is not self._bound_adapter:
                self.connection_changed()
                current = await self._current(request.profile_id)
            active, profile, account, broker, environment, connected, nonce = current
            require((request.broker, request.environment.upper(), request.profile_account_id, request.profile_revision) ==
                    (broker, environment, profile.current_broker_account_id, profile.revision),
                    "EXECUTION_TARGET_CHANGED", "Explicit profile/account selection is no longer current.")
            if self._bound is not None and self._bound_adapter is active and self._matches(self._bound[0], current):
                proof, target, native = self._bound
                await self.repository.guard(target, proof.connection_id)
            else:
                # Resolve identity from the current connection. Switched IB
                # sessions must match the account confirmed for that mode.
                identities = getattr(active, 'option_account_identities', None)
                if callable(identities):
                    candidates = {str(account).strip() for account in await identities() if account}
                else:
                    summaries = await active.get_account_summary(None)
                    candidates = {str(item.account).strip() for item in summaries if item.account}
                native = account.get('broker_account_ref')
                if self.ib_account_mode is not None:
                    require(native and native in candidates,
                            'BROKER_ACCOUNT_IDENTITY_MISMATCH', 'Native broker account differs from the selected profile.')
                elif len(candidates) == 1:
                    native = next(iter(candidates))
                proof = VerifiedOptionConnection(broker=broker, environment=environment,
                    native_identity_hash=account_ref_hash(f"options:{broker}:{environment}", native),
                    profile_id=profile.profile_id, profile_account_id=profile.current_broker_account_id,
                    profile_revision=profile.revision, connection_revision=getattr(profile, "effective_connection_revision", profile.revision),
                    runner_instance_id=self.instance,
                    connected_at=connected, connection_nonce=nonce)
                checked = await self._current(request.profile_id)
                require(checked[0] is active and self._matches(proof, checked), "EXECUTION_TARGET_CHANGED", "Connection changed during broker account verification.")
                target = await self.repository.activate(proof)
                self._bound = proof, target, native
                self._bound_adapter = active
            await self.repository.guard(target, proof.connection_id)
            checked = await self._current(request.profile_id)
            require(checked[0] is active and self._matches(proof, checked), "EXECUTION_TARGET_CHANGED", "Connection changed while acquiring generation.")
            require(checked[1].revision == request.profile_revision, "EXECUTION_TARGET_CHANGED",
                    "Profile revision changed while verifying the explicit context request.")
            require(self._nonce == proof.connection_nonce and self.active_adapter() is active,
                    "EXECUTION_TARGET_CHANGED", "Connection changed while checking its durable generation.")
            self._attach_events(active, target, native)
            return OptionConnectionContext(scope=self.scope(target), broker=target.broker,
                profile_account_id=proof.profile_account_id, profile_revision=checked[1].revision,
                connection_id=proof.connection_id, observed_at=utc_string(datetime.now(timezone.utc)))

    def _attach_events(self, active, target, native):
        if self.journal is None:
            return
        verified = OptionVerifiedAccount(self.scope(target), target.broker, native)
        if self._event_binding == (active, verified):
            return
        if self._event_binding is not None:
            previous, old = self._event_binding
            self._event_binding = None
            previous.set_option_event_handler(old, None)

        async def persist(event):
            require(type(event) is OptionRawEvent and event.scope == verified.scope,
                    "BROKER_EVIDENCE_SCOPE_MISMATCH", "Native event differs from its captured verified scope.")
            # A delayed callback from a retired connection is historical
            # evidence, not current write authority. Its original target must
            # survive profile switches and asynchronous delivery.
            receipt = await self.journal.receive(target, source=event.source, raw_payload=event.raw_payload,
                                                 native_event_id=event.native_event_id)
            signals = getattr(self.journal, 'signals', None)
            if event.delivery == 'PUSH' and signals is not None:
                signals.notify('runner.options.native', account_key(target))
            if self.normalizer is not None:
                await self.normalizer.process(active, target, receipt.raw.receipt_id)

        active.set_option_event_handler(verified, persist)
        self._event_binding = active, verified

    @staticmethod
    def scope(target: ExecutionTarget) -> OptionScope:
        return OptionScope(protocol_version="options/1.0", execution_target=account_key(target), profile_id=target.profile_id,
            expected_generation=target.expected_generation, account=target.account_id, environment=target.environment.lower())

    async def guard(self, scope: OptionScope):
        if self._bound is None:
            raise OptionDomainError("OPTION_CONTEXT_REQUIRED", "Establish an explicit verified option connection first.", status=409)
        proof, target, native = self._bound
        if (scope != self.scope(target) and scope not in self._recoveries
                and target.broker == 'IBKR' and target.environment == 'PAPER'
                and scope.expected_generation < target.expected_generation):
            original = target.model_copy(update={'expected_generation': scope.expected_generation})
            if self.scope(original) == scope:
                # Historical registry proof and the same current native account
                # restore reads/cancels/reductions only; entry remains fenced.
                from ati_shared_sdk.common.options.connection_recovery import OptionConnectionRecovery
                await self.recover(OptionConnectionRecovery(original=original, current=target))
                proof, target, native = self._bound
        recovery = self._recoveries.get(scope)
        require(scope == self.scope(target) or recovery is not None and recovery.current == target
                and recovery.connection_id == proof.connection_id,
                "EXECUTION_TARGET_CHANGED", "Request context differs from the active verified option connection.")
        current = await self._current(target.profile_id)
        await self._guard_bound(proof, target, current)
        return current[0], native

    async def _guard_bound(self, proof, target, current):
        require(self._bound_adapter is current[0] and self._matches(proof, current), "EXECUTION_TARGET_CHANGED", "Connection or profile revision changed.")
        await self.repository.guard(target, proof.connection_id)
        require(self._nonce == proof.connection_nonce and self.active_adapter() is current[0],
                "EXECUTION_TARGET_CHANGED", "Connection changed while checking its durable generation.")

    async def recover(self, request):
        from ati_shared_sdk.common.options.connection_recovery import OptionConnectionRecoveryReceipt
        current = await self.current_target()
        require(current == request.current, 'EXECUTION_TARGET_CHANGED', 'Recovery must name the actual current connection.')
        await self.repository.historical_context(request.original, current)
        active, native = await self.guard(self.scope(current))
        register = getattr(active, 'register_option_recovery', None)
        require(callable(register), 'RECOVERY_UNSUPPORTED', 'The adapter must preserve independent recovered read scopes.')
        register(OptionVerifiedAccount(self.scope(request.original), current.broker, native),
                 OptionVerifiedAccount(self.scope(current), current.broker, native))
        receipt = OptionConnectionRecoveryReceipt(**request.model_dump(mode='json'),
            connection_id=self._bound[0].connection_id, registered_at=utc_string(datetime.now(timezone.utc)))
        self._recoveries[self.scope(request.original)] = receipt
        if self.journal is not None and self.journal.signals is not None:
            self.journal.signals.notify('runner.options.context', account_key(current))
        return receipt

    async def recovery_context(self, scope):
        await self.guard(scope)
        return self._recoveries.get(scope)

    async def current_account(self, scope: OptionScope):
        active, native = await self.guard(scope)
        return active, OptionVerifiedAccount(scope, self._bound[1].broker, native)

    async def execution_scope(self, target):
        from ati_shared_sdk.common.options.account_evidence import execution_account_key

        current = await self.current_target()
        require(execution_account_key(target) == execution_account_key(current),
                'EXECUTION_TARGET_CHANGED', 'The selected option account or profile changed.')
        return self.scope(current)

    async def current_target(self):
        """Use the already selected, connected broker account without a setup step."""
        selected = await self.selected_profile()
        require(bool(selected), 'OPTION_CONTEXT_REQUIRED', 'Select and connect an option broker account in the main account page.')
        current = await self._current(selected)
        bound = self._bound
        if bound is not None and self._bound_adapter is current[0] and self._matches(bound[0], current):
            proof, target, _ = bound
            await self._guard_bound(proof, target, current)
            return target
        _, profile, _, broker, environment, _, _ = current
        await self.establish(OptionContextRequest(protocol_version='options/1.0', broker=broker,
            environment=environment.lower(), profile_id=profile.profile_id,
            profile_account_id=profile.current_broker_account_id, profile_revision=profile.revision))
        target = self._bound[1]
        await self.guard(self.scope(target))
        return target

    async def diagnostic_target(self, active):
        """Validate an existing binding without establishing or connecting it."""
        require(self._bound is not None and self._bound_adapter is active,
            'OPTION_CONTEXT_REQUIRED', 'No existing option context for this adapter.')
        target = self._bound[1]
        checked, _ = await self.guard(self.scope(target))
        require(checked is active, 'EXECUTION_TARGET_CHANGED', 'Diagnostic adapter changed.')
        return target

    async def capability_read(self, scope, *, permissions=False):
        """Read native software support; no attestation or approval prerequisite."""
        from algo_trader_broker_sdk import dataclass_to_payload
        from algo_trader_broker_sdk.options import option_from_payload
        from algo_trader_broker_sdk.options_account import OptionAccountPermissions
        from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
        from ati_shared_sdk.common.broker.options_validation import validate_read_response
        active, verified = await self.current_account(scope)
        active.bind_option_account(verified)
        if permissions:
            result = option_from_payload(OptionAccountPermissions,
                dataclass_to_payload(await active.option_account_permissions(scope)))
            validate_read_response(scope, result, adapter_id=active.adapter_id)
            checked, _ = await self.guard(scope)
            require(checked is active, "EXECUTION_TARGET_CHANGED", "Adapter changed while reading account state.")
            return result
        caps = option_from_payload(OptionCapabilities, dataclass_to_payload(await active.option_capabilities(scope)))
        validate_read_response(scope, caps, adapter_id=active.adapter_id)
        checked, _ = await self.guard(scope)
        require(checked is active, "EXECUTION_TARGET_CHANGED", "Adapter changed while reading software support.")
        return caps

    async def certified_read(self, scope, *, permissions=False):
        # Compatibility for stored integrations. No certificate is consumed.
        return await self.capability_read(scope, permissions=permissions)

    async def calendar_with_rules(self, query):
        from algo_trader_broker_sdk import dataclass_to_payload
        from algo_trader_broker_sdk.options import option_from_payload
        from algo_trader_broker_sdk.options_calendar import OptionCalendar
        from ati_shared_sdk.common.broker.options_validation import scope_of, validate_read_response
        from ati_shared_sdk.common.options.canonical import canonical_bytes
        from .options_lifecycle import OptionLifecycleArchive
        scope = scope_of(query)
        active, verified = await self.current_account(scope)
        target = self._bound[1]
        active.bind_option_account(verified)
        native = option_from_payload(OptionCalendar, dataclass_to_payload(await active.option_calendar(query)))
        validate_read_response(query, native, adapter_id=active.adapter_id)
        capabilities = await self.capability_read(scope)
        require(self.normalizer is not None and self.journal is not None, "CALENDAR_STORAGE_UNAVAILABLE", "Calendar rules need exact qualification and durable evidence.")
        contracts = {}
        for binding in query.bindings:
            result = await self.normalizer._resolve(target, active.adapter_id, binding.broker_contract_id, binding.local_symbol)
            require(result.canonical_id == binding.canonical_id, "CONTRACT_BINDING_CHANGED", "Calendar binding changed economic identity.")
            contracts[result.canonical_id] = result.contract
        calendar, applied = self.calendar_rules.apply(query, native, capabilities, contracts, provider_id=verified.broker)
        archive = OptionLifecycleArchive(self.journal.sessions)
        for rule in applied:
            reference = await archive.retain(scope, canonical_bytes(rule.model_dump(mode="json", exclude={"rule_hash"})))
            require(reference == rule.rule_hash, "CALENDAR_RULE_INVALID", "Calendar archive changed rule contents.")
        await archive.retain(scope, canonical_bytes(dict(source="REVIEWED_OPTION_CALENDAR", native=dataclass_to_payload(native),
            result=dataclass_to_payload(calendar), capability_revision=capabilities.revision)))
        checked, _ = await self.guard(scope)
        require(checked is active, "EXECUTION_TARGET_CHANGED", "Connection changed while applying broker calendar rules.")
        if self.activity_calendar_sink is not None:
            self.activity_calendar_sink(target, calendar)
        return calendar

    async def guarded_future_order(self, scope, request, *, authorize, check_authority=None):
        from algo_trader_broker_sdk import FutureOrderRequest
        require(type(request) is FutureOrderRequest and scope.environment == 'paper',
                'FUTURE_PAPER_REQUIRED', 'Guarded futures entry requires the selected paper scope.')
        return await self.guarded_stock_order(scope, request, authorize=authorize,
            check_authority=check_authority, _native_method='place_future_order_guarded')

    async def guarded_stock_order(self, scope, request, *, authorize, check_authority=None,
                                  _native_method='place_stock_order_guarded'):
        """Internal dispatch port; the caller must independently prove admission.

        It is deliberately not exposed as an unverified public write route.
        Native adapters must implement the explicit gate extension; an ordinary
        place_stock_order method cannot silently stand in for a guarded writer.
        """
        require(callable(authorize), "EXPOSURE_ADMISSION_UNAVAILABLE", "A current admission authority check is required.")
        active, native = await self.guard(scope)
        require(scope == self.scope(self._bound[1]), 'RECOVERY_REDUCE_ONLY', 'Recovered option scopes cannot submit ordinary stock orders.')
        require(_native_method in {'place_stock_order_guarded','place_future_order_guarded'} and
                getattr(active, "submission_gate_version", None) == 1 and callable(getattr(active, _native_method, None)),
                "BROKER_SUBMISSION_GUARD_UNAVAILABLE", "Adapter has no verified native submission gate.")
        require(request.account in {None, "", scope.account}, "EXECUTION_TARGET_CHANGED", "Caller cannot override the verified account.")
        prepared = deepcopy(request)
        prepared.account = native
        proof, target, _ = self._bound
        runtime = prepared.adapter_parameters.get("executionContext")
        if runtime is not None:
            require(isinstance(runtime, dict) and set(runtime) == {"profileId", "accountId"} and
                    runtime["profileId"] == target.profile_id and runtime["accountId"] in {scope.account, proof.profile_account_id},
                    "EXECUTION_TARGET_CHANGED", "Legacy execution settings differ from the verified account.")
        prepared.adapter_parameters = {key: value for key, value in prepared.adapter_parameters.items()
            if key not in {"executionContext", "executionRequestTimeoutSeconds"}}
        fingerprint = order_fingerprint(prepared)

        def current():
            require(self._bound is not None and self._bound[0] == proof and self._bound[1] == target and
                    self._nonce == proof.connection_nonce and self._bound_adapter is active and
                    self.active_adapter() is active and self.active_profile() == target.profile_id,
                    "EXECUTION_TARGET_CHANGED", "Connection changed before native send.")
            require(order_fingerprint(prepared) == fingerprint, "CONTENT_HASH_CONFLICT", "Prepared order changed before native send.")
            if check_authority is not None:
                check_authority()

        async def validate():
            checked, account = await self.guard(scope)
            require(checked is active and account == native, "EXECUTION_TARGET_CHANGED", "Native account changed during preparation.")
            require(await authorize() is None, "EXPOSURE_ADMISSION_UNAVAILABLE", "Authority check must complete explicitly or raise a rejection.")
            checked, account = await self.guard(scope)
            require(checked is active and account == native, "EXECUTION_TARGET_CHANGED", "Native account changed during authorization.")
            current()

        gate = SubmissionGate(validate, current)
        try:
            result = await getattr(active, _native_method)(prepared, gate)
            require(gate.consumed, "BROKER_SUBMISSION_GUARD_UNAVAILABLE", "Adapter did not consume the native submission gate.")
            return result
        finally:
            gate.cancel()  # A queued native worker cannot outlive a cancelled request.

    async def close(self):
        self.connection_changed()
        if self._bound is not None:
            await self.repository.invalidate(self._bound[0].connection_id)

    async def guarded_option_order(self, scope, request, *, authorize, check_authority, cancel_original=None,
                                   retain_native=None, option_shape=None, on_unconsumed=None, on_send_boundary=None,
                                   refresh_expired_open_quote=None):
        active, verified = await self.current_account(scope)
        require(scope == self.scope(self._bound[1]) or cancel_original is not None
            or bool(request.legs) and all(leg.position_effect == 'CLOSE' for leg in request.legs),
            'RECOVERY_REDUCE_ONLY', 'A recovered scope can only cancel or close its existing option exposure.')
        operation = "submit_option_order_guarded" if cancel_original is None else "cancel_option_order_guarded"
        require(getattr(active, "submission_gate_version", None) == 1 and callable(getattr(active, operation, None)),
                "BROKER_SUBMISSION_GUARD_UNAVAILABLE", "Adapter needs an explicit native option submission gate.")
        active.bind_option_account(verified)
        if cancel_original is None and getattr(active, "option_native_preparation_version", None) == 1:
            require(retain_native is not None and option_shape is not None, "NATIVE_PREPARATION_UNAVAILABLE",
                    "Native option order IDs and payload must be durably retained before send.")
        if cancel_original is not None and getattr(active, "option_native_cancel_preparation_version", None) == 1:
            require(retain_native is not None, "NATIVE_PREPARATION_UNAVAILABLE",
                    "Native cancellation identity must be durably retained before send.")
        original, nonce, fingerprint = self._bound, self._nonce, order_fingerprint(request)

        def check_binding():
            require(self._bound == original and self._nonce == nonce and self.active_adapter() is active
                    and self.active_profile() == scope.profile_id and order_fingerprint(request) == fingerprint,
                    "EXECUTION_TARGET_CHANGED", "Connection or exact native command changed before send.")

        def current():
            check_binding()
            check_authority()

        async def validate():
            checked, account = await self.current_account(scope)
            require(checked is active and account == verified, "EXECUTION_TARGET_CHANGED", "Native option account changed.")
            await authorize()
            checked, account = await self.current_account(scope)
            require(checked is active and account == verified, "EXECUTION_TARGET_CHANGED", "Native option account changed during authorization.")
            if refresh_expired_open_quote is not None:
                check_binding()
                if await refresh_expired_open_quote():
                    checked, account = await self.current_account(scope)
                    require(checked is active and account == verified, "EXECUTION_TARGET_CHANGED",
                            "Native option account changed during the opening quote refresh.")
            current()
        gate = SubmissionGate(validate, current, retain_native=retain_native, option_shape=option_shape)
        try:
            result = (await active.submit_option_order_guarded(request, gate) if cancel_original is None else
                await active.cancel_option_order_guarded(request, gate, original=cancel_original))
            require(gate.consumed, "BROKER_SUBMISSION_GUARD_UNAVAILABLE", "Adapter did not consume the option submission gate.")
            return result
        except BaseException:
            # Cancel first under the gate's lock. A queued adapter worker can
            # no longer race this no-send observation by consuming afterward.
            gate.cancel()
            if not gate.consumed and on_unconsumed is not None:
                try:
                    await on_unconsumed()
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception('Could not retain fenced native no-effect proof')
            raise
        finally:
            gate.cancel()
            if on_send_boundary is not None and gate.send_boundary is not None:
                try:
                    on_send_boundary(*gate.send_boundary)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception('Could not log option submission timing')
