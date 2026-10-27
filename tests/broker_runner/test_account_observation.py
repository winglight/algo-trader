from src.broker_runner.account_observation import observe_registered_account


def accounts():
    return [dict(id='paper', broker_account_ref='P', status='active', environment='PAPER', environment_source='USER_CONFIRMED'),
            dict(id='live', broker_account_ref='L', status='disabled', environment='LIVE', environment_source='USER_CONFIRMED')]


def test_observation_of_live_does_not_select_or_reactivate_it():
    rows=accounts()
    assert observe_registered_account(rows,['L']) == dict(status='REGISTERED', account_id='live', environment='LIVE', environment_source='USER_CONFIRMED')
    assert rows[0]['status']=='active' and rows[1]['status']=='disabled'
    assert observe_registered_account(rows,['P'])['account_id']=='paper'


def test_unknown_and_ambiguous_identity_not_inferred_from_name():
    for ids in ([],['DU123'],['U123'],['P','L']):
        assert observe_registered_account(accounts(),ids)['status']=='UNKNOWN'


def test_config_environment_and_deleted_rows_are_not_verified():
    rows=accounts(); rows[0]['environment_source']='PROFILE_CONFIG'
    assert observe_registered_account(rows,['P'])['environment']=='UNKNOWN'
    rows[0]['deleted_at']='yesterday'
    assert observe_registered_account(rows,['P'])['status']=='UNKNOWN'


def test_duplicate_account_registration_is_not_arbitrarily_selected():
    rows=accounts(); rows.append({**rows[0], 'id':'duplicate'})
    assert observe_registered_account(rows,['P'])['status']=='UNKNOWN'
