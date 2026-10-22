from types import SimpleNamespace as N
import pytest
from src.risk_service.options_entry import original_opening_ready


@pytest.mark.parametrize('change', [None, 'foreign', 'unknown', 'fill', 'lot', 'account', 'second_group', 'closed'])
def test_only_own_first_sending_transition_can_coexist_with_original_opening_authority(change):
    command = N(order_group=N(order_group_id='original'))
    group = N(order_group=N(order_group_id='original', status='SENDING'))
    orders = N(ownership=N(unresolved_order_refs=['original'], quality_reasons=['ORDER_STATE_UNRESOLVED']),
        opening_fills=[], lots=[], groups=[group])
    details = N(session=N(status='RECOVERING'), orders_evidence=orders,
        health_reasons=['ORDER_STATE_UNRESOLVED', 'MARKET_EVALUATION_REQUIRED', 'EXIT_EXECUTION_REQUIRED'])
    if change == 'foreign': orders.ownership.unresolved_order_refs = ['foreign']
    if change == 'unknown': group.order_group.status = 'SUBMISSION_UNKNOWN'
    if change == 'fill': orders.opening_fills.append(object())
    if change == 'lot': orders.lots.append(object())
    if change == 'account': details.health_reasons.append('ACCOUNT_SNAPSHOT_STALE')
    if change == 'second_group': orders.groups.append(group)
    if change == 'closed': details.session.status = 'CLOSED'
    assert original_opening_ready(details, command) is (change is None)
