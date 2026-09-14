import asyncio

from sqlalchemy.exc import OperationalError

from ati_shared_sdk.database import RetryPolicy
from src.broker_runner.account_repository import BrokerAccountRepository


def _operational_error(code: int) -> OperationalError:
    return OperationalError("snapshot", {}, Exception(code, "database failure"))


def test_fund_snapshot_retries_transient_operational_errors(monkeypatch) -> None:
    repository = BrokerAccountRepository(
        lambda: None,
        RetryPolicy(attempts=2, base_delay=0, max_delay=0),
    )
    attempts = 0

    async def _record_once(account_id, snapshot):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _operational_error(1213)
        return True

    monkeypatch.setattr(repository, "_record_fund_snapshot_once", _record_once)

    assert asyncio.run(repository.record_fund_snapshot("account", object())) is True
    assert attempts == 3


def test_fund_snapshot_does_not_retry_permanent_operational_errors(monkeypatch) -> None:
    repository = BrokerAccountRepository(
        lambda: None,
        RetryPolicy(attempts=2, base_delay=0, max_delay=0),
    )
    attempts = 0

    async def _record_once(account_id, snapshot):
        nonlocal attempts
        attempts += 1
        raise _operational_error(1146)

    monkeypatch.setattr(repository, "_record_fund_snapshot_once", _record_once)

    try:
        asyncio.run(repository.record_fund_snapshot("account", object()))
    except OperationalError:
        pass
    else:
        raise AssertionError("permanent SQL error should be propagated")
    assert attempts == 1
