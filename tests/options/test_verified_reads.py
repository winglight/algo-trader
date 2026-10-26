"""Read validation is deduplicated without retaining mutable or stale facts."""
import json
import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service import repository


def test_scope_reuses_validation_but_returns_independent_values(monkeypatch):
    source = {'legs': [{'price': '1.25'}]}
    raw, expected = repository.wire(source), digest(source)
    decode = repository.strict_json_loads
    reads = []
    def counted(value):
        reads.append(value)
        return decode(value)
    monkeypatch.setattr(repository, 'strict_json_loads', counted)
    with repository.verified_read_scope():
        first = repository.checked(raw, expected)
        first['legs'][0]['price'] = '99'
        assert repository.checked(raw, expected) == source
        assert len(reads) == 1
        changed = {'legs': [{'price': '2'}]}
        assert repository.checked(repository.wire(changed), digest(changed)) == changed
        with pytest.raises(OptionDomainError, match='Retained Local evidence changed'):
            repository.checked(raw, 'f' * 64)
    assert repository.checked(raw, expected) == source
    assert len(reads) == 4  # no cross-request state/cache


def test_legacy_noncanonical_storage_preserves_semantic_integrity():
    value = {'b': 1, 'a': '2'}
    assert repository.checked(json.dumps(value), digest(value)) == value


def test_report_projection_still_requires_full_evidence_integrity():
    from src.options_service.performance_groups import report_round
    payload = repository.wire({'round_id': 'r', 'entry_request': {'spec': {}}})
    assert report_round({'round_valid': 1, 'round_payload': payload})['round_id'] == 'r'
    for valid in (0, None, False):
        with pytest.raises(OptionDomainError):
            report_round({'round_valid': valid, 'round_payload': payload})
