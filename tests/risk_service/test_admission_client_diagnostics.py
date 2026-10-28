"""Missing bootstrap dependencies are observable without financial mutations."""
from itertools import product
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from test_settings_backed_admission import setup, TARGET


@pytest.mark.asyncio
@pytest.mark.parametrize('present', list(product((False, True), repeat=3)))
async def test_readiness_reports_only_missing_logical_clients_without_collecting(present):
    db, repo, activation = await setup()
    clients = (activation.orders, activation.runner, activation.exposure.account)
    if not present[0]: activation.orders = None
    if not present[1]: activation.runner = None
    if not present[2]: activation.exposure.account = None
    missing = tuple(name for name, available in zip(('ORDERS', 'RUNNER', 'ACCOUNT'), present) if not available)
    state = await activation.readiness(TARGET)
    assert activation.missing_clients() == missing
    assert {code for code in state.reason_codes if code.startswith('ADMISSION_CLIENT_')} == {
        'ADMISSION_CLIENT_' + name + '_UNAVAILABLE' for name in missing}
    if missing:
        with pytest.raises(OptionDomainError) as error:
            await activation._collect(TARGET)
        assert error.value.code == 'ADMISSION_WRITERS_INCOMPLETE'
        assert str(error.value) == 'ADMISSION_WRITERS_INCOMPLETE: Admission clients not bound: ' + ', '.join(missing) + '.'
    clients[0].admission_readiness.assert_not_awaited()
    clients[1].admission_fence.assert_not_awaited()
    clients[2].snapshot.assert_not_awaited()
    assert not next(iter(db.budgets.values()))['options_enabled']
