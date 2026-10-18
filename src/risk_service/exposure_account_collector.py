"""Project committed Account evidence into configured shared budgets.

Financial refresh is an explicit foreground/native-event action owned by
Account. This consumer never repeatedly asks Account to create a new native
observation merely to keep an old budget looking fresh.
"""

import asyncio
import logging

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget

LOGGER = logging.getLogger(__name__)


class ExposureAccountCollector:
    def __init__(self, service, *, signals=None):
        # Discovery updates service.account in place; never retain an old client.
        self.service, self.signals = service, signals
        self._after = ''

    async def collect(self, target, *, refresh=True):
        account = self.service.account
        require(account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Budget refresh requires independent Account evidence.")
        value = await account.snapshot(target, refresh=refresh)
        evidence = AccountEvidenceSnapshot.model_validate(value.model_dump(mode="json"))
        require(evidence.observation.execution_target == target, "EXECUTION_TARGET_CHANGED", "Account returned another context.")
        return await self.service.repository.refresh_account(evidence)

    async def run_once(self, *, account_keys=None, refresh=True):
        params = {'after': self._after}
        predicate = ''
        if account_keys is not None:
            if not account_keys:
                return 0
            params.update({f'key_{i}': key for i, key in enumerate(sorted(account_keys))})
            predicate = ' AND account_key IN (' + ','.join(':'+key for key in params if key != 'after') + ')'
        async with self.service.repository.sessions() as session:
            rows = (await session.execute("""SELECT account_key,broker,environment,account_id,profile_id,generation
                FROM account_exposure_budget WHERE options_enabled=TRUE AND generation>0 AND profile_id IS NOT NULL
                AND account_key>:after""" + predicate + ' ORDER BY account_key LIMIT 100', params)).mappings().all()
        collected = 0
        for row in rows:
            self._after = row['account_key']
            try:
                target = ExecutionTarget(broker=row['broker'], environment=row['environment'], account_id=row['account_id'],
                    profile_id=row['profile_id'], expected_generation=row['generation'])
                await self.collect(target, refresh=refresh)
                collected += 1
            except OptionDomainError as exc:
                LOGGER.debug('Account budget projection waiting for new evidence: %s', exc)
            except Exception:
                LOGGER.exception('Unable to project independent Account budget')
        if len(rows) < 100:
            self._after = ''
        return collected

    async def _project(self, account_keys=None):
        self._after = ''
        while True:
            await self.run_once(account_keys=account_keys, refresh=False)
            if not self._after:
                return

    async def run(self):
        require(self.signals is not None, 'EVENT_TRANSPORT_UNAVAILABLE', 'Account budget projection requires change notifications.')
        failures = 0
        while True:
            try:
                # Open before replay so a commit during replay cannot be lost.
                changes = await self.signals.open()
                await self._project_notified()
                failures = 0
                while True:
                    hints = await changes.wait()
                    keys = {subject for topic, subject in hints if topic == 'options.account'}
                    if any(topic == 'runtime.resync' for topic, _ in hints):
                        keys.add('*')
                    if keys:
                        await self._project_notified(None if '*' in keys else keys)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from ati_shared_sdk.common.event_consumers import transport_failure
                if not transport_failure(exc):
                    LOGGER.exception('Account budget subscription rejected; awaiting explicit restart')
                    return
                LOGGER.exception('Account budget subscription disconnected; durable evidence will be replayed on reconnect')
                # Reconnect failed transport; successful idle reads remain
                # blocked and never trigger periodic account/DB calls.
                await asyncio.sleep(min(30, 0.5 * 2 ** min(failures, 6)))
                failures += 1

    async def _project_notified(self, keys=None):
        try:
            await self._project(keys)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A failed projection waits for the next source notification or
            # transport reconnection. Do not turn a DB error into timer scans.
            LOGGER.exception('Budget projection awaits another committed Account notification')
