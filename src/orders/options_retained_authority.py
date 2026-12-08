"""Pure validation of exact retained bytes; never cache financial observations."""

from functools import lru_cache

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import Fill, OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.order_events import BROKER_FACT


MAX_RETAINED_WIRE_BYTES = 16384
EVIDENCE_BATCH_SIZE = 16


def retained_batches(items):
    for start in range(0, len(items), EVIDENCE_BATCH_SIZE):
        yield items[start:start + EVIDENCE_BATCH_SIZE]


def _validate(name, wire):
    value = strict_json_loads(wire)
    if name == 'OptionOrderGroupCommand':
        model = OptionOrderGroupCommand.model_validate(value)
        # Command validation already verifies its canonical payload hash.
        return model, model.payload_hash
    return OptionExecutionSpec.model_validate(value), content_hash(name, value)


@lru_cache(maxsize=2048)
def _validated(name, wire):
    return _validate(name, wire)


def _wire_bytes(value):
    if isinstance(value, str):
        return value.encode('utf-8')
    return value if isinstance(value, bytes) else canonical_bytes(value)


def _authority(name, value):
    # Read the DB bytes every time. Exact retained JSON can reuse its pure
    # validation without parsing/canonicalizing the whole historical ledger
    # again under the account lock. Changed bytes still undergo strict JSON,
    # schema, economic and content-hash validation before entering the cache.
    wire = _wire_bytes(value)
    # Keep the same 32 MiB upper bound on raw cache keys while accommodating
    # a longer journal of ordinary small commands. Larger evidence is still
    # fully validated, simply without retaining it in this pure-result cache.
    return (_validated if len(wire) <= MAX_RETAINED_WIRE_BYTES else _validate)(name, wire)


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


def _validate_fill(wire, expected_hash):
    value = strict_json_loads(wire)
    require(digest(value) == expected_hash, 'FILL_AUTHORITY_CONFLICT', 'Execution revision contents changed.')
    return Fill.model_validate(value)


_cached_fill = lru_cache(maxsize=1024)(_validate_fill)


def retained_fill(value, expected_hash):
    wire = _wire_bytes(value)
    return (_cached_fill if len(wire) <= MAX_RETAINED_WIRE_BYTES else _validate_fill)(wire, expected_hash)


def _validate_link_facts(wire, expected_hash):
    value = strict_json_loads(wire)
    require(digest(value) == expected_hash, 'RAW_AUTHORITY_CONFLICT',
            'Native order ownership requires intact original evidence.')
    fact = BROKER_FACT.validate_python(value)
    components = fact.facts if fact.kind == 'BATCH' else (fact,)
    return tuple(component for component in components if component.kind in {'LINK', 'LEG_LINK'})


_cached_link_facts = lru_cache(maxsize=1024)(_validate_link_facts)


def retained_link_facts(value, expected_hash):
    wire = _wire_bytes(value)
    return (_cached_link_facts if len(wire) <= MAX_RETAINED_WIRE_BYTES else _validate_link_facts)(wire, expected_hash)
