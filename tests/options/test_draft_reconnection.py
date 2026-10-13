from types import SimpleNamespace

import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.preferences import check_draft_reconnection
from src.options_service.imports import check_review_reconnection


def test_unconfirmed_draft_reconnects_only_to_the_same_account():
    old = dict(broker='IBKR', environment='PAPER', account_id='paper-account', profile_id='ibkr_paper', expected_generation=6)
    current = dict(execution_target=old, status='DRAFT', plan=None)
    target = lambda **changes: SimpleNamespace(model_dump=lambda **kwargs: {**old, 'expected_generation': 7, **changes})
    assert check_draft_reconnection(current, target()) == old
    for changes in ({'account_id': 'other-account'}, {'environment': 'LIVE'}, {'expected_generation': 6}):
        with pytest.raises(OptionDomainError, match='same broker account'):
            check_draft_reconnection(current, target(**changes))
    frozen = {'plan_id':'frozen'}
    assert check_draft_reconnection({**current, 'status':'CLOSED','plan':frozen}, target()) == old
    assert frozen == {'plan_id':'frozen'}
    with pytest.raises(OptionDomainError, match='active round'):
        check_draft_reconnection({**current, 'status':'RUNNING','plan':frozen}, target())


def test_pending_import_can_be_reviewed_again_after_same_account_reconnection():
    old = dict(broker='IBKR', environment='PAPER', account_id='paper-account', profile_id='ibkr_paper', expected_generation=16)
    new = {**old, 'expected_generation': 17}
    check_review_reconnection(dict(context=old, status='REVIEWED'), new)
    check_review_reconnection(dict(context=None, status='RECEIVED'), new)
    for changes in ({'account_id':'another-account'}, {'environment':'LIVE'}, {'profile_id':'another-profile'}, {'expected_generation':15}):
        with pytest.raises(OptionDomainError, match='same broker account'):
            check_review_reconnection(dict(context=old, status='REVIEWED'), {**new, **changes})
    with pytest.raises(OptionDomainError, match='accepted drafts retain'):
        check_review_reconnection(dict(context=old, status='ACCEPTED'), new)
