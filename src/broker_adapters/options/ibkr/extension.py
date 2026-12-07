"""IB-specific native source interpretation and durable host state."""
from ..base import OptionHostExtension, NativePreparationProof
from ati_shared_sdk.common.options.canonical import digest,strict_json_loads
from ati_shared_sdk.common.options.errors import require


class IBOptionHostExtension(OptionHostExtension):
    provider_id = 'IBKR'

    async def observe_dispatch(self, adapter, scope, native, prepared, retain):
        from .dispatch_recovery import observe
        return await observe(adapter, scope, native, prepared, retain)

    async def retained_dispatch_order(self, sessions, target, native, prepared, created):
        if target.environment != 'PAPER' or target.expected_generation < native.expected_generation:
            return None
        from .dispatch_recovery import retained_order
        observed = target.model_copy(update={'expected_generation': native.expected_generation})
        return await retained_order(sessions, observed, native, prepared, created)

    def verify_dispatch_absence(self, proof, command, native, prepared, created):
        from .dispatch_recovery import verify
        try:
            return verify(proof, command, native, prepared, created)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            from ati_shared_sdk.common.options.errors import OptionDomainError
            raise OptionDomainError('NATIVE_NO_EFFECT_INVALID', 'Native recovery evidence is incomplete or malformed.') from exc

    def preparation(self, payload, *, cancel=False):
        code='NATIVE_CANCEL_INVALID' if cancel else 'NATIVE_PREPARATION_INVALID'
        require(type(payload) is bytes and 0 < len(payload) <= 1024*1024,code,'Native preparation must contain bounded original bytes.')
        wire=strict_json_loads(payload)
        require(type(wire) is dict and wire.get('source')==('IB_OPTION_CANCEL_PREPARATION_V1' if cancel else 'IB_OPTION_PREPARATION_V1'),
                code,'Unknown native preparation format.')
        return NativePreparationProof(self.provider_id,digest(wire),wire.get('command_id'),wire.get('request_fingerprint'),
            client_order_ref=wire.get('order_ref'),parent_order_ref=wire.get('parent_order_ref'),
            original_fingerprint=wire.get('original_fingerprint'))

    async def process_source(self, sessions, target, raw):
        if target.environment == 'PAPER' and raw['source'] == 'IB_OPTION_SUBMISSION':
            from ati_shared_sdk.common.options.account_evidence import account_key
            from ati_shared_sdk.common.options.models import ExecutionTarget
            from .submission_evidence import normalize_empty_historical_submission
            from src.broker_runner.options_journal import _payload
            observed = ExecutionTarget.model_validate(_payload(raw['observed_target']))
            require(account_key(observed) == account_key(target), 'EXECUTION_TARGET_CHANGED',
                    'Raw submission changed its stable account.')
            return await normalize_empty_historical_submission(sessions, observed, raw)
        from .options_flex_trades import SOURCE,FlexTradeCancellations
        from .options_flex_fees import SOURCE as FEE_SOURCE,FlexTradeFees
        if raw['source']==SOURCE:
            return await FlexTradeCancellations(sessions).process(target,raw['receipt_id'])
        if raw['source']==FEE_SOURCE:
            return await FlexTradeFees(sessions).process(target,raw['receipt_id'])
        return None

    async def normalization_target(self, sessions, observed, raw):
        if observed.environment == 'PAPER' and raw['source'] == 'IB_OPTION_SUBMISSION':
            from .submission_evidence import original_submission_target
            return await original_submission_target(sessions, observed, raw)
        return observed

    async def financial_facts(self, session, target, facts):
        from .options_flex_trades import check_native_cancellation
        from .options_fee_revisions import callback_fees
        await check_native_cancellation(session,target,facts)
        return await callback_fees(session,target,facts)

    def statement_store(self, archive, scope):
        from .state import FlexRequestState
        return FlexRequestState(archive.sessions,scope)

    def read_kwargs(self, archive, scope, method, resolve_contract):
        if method!='option_lifecycle_events':
            return {}
        result=dict(flex_state=self.statement_store(archive,scope))
        if resolve_contract is not None:
            result['resolve_contract']=resolve_contract
        return result
