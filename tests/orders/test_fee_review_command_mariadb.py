"""Run only with an explicitly isolated MariaDB URL; never use production data."""

import asyncio
from types import SimpleNamespace as N
from uuid import uuid4

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.fee_allocation import FeeAllocationRequest
from src.orders.options_fee_review import OptionFeeReviewService
from src.orders.options_store import lock_account
from tests.orders.test_options_groups_mariadb import database

pytestmark = pytest.mark.integration


def test_cross_ledger_command_race_has_one_winner():
    async def run():
        async with database() as (_, _, sessions, target):
            second = target.model_copy(update={"account_id": target.account_id + "-other"})
            identity = "fee_review_" + uuid4().hex
            service = OptionFeeReviewService(N(sessions=sessions))
            ready = asyncio.Event()
            count = 0

            async def contend(current, fill):
                nonlocal count
                try:
                    async with sessions() as session:
                        await lock_account(session, current)
                        count += 1
                        if count == 2:
                            ready.set()
                        await ready.wait()
                        request = FeeAllocationRequest(
                            basket_id="basket",
                            command_id=identity,
                            fee_key="a" * 64,
                            fee_hash="b" * 64,
                            fill_id=fill,
                            expected_fee_revision=0,
                            reviewed_by="owner",
                            reason="Synthetic lock test",
                        )
                        await service.command(session, request, account_key(current))
                    return "accepted"
                except OptionDomainError as exc:
                    return exc.code

            try:
                result = await asyncio.wait_for(
                    asyncio.gather(contend(target, "fill-one"), contend(second, "fill-two")), 10
                )
                assert sorted(result) == ["IDEMPOTENCY_CONFLICT", "accepted"]
            finally:
                async with sessions() as session:
                    await session.execute(
                        "DELETE FROM option_fee_review_command WHERE command_id=:id",
                        {"id": identity},
                    )
                    await session.execute(
                        "DELETE FROM option_order_account WHERE account_key=:key",
                        {"key": account_key(second)},
                    )

    asyncio.run(run())
