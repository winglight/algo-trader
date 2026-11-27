"""Optional native persistence hooks; financial ownership remains in Orders."""
from ati_shared_sdk.common.options.errors import OptionDomainError
from dataclasses import dataclass


@dataclass(frozen=True)
class NativePreparationProof:
    provider_id: str
    payload_hash: str
    command_id: str
    request_fingerprint: str
    client_order_ref: str | None = None
    parent_order_ref: str | None = None
    original_fingerprint: str | None = None


class OptionHostExtension:
    provider_id = None

    async def observe_dispatch(self, adapter, scope, native, prepared, retain):
        return None

    async def retained_dispatch_order(self, sessions, target, native, prepared, created):
        return None

    def verify_dispatch_absence(self, proof, command, native, prepared, created):
        raise OptionDomainError('NATIVE_NO_EFFECT_UNAVAILABLE', 'The provider does not attest this absence proof.')

    async def process_source(self, sessions, target, raw):
        return None

    async def normalization_target(self, sessions, observed, raw):
        return observed

    async def financial_facts(self, session, target, facts):
        return facts

    def read_kwargs(self, archive, scope, method, resolve_contract):
        return {}

    def statement_store(self, archive, scope):
        raise OptionDomainError('FLEX_BROKER_INVALID','Active adapter does not declare this native statement format.')

    def preparation(self, payload, *, cancel=False):
        raise OptionDomainError('NATIVE_PREPARATION_INVALID','Adapter does not declare native preparation decoding.')
