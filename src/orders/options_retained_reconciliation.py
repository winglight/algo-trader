"""Pure validation reuse for exact immutable reconciliation bytes only."""
from functools import lru_cache

from ati_shared_sdk.common.options.canonical import canonical_bytes, strict_json_loads
from ati_shared_sdk.common.options.protection import ProtectionReplacementReceipt


def _validate(wire):
    return ProtectionReplacementReceipt.model_validate(strict_json_loads(wire))


@lru_cache(maxsize=32)
def _validated(wire):
    return _validate(wire)


def retained_reconciliation(value):
    if isinstance(value, ProtectionReplacementReceipt):
        value = value.model_dump(mode='json')
    wire = value.encode('utf8') if isinstance(value,str) else value if isinstance(value,bytes) else canonical_bytes(value)
    # At most 32 MiB of exact raw keys. Larger proofs still undergo all checks.
    result = (_validated if len(wire) <= 1024*1024 else _validate)(wire)
    # Callers must not mutate cached lists, current source clocks or quantities.
    return result.model_copy(deep=True)
