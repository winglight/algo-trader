"""Durable paired inbox pull. Reception never selects an account or starts a plan."""

import asyncio
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import require, OptionDomainError

from .imports import ReceiveImport
from .repository import checked, row, wire
from .runtime_diagnostics import record_runtime_error


class LocalInboxPuller:
    def __init__(self, repository, imports, transport, subject):
        require(type(subject) is str and 0 < len(subject) <= 128,
                "EXCHANGE_SUBJECT_UNCONFIGURED", "Bind the paired inbox to an explicit local user.")
        self.repository, self.imports, self.transport, self.subject = repository, imports, transport, subject
        self.scope = digest([transport.base_url, asdict(imports.reader.audience), subject])

    async def _state(self, session):
        await session.execute("""INSERT INTO option_local_exchange_pull (scope_hash,subject)
            VALUES (:scope,:subject) ON DUPLICATE KEY UPDATE scope_hash=scope_hash""",
            dict(scope=self.scope, subject=self.subject))

    async def failed(self, code):
        async with self.repository.sessions() as session:
            await self._state(session)
            await session.execute('UPDATE option_local_exchange_pull SET last_error=:code WHERE scope_hash=:scope',
                dict(scope=self.scope, code=code))

    async def failure_notified(self, code):
        try:
            await self.failed(code)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception('Inbox diagnostic write awaits another source change')

    async def replay_notified(self, observed):
        try:
            deadline = await self.replay()
            if observed is not None:
                observed('exchange', 'CYCLE_COMPLETED')
            return deadline
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A SQL/catalog failure is not a broken SSE connection. Keep the
            # live subscription blocked for the next actual source event.
            code = getattr(exc, 'code', 'EXCHANGE_PULL_UNAVAILABLE')
            await record_runtime_error(self.repository, exc, 'inbox_replay', subject=self.subject)
            await self.failure_notified(code)
            if observed is not None:
                observed('exchange', 'ERROR', code)
            logging.getLogger(__name__).exception('Inbox replay awaits another committed source change')

    async def replay(self):
        """Finite normal catalog replay on a pushed change, never on a cadence."""
        token = str(uuid4())
        async with self.repository.sessions() as session:
            await self._state(session)
            claimed = await session.execute("""UPDATE option_local_exchange_pull SET lease_token=:token,
                lease_until=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 60 SECOND) WHERE scope_hash=:scope
                AND (lease_until IS NULL OR lease_until<=UTC_TIMESTAMP(6))""", dict(scope=self.scope, token=token))
            if claimed.rowcount != 1:
                retained = await row(session, 'SELECT lease_until FROM option_local_exchange_pull WHERE scope_hash=:scope', dict(scope=self.scope))
                return retained['lease_until'].replace(tzinfo=timezone.utc) if retained and retained['lease_until'] else None
        error = None
        try:
            cursor, seen = None, set()
            while True:
                page = await self.transport.list_bundles(cursor=cursor, limit=50)
                wanted = self.imports.reader.audience
                require(all((item.instance_id, item.environment) == (wanted.instance_id, wanted.environment) for item in page.items),
                    'EXCHANGE_AUDIENCE_MISMATCH', 'Bundle page belongs to another installation.')
                require(page.next_cursor is None or page.next_cursor not in seen | {cursor},
                    'EXCHANGE_PAGE_INVALID', 'Bundle pagination must advance without cycling.')
                async with self.repository.sessions() as session:
                    current = await row(session, 'SELECT * FROM option_local_exchange_pull WHERE scope_hash=:scope FOR UPDATE', dict(scope=self.scope))
                    require(current['lease_token'] == token, 'EXCHANGE_PULL_LEASE_LOST', 'Reception ownership changed.')
                    for item in page.items:
                        summary = item.model_dump(mode='json')
                        await session.execute("""INSERT INTO option_local_exchange_pull_item
                            (scope_hash,bundle_id,bundle_hash,summary,summary_hash) VALUES (:scope,:id,:bundle,:summary,:hash)
                            ON DUPLICATE KEY UPDATE last_error=IF(bundle_hash<>:bundle,'EXCHANGE_REPLAY_CONFLICT',last_error),
                            state=IF(bundle_hash<>:bundle,'QUARANTINED',state)""",
                            dict(scope=self.scope, id=item.bundle_id, bundle=item.payload_hash, summary=wire(summary), hash=digest(summary)))
                    await session.execute("""UPDATE option_local_exchange_pull SET page_cursor=:cursor,
                        lease_until=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 60 SECOND) WHERE scope_hash=:scope AND lease_token=:token""",
                        dict(scope=self.scope, token=token, cursor=page.next_cursor))
                if page.next_cursor is None:
                    break
                seen.add(cursor)
                cursor = page.next_cursor
            after = ''
            while True:
                async with self.repository.sessions() as session:
                    items = (await session.execute("""SELECT * FROM option_local_exchange_pull_item
                        WHERE scope_hash=:scope AND state='DISCOVERED' AND bundle_id>:after ORDER BY bundle_id LIMIT 100""",
                        dict(scope=self.scope, after=after))).mappings().all()
                for item in items:
                    # Each saved identity is attempted once for this source
                    # event, including failures. A failed old item cannot loop
                    # forever or hide a later available bundle.
                    await self.receive(item)
                    async with self.repository.sessions() as session:
                        await session.execute("""UPDATE option_local_exchange_pull SET lease_until=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 60 SECOND)
                            WHERE scope_hash=:scope AND lease_token=:token""", dict(scope=self.scope, token=token))
                if len(items) < 100:
                    break
                after = items[-1]['bundle_id']
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = getattr(exc, 'code', 'EXCHANGE_PULL_UNAVAILABLE')
            await record_runtime_error(self.repository, exc, 'inbox_delivery', subject=self.subject)
            logging.getLogger(__name__).warning('Inbox replay awaits another source change: %s', error)
        finally:
            async with self.repository.sessions() as session:
                await session.execute("""UPDATE option_local_exchange_pull SET lease_token=NULL,lease_until=NULL,
                    last_error=:error,next_attempt_at=UTC_TIMESTAMP(6) WHERE scope_hash=:scope AND lease_token=:token""",
                    dict(scope=self.scope, token=token, error=error))

    async def run(self, *, observed=None):
        cursor, failures, deadline = None, 0, None
        while True:
            source = pending = waiting = None
            try:
                audience = self.imports.reader.audience
                source = self.transport.exchange_events(cursor=cursor, instance_id=audience.instance_id, environment=audience.environment)
                while True:
                    if pending is None:
                        pending = asyncio.create_task(anext(source))
                    if deadline is not None and waiting is None:
                        waiting = asyncio.create_task(asyncio.sleep(max(0, (deadline-datetime.now(timezone.utc)).total_seconds())+.01))
                    done, _ = await asyncio.wait({pending} | ({waiting} if waiting is not None else set()), return_when=asyncio.FIRST_COMPLETED)
                    if pending in done:
                        event = pending.result()
                        pending = None
                        cursor = event.cursor
                        if event.type == 'exchange.closed':
                            await self.failure_notified(event.code or 'EXCHANGE_PAIRING_REQUIRED')
                            if observed is not None:
                                observed('exchange', 'PAIRING_REQUIRED', event.code or 'EXCHANGE_PAIRING_REQUIRED')
                            return
                    if waiting is not None:
                        waiting.cancel()
                        await asyncio.gather(waiting, return_exceptions=True)
                        waiting = None
                    deadline = await self.replay_notified(observed)
                    signals = self.repository.events.signals
                    if signals is not None:
                        signals.notify('options.exchange', self.subject)
                    failures = 0
            except asyncio.CancelledError:
                raise
            except OptionDomainError as exc:
                if failures == 0:
                    await record_runtime_error(self.repository, exc, 'inbox_subscription', subject=self.subject)
                await self.failure_notified(exc.code)
                from ati_shared_sdk.common.event_consumers import transport_failure
                if not transport_failure(exc):
                    if observed is not None:
                        observed('exchange', 'ERROR', exc.code)
                    return
            except Exception as exc:
                if failures == 0 and not isinstance(exc, StopAsyncIteration):
                    await record_runtime_error(self.repository, exc, 'inbox_subscription', subject=self.subject)
                from ati_shared_sdk.common.event_consumers import transport_failure
                if not transport_failure(exc) and not isinstance(exc, StopAsyncIteration):
                    logging.getLogger(__name__).exception('Inbox push subscription rejected; awaiting explicit restart')
                    return
                logging.getLogger(__name__).warning('Inbox push transport disconnected; replay follows reconnect', exc_info=True)
            finally:
                for task in (pending, waiting):
                    if task is not None:
                        task.cancel()
                await asyncio.gather(*(task for task in (pending, waiting) if task is not None), return_exceptions=True)
                if source is not None:
                    await source.aclose()
            await asyncio.sleep(min(30, .5*2**min(failures, 6)))
            failures += 1

    async def run_once(self):
        return await self.replay()

    async def receive(self, item):
        envelope, envelope_hash, result, error, status = None, None, None, None, "DISCOVERED"
        try:
            summary = checked(item["summary"], item["summary_hash"])
            async with self.repository.sessions() as session:
                now = await self.repository.now(session)
            require(now < utc_datetime(summary["expires_at"]), "BUNDLE_EXPIRED", "Advertised bundle has expired.")
            delivery = await self.transport.download_bundle(item["bundle_id"])
            envelope = delivery.model_dump(mode="json")
            envelope_hash = digest(envelope)
            bundle = self.imports.reader.read(delivery)
            require((bundle.bundle_id, bundle.payload_hash) == (item["bundle_id"], summary["payload_hash"]),
                    "EXCHANGE_REPLAY_CONFLICT", "Definition payload differs from the advertised bundle.")
            result = await self.imports.receive(ReceiveImport(delivery=delivery), self.subject,
                "pull_" + digest([self.scope, bundle.bundle_id, bundle.payload_hash]))
            status = "QUARANTINED" if result["status"] == "QUARANTINED" else "RECEIVED"
            error = "EXCHANGE_REPLAY_CONFLICT" if status == "QUARANTINED" else None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = getattr(exc, "code", "EXCHANGE_PULL_UNAVAILABLE")
            await record_runtime_error(self.repository, exc, 'inbox_import', subject=self.subject)
            if (error.startswith("EXCHANGE_") and error not in {
                    "EXCHANGE_DELIVERY_UNAVAILABLE", "EXCHANGE_PULL_UNAVAILABLE"}) or error == "BUNDLE_EXPIRED":
                status = "QUARANTINED"
        async with self.repository.sessions() as session:
            await session.execute("""UPDATE option_local_exchange_pull_item
                SET state=:state,import_id=:import_id,last_error=:error,
                    envelope=:envelope,envelope_hash=:hash,
                    next_attempt_at=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 30 SECOND)
                WHERE scope_hash=:scope AND bundle_id=:id AND state='DISCOVERED'""",
                dict(scope=self.scope, id=item["bundle_id"], state=status,
                     import_id=result.get("import_id") if result else None, error=error,
                     envelope=wire(envelope) if envelope else None, hash=envelope_hash))
