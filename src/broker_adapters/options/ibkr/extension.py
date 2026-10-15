"""IB-specific native source interpretation and durable host state."""
from ..base import OptionHostExtension


class IBOptionHostExtension(OptionHostExtension):
    provider_id = 'IBKR'

    async def process_source(self, sessions, target, raw):
        from .options_flex_trades import SOURCE,FlexTradeCancellations
        from .options_flex_fees import SOURCE as FEE_SOURCE,FlexTradeFees
        if raw['source']==SOURCE:
            return await FlexTradeCancellations(sessions).process(target,raw['receipt_id'])
        if raw['source']==FEE_SOURCE:
            return await FlexTradeFees(sessions).process(target,raw['receipt_id'])
        return None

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
