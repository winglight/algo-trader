"""Independent Account refresh for already configured shared budgets."""

import asyncio
import logging
import time

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget

LOGGER = logging.getLogger(__name__)


class ExposureAccountCollector:
    def __init__(self, service, *, clock=time.monotonic):
        # Discovery updates service.account in place; never retain an old client.
        self.service = service
        self._after = ""
        self._clock, self._client, self._retries = clock, service.account, {}

    def defer(self, key, identity, *, code=None):
        previous = self._retries.get(key)
        attempts = previous[1] + 1 if previous and previous[0] == identity else 1
        delay = 30 if code in {"EXECUTION_TARGET_CHANGED", "OPTION_CONTEXT_REQUIRED"} else min(30, 2 ** min(attempts - 1, 5))
        self._retries[key] = (identity, attempts, self._clock() + delay)

    async def collect(self, target, *, refresh=True):
        account = self.service.account
        require(account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Budget refresh requires independent Account evidence.")
        value = await account.snapshot(target, refresh=refresh)
        evidence = AccountEvidenceSnapshot.model_validate(value.model_dump(mode="json"))
        require(evidence.observation.execution_target == target, "EXECUTION_TARGET_CHANGED", "Account returned another context.")
        return await self.service.repository.refresh_account(evidence)

    async def run_once(self):
        if self.service.account is not self._client:
            self._client, self._retries = self.service.account, {}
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
            identity = tuple(row[field] for field in ("broker", "environment", "account_id", "profile_id", "generation"))
            retry = self._retries.get(row["account_key"])
            if retry and retry[0] == identity and self._clock() < retry[2]:
                continue
            try:
                target = ExecutionTarget(broker=row["broker"], environment=row["environment"], account_id=row["account_id"],
                    profile_id=row["profile_id"], expected_generation=row["generation"])
                await self.collect(target)
                self._retries.pop(row["account_key"], None)
                collected += 1
            except OptionDomainError as exc:
                self.defer(row["account_key"], identity, code=exc.code)
                LOGGER.debug("Account budget refresh waiting: %s", exc)
            except Exception:
                self.defer(row["account_key"], identity)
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
