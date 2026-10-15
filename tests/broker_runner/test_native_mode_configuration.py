from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from src.broker_adapters.profile_management import validate_mode_activation
from src.broker_runner.profile_models import AdapterProfileError


@pytest.mark.parametrize('tamper', [None,'account','contractId','templateHash','quantity','localDeviceId','confirm','armed','killSwitch'])
def test_native_mode_activation_retains_exact_scope_and_disarmed_checks(tamper):
    status=dict(account='fixture-account', contractId='fixture-contract', templateHash='a'*64,
        localDeviceId='fixture-device', armed=False, killSwitch=True)
    confirmation={key:status[key] for key in ('account','contractId','templateHash','localDeviceId')}
    confirmation.update(quantity=1,confirm=True)
    if tamper in {'armed','killSwitch'}: status[tamper]=not status[tamper]
    elif tamper is not None: confirmation[tamper]='changed'
    adapter=SimpleNamespace(manifest=lambda:SimpleNamespace(adapter_id='projectx_topstep'),provider_status=lambda:status)
    if tamper is None:
        validate_mode_activation(adapter,confirmation)
    else:
        with pytest.raises(AdapterProfileError): validate_mode_activation(adapter,confirmation)


def test_third_provider_owns_opaque_mode_activation_confirmation():
    confirmation={'opaque-native-proof':'fixture-proof'}
    checker=Mock()
    adapter=SimpleNamespace(validate_mode_activation=checker)
    validate_mode_activation(adapter,confirmation)
    checker.assert_called_once_with(confirmation)
