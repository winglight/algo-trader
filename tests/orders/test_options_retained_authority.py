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
