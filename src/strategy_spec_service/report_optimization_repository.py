"""New report optimization aggregates and immutable command receipts, scoped locally."""

from __future__ import annotations
import json
from uuid import uuid4
from ati_shared_sdk.database import BaseRepository
from .combination_jobs import canonical, input_digest


class OptimizationRepository(BaseRepository):
    def __init__(self,*args,storage_codec=None,encryption_settings_provider=None,publish_update=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.storage_codec=storage_codec
        self.encryption_settings_provider=encryption_settings_provider
        self.publish_update=publish_update

    async def dump(self,document,context):
        if self.storage_codec is None: return canonical(document)
        stored=await self.storage_codec.encode_json_for_storage(document,
            settings=await self.encryption_settings_provider.current(),context_id=context,
            ref_kind='report-optimization')
        if stored.storage_mode=='plaintext': return stored.payload_json
        return canonical({'__optimizationStorage':True,'storage_mode':stored.storage_mode,
            'bundle_encryption_policy_id':stored.encryption_policy_id,'payload':stored.payload_json})

    async def decode(self,raw):
        value=json.loads(raw)
        if value.get('__optimizationStorage'):
            if self.storage_codec is None: raise ValueError('OPTIMIZATION_ENCRYPTION_UNAVAILABLE')
            return await self.storage_codec.decode_json_for_internal_use(value,payload_field='payload')
        return value

    async def ensure_schema(self):
        await self.execute("""CREATE TABLE IF NOT EXISTS report_optimization_entities (
            entity_id VARCHAR(64) PRIMARY KEY, kind VARCHAR(32) NOT NULL,
            revision BIGINT NOT NULL, state VARCHAR(64) NOT NULL, document_json LONGTEXT NOT NULL,
            updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            KEY ix_report_optimization_kind(kind,updated_at))""")
        await self.execute("""CREATE TABLE IF NOT EXISTS report_optimization_commands (
            entity_id VARCHAR(64) NOT NULL, request_id VARCHAR(64) NOT NULL,
            command_hash VARCHAR(64) NOT NULL, result_json LONGTEXT NOT NULL,
            PRIMARY KEY(entity_id,request_id))""")

        await self.execute("""CREATE TABLE IF NOT EXISTS report_optimization_feed (
            task_id VARCHAR(64) NOT NULL, session_date VARCHAR(10) NOT NULL,
            bar_start VARCHAR(40) NOT NULL, bar_hash VARCHAR(64) NOT NULL,
            observed_at VARCHAR(40) NOT NULL, bar_json LONGTEXT NOT NULL,
            PRIMARY KEY(task_id,session_date,bar_start))""")

    async def append_observation(self, task_id, day, bar, observed_at):
        stamp, digest = bar['timestamp'], input_digest(bar)
        async with self.session_factory() as session:
            await session.execute("""INSERT IGNORE INTO report_optimization_feed
                (task_id,session_date,bar_start,bar_hash,observed_at,bar_json) VALUES (?,?,?,?,?,?)""",
                (task_id, day, stamp, digest, observed_at, canonical(bar)))
            row = (await session.execute("""SELECT bar_hash FROM report_optimization_feed
                WHERE task_id=? AND session_date=? AND bar_start=?""", (task_id,day,stamp))).mappings().first()
            if row['bar_hash'] != digest:
                raise ValueError('FORWARD_OBSERVATION_REVISED')

    async def observations(self, task_id, day):
        rows = await self.fetch_all("""SELECT bar_json,observed_at FROM report_optimization_feed
            WHERE task_id=? AND session_date=? ORDER BY bar_start""", (task_id,day))
        return [{'bar':json.loads(r['bar_json']), 'observedAt':r['observed_at']} for r in rows]

    async def put_fact(self, identity, document):
        value={**document,'id':identity,'kind':'FACT','state':'FROZEN','revision':1}
        await self.execute("""INSERT IGNORE INTO report_optimization_entities
            (entity_id,kind,revision,state,document_json) VALUES (?,'FACT',1,'FROZEN',?)""",(identity,await self.dump(value,identity)))
        saved=await self.get(identity)
        if saved != value: raise ValueError('IMMUTABLE_FACT_CHANGED')
        return identity

    async def create_review_task(self, identity, document):
        value={**document,'id':identity,'kind':'TASK','revision':1}
        async with self.session_factory() as session:
            inserted = await session.execute("""INSERT IGNORE INTO report_optimization_entities
                (entity_id,kind,revision,state,document_json) VALUES (?,'TASK',1,?,?)""",
                (identity,value['state'],await self.dump(value,identity)))
            if inserted.rowcount and self.publish_update:
                session.after_commit(lambda: self.publish_update(identity, 'optimization'))
        saved=await self.get(identity)
        # A following Agent may already have advanced the immutable review task.
        if saved.get('sourceReviewId')!=value['sourceReviewId'] or saved.get('parentTaskId')!=value.get('parentTaskId'):
            raise ValueError('REVIEW_TASK_IDENTITY_CONFLICT')
        return identity

    async def get(self, entity_id):
        row = await self.fetch_one(
            "SELECT document_json FROM report_optimization_entities WHERE entity_id=?", (entity_id,)
        )
        if row is None:
            raise KeyError("OPTIMIZATION_NOT_FOUND")
        return await self.decode(row["document_json"])

    async def list_tasks(self):
        rows = await self.fetch_all(
            "SELECT document_json FROM report_optimization_entities WHERE kind='TASK' ORDER BY updated_at DESC,entity_id"
        )
        return [await self.decode(row["document_json"]) for row in rows]

    async def put_preview(self, document):
        identity = "rp-" + uuid4().hex
        document = {**document, "id": identity, "revision": 1}
        await self.execute(
            """INSERT INTO report_optimization_entities(entity_id,kind,revision,state,document_json)
            VALUES (?,'PREVIEW',1,'PREVIEW',?)""",
            (identity, await self.dump(document,identity)),
        )
        return document

    async def command(self, entity_id, *, request_id, expected_revision, payload, transform):
        """Lock/CAS, event append and aggregate publication share one transaction.

        transform is synchronous and performs no I/O. Native execution is reserved
        here, then reconciled separately with the same immutable request identity.
        """
        digest = input_digest(payload)
        async with self.session_factory() as session:
            row = (
                (
                    await session.execute(
                        "SELECT * FROM report_optimization_entities WHERE entity_id=? FOR UPDATE",
                        (entity_id,),
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise KeyError("OPTIMIZATION_NOT_FOUND")
            prior = (
                (
                    await session.execute(
                        "SELECT * FROM report_optimization_commands WHERE entity_id=? AND request_id=?",
                        (entity_id, request_id),
                    )
                )
                .mappings()
                .first()
            )
            if prior:
                if prior["command_hash"] != digest:
                    raise ValueError("IDEMPOTENCY_KEY_CONFLICT")
                return await self.decode(prior["result_json"])
            if row["revision"] != expected_revision:
                raise ValueError("OPERATION_CONFLICT")
            current = await self.decode(row["document_json"])
            updated = transform(current)
            updated = {**updated, "id": entity_id, "revision": expected_revision + 1}
            await session.execute(
                """UPDATE report_optimization_entities SET kind=?,revision=?,state=?,document_json=?,updated_at=UTC_TIMESTAMP(6)
                WHERE entity_id=?""",
                (
                    updated.get("kind", row["kind"]),
                    updated["revision"],
                    updated["state"],
                    await self.dump(updated,entity_id+":"+str(updated["revision"])),
                    entity_id,
                ),
            )
            await session.execute(
                """INSERT INTO report_optimization_commands(entity_id,request_id,command_hash,result_json) VALUES (?,?,?,?)""",
                (entity_id, request_id, digest, await self.dump(updated,entity_id+":"+request_id)),
            )
            if updated.get('kind', row['kind']) == 'TASK' and self.publish_update:
                session.after_commit(lambda: self.publish_update(entity_id, 'optimization'))
        return updated
