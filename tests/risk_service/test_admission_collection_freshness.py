"""Slow native collection renews observation, not the enforcement start time."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import Mock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.exposure_activation import AccountAdmissionActivation


def test_current_writer_check_retains_enforcement_before_native_collection():
    target = object()
    now = datetime.now(timezone.utc)
    initial = N(context=target, required=True, checked_at=utc_string(now-timedelta(seconds=21)))
    fence = N(context=target, required=True, checked_at=utc_string(now-timedelta(milliseconds=100)), valid_until=utc_string(now+timedelta(seconds=4)))
    orders = N(context=target, checked_at=fence.checked_at, valid_until=fence.valid_until)
    account = N(observation=N(execution_target=target, as_of=utc_string(now-timedelta(seconds=1))),
        complete=True, blocking_reasons=[], require_fresh=Mock())
    AccountAdmissionActivation._check(target, orders, fence, account, now, enforced_before=initial)
    account.require_fresh.assert_called_once_with(now)
    account.observation.as_of = utc_string(now-timedelta(seconds=22))
    with pytest.raises(OptionDomainError, match="ACCOUNT_RECONCILIATION_REQUIRED"):
        AccountAdmissionActivation._check(target, orders, fence, account, now, enforced_before=initial)
