from unittest.mock import patch
import pytest
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders import options_retained_reconciliation as module
from tests.orders.test_options_compact_close_authority import replacement_source


def test_exact_immutable_proof_reuses_validation_across_database_read_and_slot_transfer():
    module._validated.cache_clear()
    _, receipt = replacement_source()
    wire = canonical_bytes(receipt.model_dump(mode='json'))
    with patch.object(module,'_validate',wraps=module._validate) as validate:
        read = module.retained_reconciliation(wire.decode())
        read.terminal_groups.clear()
        transfer = module.retained_reconciliation(receipt)
        assert transfer == receipt and transfer is not receipt
        assert transfer.checked_at == receipt.checked_at
        assert transfer.account.observation.as_of == receipt.account.observation.as_of
        validate.assert_called_once()
        changed = receipt.model_dump(mode='json')
        changed['receipt_hash'] = '0'*64
        with pytest.raises((OptionDomainError,ValueError)):
            module.retained_reconciliation(changed)
        assert validate.call_count == 2


def test_mutated_nested_proof_cannot_hit_original_cache_or_grant_authority():
    module._validated.cache_clear()
    _, receipt = replacement_source()
    module.retained_reconciliation(receipt)
    changed = receipt.model_copy(deep=True)
    changed.terminal_groups.clear()
    with pytest.raises((OptionDomainError,ValueError)):
        module.retained_reconciliation(changed)
    assert module.retained_reconciliation(receipt) == receipt
