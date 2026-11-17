"""Generic host proof that an exact expired attempt cannot have native effects.

This is a local recovery certificate, never a fabricated broker cancellation or
execution. Native format/coverage interpretation belongs to provider extensions.
"""
from datetime import timezone

from pydantic import Field
from algo_trader_broker_sdk.options import OptionExecutionRequest, option_from_payload
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.errors import require


class NativeNoEffectProof(EvidenceModel):
    source: str
    command_hash: Hash
    native_request_hash: Hash
    native_preparation_hash: Hash | None
    observed_at: str
    evidence: dict = Field(default_factory=dict)


def validate_no_effect(record, command):
    require(record['phase'] in {'SENDING', 'UNKNOWN'} and record['command_hash'] == command.payload_hash
            and strict_json_loads(record['request_payload']) == command.model_dump(mode='json'),
            'NATIVE_NO_EFFECT_INVALID', 'No-effect proof belongs to another exact command.')
    wire = strict_json_loads(record['no_effect_proof'])
    require(digest(wire) == record['no_effect_hash'], 'NATIVE_NO_EFFECT_INVALID', 'No-effect proof integrity changed.')
    proof = NativeNoEffectProof.model_validate(wire)
    native_wire = strict_json_loads(record['native_payload'])
    native = option_from_payload(OptionExecutionRequest, native_wire)
    group = command.order_group
    from ati_shared_sdk.common.options.market_reads import market_scope
    from ati_shared_sdk.common.options.order_events import client_order_reference
    from dataclasses import asdict
    require(all(getattr(native, key) == value for key, value in asdict(market_scope(group.execution_target)).items())
        and (native.command_id, native.client_order_id, native.plan_hash, native.groups, native.signed_limit) ==
            (group.command_id, client_order_reference(group.execution_target, group.order_group_id), group.plan_hash, group.groups, group.signed_limit)
        and [(x.leg_id, x.binding.canonical_id, x.side, x.ratio, x.position_effect) for x in native.legs] ==
            [(x.leg_id, x.contract_id, x.side, x.ratio_qty, x.position_intent.split('_TO_')[1]) for x in group.legs],
        'NATIVE_NO_EFFECT_INVALID', 'The retained native request differs from the exact admitted command.')
    prepared = strict_json_loads(record['prepared_native_payload']) if record['prepared_native_payload'] is not None else None
    require(proof.command_hash == command.payload_hash and proof.native_request_hash == digest(native_wire)
            and proof.native_preparation_hash == record['prepared_native_hash']
            and (prepared is None and record['prepared_native_hash'] is None or
                 prepared is not None and digest(prepared) == record['prepared_native_hash']),
            'NATIVE_NO_EFFECT_INVALID', 'The original native request/preparation changed.')
    created = record['created_at'].replace(tzinfo=timezone.utc)
    require(created <= utc_datetime(proof.observed_at), 'NATIVE_NO_EFFECT_INVALID', 'No-effect proof predates the original attempt.')
    if proof.source == 'RUNNER_UNCONSUMED_GATE_V1':
        require(proof.evidence == {'gate_consumed': False}, 'NATIVE_NO_EFFECT_INVALID', 'The native gate was not fenced before this proof.')
    else:
        from . import provider_extension
        provider_extension(command.order_group.execution_target.broker).verify_dispatch_absence(
            proof, command, native, prepared, created)
    return proof
