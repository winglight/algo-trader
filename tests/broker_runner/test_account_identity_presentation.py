"""Identity availability is not account equality; masked suffixes are not keys."""
from src.broker_runner.account_observation import account_identity_status


def test_legacy_encrypted_identity_is_history_not_an_extra_verified_account():
    legacy = {'id': 'old', 'broker_account_ref_enc': b'old-ciphertext',
              'broker_account_masked': '****1234', 'status': 'verified'}
    connected = {'id': 'current', 'broker_account_ref': 'TEST_A1234',
                 'broker_account_masked': '****1234'}
    assert account_identity_status(legacy) == 'HISTORY_UNVERIFIED'
    assert account_identity_status(connected) == 'AVAILABLE'
    assert legacy['id'] != connected['id']  # No merging of ledger/risk identities.


def test_same_mask_does_not_collapse_distinct_readable_accounts():
    assert all(account_identity_status({'broker_account_ref': native,
                                       'broker_account_masked': '****1234'}) == 'AVAILABLE'
               for native in ['TEST_A1234', 'TEST_B1234'])


def test_invalid_or_missing_native_identity_remains_unverified():
    for value in [None, '', '  ', ' TEST_A1234', b'TEST_A1234', 1234]:
        assert account_identity_status({'broker_account_ref': value}) == 'HISTORY_UNVERIFIED'
