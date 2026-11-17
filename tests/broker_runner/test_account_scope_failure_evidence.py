"""Retain useful failure metadata without SQL, account values or secrets."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError
from pymysql.err import OperationalError as MySQLOperationalError

from src.broker_runner.performance_scope import persisted_performance_scope, PerformanceAccountScopeError
from src.orders.daily_metrics_cache import DailyMetricsCache
from src.orders.performance_service import PerformanceScopeError


@pytest.mark.parametrize('stage', ['profile.read', 'account.read'])
@pytest.mark.parametrize('wrapped', [True, False])
def test_scope_failure_retains_only_safe_stage_type_and_driver_code(caplog, stage, wrapped):
    driver = MySQLOperationalError(2013, 'PRIVATE account and database password')
    failure = OperationalError('PRIVATE SQL', {'secret': 'PRIVATE parameter'}, driver) if wrapped else driver
    profile = SimpleNamespace(profile_id='private-profile', adapter_type='ib', id='private-row',
                              revision=1, current_broker_account_id='private-account')
    repository = SimpleNamespace(get_profile=AsyncMock(return_value=profile), account_view=AsyncMock())
    getattr(repository, 'get_profile' if stage == 'profile.read' else 'account_view').side_effect = failure
    with caplog.at_level(logging.ERROR), pytest.raises(PerformanceAccountScopeError) as caught:
        asyncio.run(persisted_performance_scope(SimpleNamespace(repository=repository), 'private-profile', 'ib'))
    assert caught.value.detail['reason'] == 'DATABASE_UNAVAILABLE'
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.stage == stage
    assert record.error_type == 'OperationalError'
    assert record.driver_error_type == 'OperationalError' and record.database_error_code == 2013
    assert record.exc_info is None
    assert 'PRIVATE' not in str(record.__dict__) and 'private-' not in str(record.__dict__)
    repository.get_profile.assert_awaited_once()
    assert repository.account_view.await_count == (stage == 'account.read')


@pytest.mark.parametrize('failure,reason,code', [
    (TimeoutError('PRIVATE'), 'PROVIDER_TIMEOUT', None),
    (ValueError('PRIVATE invalid row'), 'DATABASE_UNAVAILABLE', None),
    (RuntimeError('PRIVATE fake numeric error'), 'DATABASE_UNAVAILABLE', None),
    (RuntimeError(True, 'PRIVATE'), 'DATABASE_UNAVAILABLE', None),
    (RuntimeError(2013, 'PRIVATE'), 'DATABASE_UNAVAILABLE', None),
])
def test_binding_failure_is_classified_without_exposing_exception_or_replaying(caplog, failure, reason, code):
    provider = AsyncMock(side_effect=failure)
    cache = DailyMetricsCache(SimpleNamespace(), provider)
    with caplog.at_level(logging.ERROR), pytest.raises(PerformanceScopeError) as caught:
        asyncio.run(cache._binding())
    assert caught.value.detail['reason'] == reason
    provider.assert_awaited_once()
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.stage == 'binding.read' and record.database_error_code is code
    assert record.exc_info is None and 'PRIVATE' not in str(record.__dict__)


def test_domain_rejection_is_not_logged_as_unexpected_storage_failure(caplog):
    repository = SimpleNamespace(get_profile=AsyncMock(return_value=None))
    with caplog.at_level(logging.ERROR), pytest.raises(PerformanceAccountScopeError) as caught:
        asyncio.run(persisted_performance_scope(SimpleNamespace(repository=repository), 'paper', 'ib'))
    assert caught.value.detail['reason'] == 'PROFILE_NOT_FOUND'
    assert not caplog.records
