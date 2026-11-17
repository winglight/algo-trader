"""Pure validation of exact retained bytes; never cache financial observations."""

from functools import lru_cache

from ati_shared_sdk.common.options.canonical import canonical_bytes, strict_json_loads
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand


def _validate(name, wire):
    value = strict_json_loads(wire)
    model = (OptionOrderGroupCommand if name == 'OptionOrderGroupCommand' else OptionExecutionSpec).model_validate(value)
    return model, content_hash(name, value)


@lru_cache(maxsize=512)
def _validated(name, wire):
    return _validate(name, wire)


def _authority(name, value):
    # Read the DB bytes every time. Exact retained JSON can reuse its pure
    # validation without parsing/canonicalizing the whole historical ledger
    # again under the account lock. Changed bytes still undergo strict JSON,
    # schema, economic and content-hash validation before entering the cache.
    wire = value.encode('utf-8') if isinstance(value, str) else value if isinstance(value, bytes) else canonical_bytes(value)
    return (_validated if len(wire) <= 65536 else _validate)(name, wire)


def retained_command(value):
    command, _ = _authority('OptionOrderGroupCommand', value)
    # Frozen models contain mutable lists; callers must never share those lists
    # with another financial snapshot or with the cached validation result.
    return command.model_copy(deep=True)


def retained_command_hash(value):
    return _authority('OptionOrderGroupCommand', value)[1]


def retained_spec_hash(value):
    return _authority('OptionExecutionSpec', value)[1]
