"""Pure validation of exact retained bytes; never cache financial observations."""

from functools import lru_cache

from ati_shared_sdk.common.options.canonical import canonical_bytes, strict_json_loads
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand


def _validate(name, wire):
    value = strict_json_loads(wire)
    model = (OptionOrderGroupCommand if name == 'OptionOrderGroupCommand' else OptionExecutionSpec).model_validate(value)
    return model, content_hash(name, value)


@lru_cache(maxsize=2048)
def _validated(name, wire):
    return _validate(name, wire)


def _authority(name, value):
    # Read the DB bytes every time. Exact retained JSON can reuse its pure
    # validation without parsing/canonicalizing the whole historical ledger
    # again under the account lock. Changed bytes still undergo strict JSON,
    # schema, economic and content-hash validation before entering the cache.
    wire = value.encode('utf-8') if isinstance(value, str) else value if isinstance(value, bytes) else canonical_bytes(value)
    # Keep the same 32 MiB upper bound on raw cache keys while accommodating
    # a longer journal of ordinary small commands. Larger evidence is still
    # fully validated, simply without retaining it in this pure-result cache.
    return (_validated if len(wire) <= 16384 else _validate)(name, wire)


def retained_command(value):
    command, _ = _authority('OptionOrderGroupCommand', value)
    # Frozen models contain mutable lists; callers must never share those lists
    # with another financial snapshot or with the cached validation result.
    return command.model_copy(deep=True)


def retained_ownership_terms(value):
    command, _ = _authority('OptionOrderGroupCommand', value)
    group = command.order_group
    # The target, execution legs and allocations are frozen scalar models.
    # Keep the mutable legs container private to this replay.
    return group.model_copy(update={'legs': group.legs.copy()}), tuple(command.closing_lot_allocations)


def retained_command_hash(value):
    return _authority('OptionOrderGroupCommand', value)[1]


def retained_spec_hash(value):
    return _authority('OptionExecutionSpec', value)[1]
