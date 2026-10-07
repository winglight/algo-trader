"""Independent Account refresh for already configured shared budgets."""

import asyncio
import logging

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget

LOGGER = logging.getLogger(__name__)


class ExposureAccountCollector:
    def __init__(self, service):
        # Discovery updates service.account in place; never retain an old client.
        self.service = service
        self._after = ""

    async def collect(self, target, *, refresh=True):
        account = self.service.account
        require(account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Budget refresh requires independent Account evidence.")
        value = await account.snapshot(target, refresh=refresh)
        evidence = AccountEvidenceSnapshot.model_validate(value.model_dump(mode="json"))
        require(evidence.observation.execution_target == target, "EXECUTION_TARGET_CHANGED", "Account returned another context.")
        return await self.service.repository.refresh_account(evidence)

    async def run_once(self):
        async with self.service.repository.sessions() as session:
            rows = (await session.execute("""SELECT account_key,broker,environment,account_id,profile_id,generation
                FROM account_exposure_budget WHERE options_enabled=TRUE AND generation>0 AND profile_id IS NOT NULL
                AND account_key>:after ORDER BY account_key LIMIT 100""", {"after": self._after})).mappings().all()
        if not rows:
            self._after = ""
            return 0
        collected = 0
        for row in rows:
            self._after = row["account_key"]
            try:
                target = ExecutionTarget(broker=row["broker"], environment=row["environment"], account_id=row["account_id"],
                    profile_id=row["profile_id"], expected_generation=row["generation"])
                await self.collect(target)
                collected += 1
            except OptionDomainError as exc:
                LOGGER.debug("Account budget refresh waiting: %s", exc)
            except Exception:
                LOGGER.exception("Unable to refresh independent Account budget")
        if len(rows) < 100:
            self._after = ""
        return collected

    async def run(self):
        while True:
            try:
                await self.run_once()
            except Exception:
                LOGGER.exception("Unable to collect account budget candidates")
            await asyncio.sleep(1)
