"""Native stock/future identity and send guards, independent of option admission."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone

from algo_trader_broker_sdk import FutureOrderRequest
from algo_trader_broker_sdk.submission_gate import SubmissionGate, order_fingerprint
from ati_shared_sdk.common.options.errors import require

from .account_observation import execution_account_environment


@dataclass(frozen=True)
class OrdinaryAccountScope:
    profile_id: str
    account_id: str
    native_account: str
    adapter_id: str
    environment: str
    # Historical field name; guard the connection revision, not editable fee metadata.
    profile_revision: object
    connected_since: datetime
    epoch: int
    adapter_instance: int


class OrdinaryAccountAuthority:
    """Uses only the selected broker profile and native connection/account facts.

    The selection port contains the registry and switch-lock callbacks. No option
    context, permissions, admission tables, cash budget or Guardian is consulted.
    """
    def __init__(self, selection, *, ib_account_mode: str | None = None):
        self.selection = selection
        self.ib_account_mode = ib_account_mode
        self._epoch = 0

    def connection_notice(self, state, payload):
        if state == 'restored' and payload.get('code') == 1102:
            return  # IB reports the same physical session survived.
        self._epoch += 1

    def active_profile(self):
        return self.selection.active_profile()

    async def current_target(self):
        selection = self.selection
        require(selection is not None and selection.profiles is not None,
                'ACCOUNT_REGISTRY_UNAVAILABLE', 'Ordinary orders require the selected broker account.')
        await selection.switch_guard()
        profile_id = selection.active_profile()
        active = selection.active_adapter()
        require(await selection.selected_profile() == profile_id,
                'EXECUTION_TARGET_CHANGED', 'The selected broker profile changed.')
        profile = await selection.profiles.repository.get_profile(profile_id)
        require(profile is not None and profile.enabled and profile.deleted_at is None
                and profile.configuration_status == 'valid' and profile.adapter_type == active.adapter_id,
                'ACCOUNT_PROFILE_UNREADY', 'Ordinary orders require a current broker profile.')
        account = await selection.profiles.repository.account_view(profile.current_broker_account_id)
        require(account is not None and account.get('deleted_at') is None and account['profile_id'] == profile.id,
                'ACCOUNT_REGISTRY_UNAVAILABLE', 'The selected broker account binding is unavailable.')
        environment = execution_account_environment(profile.environment, account, self.ib_account_mode)
        require(environment == active.manifest().environment,
                'EXECUTION_TARGET_CHANGED', 'The native broker environment differs from the selected mode.')
        state = active.connection_state_snapshot()
        require(state.connected and isinstance(state.connected_since, datetime)
                and state.connected_since.tzinfo is not None and state.connected_since <= datetime.now(timezone.utc),
                'BROKER_CONNECTION_UNAVAILABLE', 'An observed native broker connection is required.')
        before = (state.connected_since, self._epoch)
        rows = await active.get_account_summary(None)
        candidates = {str(row.account).strip() for row in rows if row.account}
        native = account.get('broker_account_ref')
        require(native and native in candidates,
                'BROKER_ACCOUNT_IDENTITY_MISMATCH', 'Native broker account differs from the selected profile.')
        result = OrdinaryAccountScope(profile_id, profile.current_broker_account_id, native, active.adapter_id,
            environment, getattr(profile, 'effective_connection_revision', getattr(profile, 'revision', None)), state.connected_since, self._epoch, id(active))
        require(before == (active.connection_state_snapshot().connected_since, self._epoch),
                'EXECUTION_TARGET_CHANGED', 'Connection changed while observing the native account.')
        self.current(result)
        require(await selection.selected_profile() == profile_id,
                'EXECUTION_TARGET_CHANGED', 'The selected broker profile changed.')
        return result

    def scope(self, target):
        return target

    def current(self, target):
        active = self.selection.active_adapter()
        state = active.connection_state_snapshot()
        require(id(active) == target.adapter_instance and active.adapter_id == target.adapter_id
                and self.active_profile() == target.profile_id and self._epoch == target.epoch
                and active.manifest().environment == target.environment and state.connected
                and state.connected_since == target.connected_since,
                'EXECUTION_TARGET_CHANGED', 'Native account selection or connection changed before send.')

    async def guard(self, target):
        require(await self.current_target() == target,
                'EXECUTION_TARGET_CHANGED', 'Selected native account changed during preparation.')
        return self.selection.active_adapter(), target.native_account

    async def guarded_future_order(self, target, request, *, authorize, before_native_send=None,
                                   conditional_ioc=False):
        return await self.guarded_stock_order(
            target, request, authorize=authorize, before_native_send=before_native_send,
            conditional_ioc=conditional_ioc,
        )

    async def guarded_stock_order(self, target, request, *, authorize, before_native_send=None,
                                  conditional_ioc=False):
        active, native = await self.guard(target)
        method = 'place_future_order_guarded' if type(request) is FutureOrderRequest else 'place_stock_order_guarded'
        if conditional_ioc:
            require(type(request) is FutureOrderRequest and target.environment == 'PAPER'
                    and getattr(active, 'conditional_future_ioc_version', None) == 1,
                    'COPILOT_CONDITIONAL_PAPER_UNAVAILABLE', 'A verified Paper IOC route is required.')
            method = 'place_conditional_future_order_guarded'
        require(getattr(active, 'submission_gate_version', None) == 1 and callable(getattr(active, method, None)),
                'BROKER_SUBMISSION_GUARD_UNAVAILABLE', 'Adapter must support guarded native ordinary orders.')
        require(request.account in {None, '', native, target.account_id},
                'EXECUTION_TARGET_CHANGED', 'Order overrides the selected native account.')
        prepared = deepcopy(request)
        prepared.account = native
        parameters = dict(prepared.adapter_parameters)
        from .execution_purpose import verify_execution_purpose
        verify_execution_purpose(active, parameters.pop('executionPurpose', None))
        context = parameters.pop('executionContext', None)
        parameters.pop('executionRequestTimeoutSeconds', None)
        if type(prepared) is FutureOrderRequest:
            parameters.pop('managedStopAmendment', None)  # The guarded authorizer checks the original request.
        require(context is None or isinstance(context, dict)
                and context.get('profileId') == target.profile_id
                and context.get('accountId') == target.account_id,
                'EXECUTION_TARGET_CHANGED', 'Execution settings differ from the selected account.')
        prepared.adapter_parameters = parameters
        if prepared.contract_id is not None:
            qualify = getattr(active, 'qualify_contract', None)
            require(callable(qualify), 'ORDINARY_CONTRACT_IDENTITY_UNAVAILABLE', 'A native contract ID must retain its actual asset type.')
            asset = 'FUT' if type(prepared) is FutureOrderRequest else 'STK'
            contract = await qualify(dict(conId=prepared.contract_id, symbol=prepared.symbol,
                secType=asset, exchange=prepared.exchange, currency=prepared.currency))
            require(isinstance(contract, dict) and str(contract.get('conId')) == str(prepared.contract_id)
                    and contract.get('secType') == asset and contract.get('symbol') == prepared.symbol
                    and contract.get('currency') == prepared.currency,
                    'ORDINARY_CONTRACT_IDENTITY_MISMATCH', 'An option or another contract cannot use an ordinary stock/future writer.')
        fingerprint = order_fingerprint(prepared)
        def current():
            self.current(target)
            require(order_fingerprint(prepared) == fingerprint,
                    'CONTENT_HASH_CONFLICT', 'Prepared ordinary order changed before native send.')
        async def validate():
            await self.guard(target)
            require(await authorize() is None, 'ORDINARY_RISK_CHECK_FAILED', 'Ordinary risk checks must finish explicitly.')
            await self.guard(target)
            current()
        def consume():
            current()
            if before_native_send is not None:
                before_native_send()
        gate = SubmissionGate(validate, consume)
        try:
            result = await getattr(active, method)(prepared, gate)
            require(gate.consumed, 'BROKER_SUBMISSION_GUARD_UNAVAILABLE', 'Adapter did not consume the native send guard.')
            return result
        finally:
            gate.cancel()
