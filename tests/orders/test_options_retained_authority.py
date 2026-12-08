import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.contract import content_hash
from src.orders import options_retained_authority as authority


FIXTURE = json.loads((Path(__file__).parent / 'fixtures/options-journal.json').read_text())


def test_exact_bytes_reuse_only_pure_validation_and_return_independent_models():
    authority._validated.cache_clear()
    wire = deepcopy(FIXTURE['commands'][0])
    with patch.object(authority, '_validate', wraps=authority._validate) as validate:
        first = authority.retained_command(wire)
        first.bindings.clear()
        second = authority.retained_command(wire)
        assert second.bindings and first is not second
        assert authority.retained_command_hash(wire) == content_hash('OptionOrderGroupCommand', wire)
        assert validate.call_count == 1
        wire['order_group']['command_id'] += '-changed'
        wire['payload_hash'] = content_hash('OptionOrderGroupCommand', wire)
        changed = authority.retained_command(wire)
        assert changed.order_group.command_id == wire['order_group']['command_id']
        assert validate.call_count == 2


def test_changed_stored_spec_and_malformed_command_are_not_hidden_by_cache():
    authority._validated.cache_clear()
    spec = deepcopy(FIXTURE['spec'])
    assert authority.retained_spec_hash(spec) == content_hash('OptionExecutionSpec', spec)
    spec['execution_target']['expected_generation'] += 1
    with pytest.raises(ValidationError, match='GENERATION_MISMATCH'):
        authority.retained_spec_hash(spec)
    wire = deepcopy(FIXTURE['commands'][0])
    authority.retained_command(wire)
    wire['payload_hash'] = '0' * 64
    with pytest.raises(ValidationError, match='CONTENT_HASH_CONFLICT'):
        authority.retained_command(wire)


def test_ownership_replay_keeps_its_group_leg_list_isolated_from_other_readers():
    wire = json.dumps(FIXTURE['commands'][0])
    group, allocations = authority.retained_ownership_terms(wire)
    group.legs.clear()
    next_group, next_allocations = authority.retained_ownership_terms(wire)
    command = authority.retained_command(wire)
    assert next_group == command.order_group
    assert next_allocations == allocations == tuple(command.closing_lot_allocations)


@pytest.mark.parametrize('as_bytes',[False,True])
def test_exact_database_json_avoids_reencoding_and_still_detects_changed_authority(as_bytes):
    authority._validated.cache_clear()
    command=deepcopy(FIXTURE['commands'][0])
    encode=lambda value:json.dumps(value).encode() if as_bytes else json.dumps(value)
    raw=encode(command)
    first=authority.retained_command(raw)
    with patch.object(authority, '_validate', wraps=authority._validate) as validate, \
            patch.object(authority, 'canonical_bytes', side_effect=AssertionError('Exact raw JSON should not be reencoded')):
        second=authority.retained_command(raw)
        assert second==first and second is not first and second.bindings is not first.bindings
        assert authority.retained_command_hash(raw)==command['payload_hash']
        validate.assert_not_called()
        command['payload_hash']='0'*64
        with pytest.raises(ValidationError,match='CONTENT_HASH_CONFLICT'):
            authority.retained_command(encode(command))
        validate.assert_called_once()


@pytest.mark.parametrize('raw',['{"x":1,"x":2}','{"number":1.1}'])
def test_unsafe_raw_database_json_is_never_cached_as_authority(raw):
    from ati_shared_sdk.common.options.errors import OptionDomainError
    with pytest.raises(OptionDomainError):authority.retained_command(raw)


def test_repeated_history_larger_than_512_commands_does_not_revalidate_every_prior_record():
    authority._validated.cache_clear()
    retained=[]
    for index in range(600):
        wire=deepcopy(FIXTURE['commands'][0])
        wire['order_group']['command_id']+='-'+str(index)
        wire['order_group']['order_group_id']+='-'+str(index)
        wire['payload_hash']=content_hash('OptionOrderGroupCommand',wire)
        retained.append(json.dumps(wire))
    with patch.object(authority,'_validate',wraps=authority._validate) as validate:
        for raw in retained:authority.retained_command(raw)
        for raw in retained:authority.retained_command_hash(raw)
    assert validate.call_count==len(retained)
