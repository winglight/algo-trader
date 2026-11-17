from dataclasses import replace
import pytest
from src.orders.models import OrderStatus
from src.orders.service import OrderExecutionError
from tests.orders.test_spec_exit_admission import (
    make_database,
    repository,
    service,
    submission,
    add_entry,
)


@pytest.mark.asyncio
async def test_screener_risk_exit_uses_real_orders_admission_and_survives_retry(tmp_path):
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    owner = "screener-binding:binding-" + "a" * 32
    strategy = "screener:binding-" + "a" * 32
    await repo.update_fields(
        entry.id, {"deployment_id": None, "metrics_owner_id": owner, "strategy": strategy}
    )
    worker = service(repo)
    request = replace(submission(), deployment_id=None, metrics_owner_id=owner, strategy=strategy)
    first = await worker.submit_order(request)
    second = await worker.submit_order(request)
    assert first.id == second.id and first.status is OrderStatus.SUBMITTED
    assert first.metrics_owner_id == owner and first.deployment_id is None
    worker._submit_to_ib.assert_awaited_once()


@pytest.mark.parametrize(
    "owner,strategy",
    [
        ("screener-binding:anything", "screener:anything"),
        ("screener-binding:binding-" + "a" * 32, "copilot"),
        ("screener-binding:binding-" + "a" * 32, "screener:binding-" + "b" * 32),
    ],
)
def test_forged_standalone_binding_does_not_activate_native_risk_admission(
    tmp_path, owner, strategy
):
    worker = service(repository(make_database(tmp_path)))
    request = replace(submission(), deployment_id=None, metrics_owner_id=owner, strategy=strategy)
    with pytest.raises(OrderExecutionError, match="invalid_identity"):
        worker._spec_exit_submission_key(request)
