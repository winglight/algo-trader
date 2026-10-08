"""Durable paired inbox pull. Reception never selects an account or starts a plan."""

import asyncio
from dataclasses import asdict
from uuid import uuid4

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import require

from .imports import ReceiveImport
from .repository import checked, row, wire


class LocalInboxPuller:
    def __init__(self, repository, imports, transport, subject):
        require(type(subject) is str and 0 < len(subject) <= 128,
                "EXCHANGE_SUBJECT_UNCONFIGURED", "Bind the paired inbox to an explicit local user.")
        self.repository, self.imports, self.transport, self.subject = repository, imports, transport, subject
        self.scope = digest([transport.base_url, asdict(imports.verifier.audience), subject])

    async def run_once(self):
        token = str(uuid4())
        async with self.repository.sessions() as session:
            await session.execute("""INSERT INTO option_local_exchange_pull (scope_hash,subject)
                VALUES (:scope,:subject) ON DUPLICATE KEY UPDATE scope_hash=scope_hash""",
                dict(scope=self.scope, subject=self.subject))
            claimed = await session.execute("""UPDATE option_local_exchange_pull
                SET lease_token=:token,lease_until=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 60 SECOND)
                WHERE scope_hash=:scope AND next_attempt_at<=UTC_TIMESTAMP(6)
                  AND (lease_until IS NULL OR lease_until<=UTC_TIMESTAMP(6))""", dict(scope=self.scope, token=token))
            if claimed.rowcount != 1:
                return
        error, delay = None, 30
        try:
            # Bound work independently of transport/client settings. Network
            # I/O never holds a transaction or the opening/control worker lock.
            async with asyncio.timeout(25):
                delay = await self.pull(token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = getattr(exc, "code", "EXCHANGE_PULL_UNAVAILABLE")
        finally:
            async with self.repository.sessions() as session:
                await session.execute("""UPDATE option_local_exchange_pull
                    SET lease_token=NULL,lease_until=NULL,last_error=:error,
                        next_attempt_at=TIMESTAMPADD(SECOND,:delay,UTC_TIMESTAMP(6))
                    WHERE scope_hash=:scope AND lease_token=:token""",
                    dict(scope=self.scope, token=token, error=error, delay=delay))

    async def pending(self, session):
        return await row(session, """SELECT * FROM option_local_exchange_pull_item
            WHERE scope_hash=:scope AND state='DISCOVERED' AND next_attempt_at<=UTC_TIMESTAMP(6)
            ORDER BY created_at,bundle_id LIMIT 1""", dict(scope=self.scope))

    async def pull(self, token):
        async with self.repository.sessions() as session:
            state = await row(session, "SELECT * FROM option_local_exchange_pull WHERE scope_hash=:scope", dict(scope=self.scope))
            item = await self.pending(session)
        if item is None:
            page = await self.transport.list_bundles(cursor=state["page_cursor"], limit=50)
            require(page.next_cursor is None or page.next_cursor != state["page_cursor"],
                    "EXCHANGE_PAGE_INVALID", "Bundle pagination did not advance.")
            wanted = self.imports.verifier.audience
            require(all((entry.instance_id, entry.environment) == (wanted.instance_id, wanted.environment) for entry in page.items),
                    "EXCHANGE_AUDIENCE_MISMATCH", "Bundle page belongs to another installation.")
            async with self.repository.sessions() as session:
                current = await row(session, "SELECT * FROM option_local_exchange_pull WHERE scope_hash=:scope FOR UPDATE", dict(scope=self.scope))
                require(current["lease_token"] == token, "EXCHANGE_PULL_LEASE_LOST", "Pull ownership changed.")
                for entry in page.items:
                    summary = entry.model_dump(mode="json")
                    await session.execute("""INSERT INTO option_local_exchange_pull_item
                        (scope_hash,bundle_id,bundle_hash,summary,summary_hash)
                        VALUES (:scope,:id,:bundle,:summary,:hash)
                        ON DUPLICATE KEY UPDATE
                          last_error=IF(bundle_hash<>:bundle,'EXCHANGE_REPLAY_CONFLICT',last_error),
                          state=IF(bundle_hash<>:bundle,'QUARANTINED',state)""",
                        dict(scope=self.scope, id=entry.bundle_id, bundle=entry.payload_hash, summary=wire(summary), hash=digest(summary)))
                # Advance only after all advertised identities are durable.
                await session.execute("UPDATE option_local_exchange_pull SET page_cursor=:cursor WHERE scope_hash=:scope",
                    dict(scope=self.scope, cursor=page.next_cursor))
                state["page_cursor"] = page.next_cursor
                item = await self.pending(session)
        if item is not None:
            await self.receive(item)
        async with self.repository.sessions() as session:
            remaining = await self.pending(session)
        return 1 if remaining is not None or state["page_cursor"] is not None else 30

    async def receive(self, item):
        envelope, envelope_hash, result, error, status = None, None, None, None, "DISCOVERED"
        try:
            summary = checked(item["summary"], item["summary_hash"])
            async with self.repository.sessions() as session:
                now = await self.repository.now(session)
            require(now < utc_datetime(summary["expires_at"]), "BUNDLE_EXPIRED", "Advertised bundle has expired.")
            signed = await self.transport.download_bundle(item["bundle_id"])
            envelope = signed.model_dump(mode="json")
            envelope_hash = digest(envelope)
            bundle = self.imports.verifier.verify(signed)
            require((bundle.bundle_id, bundle.payload_hash) == (item["bundle_id"], summary["payload_hash"]),
                    "EXCHANGE_REPLAY_CONFLICT", "Signed payload differs from the advertised bundle.")
            result = await self.imports.receive(ReceiveImport(envelope=signed), self.subject,
                "pull_" + digest([self.scope, bundle.bundle_id, bundle.payload_hash]))
            status = "QUARANTINED" if result["status"] == "QUARANTINED" else "RECEIVED"
            error = "EXCHANGE_REPLAY_CONFLICT" if status == "QUARANTINED" else None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = getattr(exc, "code", "EXCHANGE_PULL_UNAVAILABLE")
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
