"""Optional native persistence hooks; financial ownership remains in Orders."""
from ati_shared_sdk.common.options.errors import OptionDomainError


class OptionHostExtension:
    provider_id = None

    async def process_source(self, sessions, target, raw):
        return None

    async def financial_facts(self, session, target, facts):
        return facts

    def read_kwargs(self, archive, scope, method, resolve_contract):
        return {}

    def statement_store(self, archive, scope):
        raise OptionDomainError('FLEX_BROKER_INVALID','Active adapter does not declare this native statement format.')
