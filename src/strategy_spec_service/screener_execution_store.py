"""Binding-owned state and durable native intents; no report combination writes."""

from contextlib import asynccontextmanager
import json

from fastapi.encoders import jsonable_encoder
from decimal import Decimal

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS screener_strategy_execution (
        binding_id VARCHAR(64) NOT NULL PRIMARY KEY,
        state_json LONGTEXT NOT NULL, error_code VARCHAR(512) NULL,
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS screener_strategy_intents (
        intent_id VARCHAR(128) NOT NULL PRIMARY KEY, binding_id VARCHAR(64) NOT NULL,
        session_date DATE NOT NULL, instrument_id VARCHAR(191) NOT NULL,
        request_json LONGTEXT NOT NULL, protection_json LONGTEXT NOT NULL,
        state VARCHAR(32) NOT NULL, result_json LONGTEXT NULL, expires_at DATETIME(6) NOT NULL,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        KEY idx_screener_intents_binding(binding_id,session_date,intent_id),
        UNIQUE KEY uq_screener_entry(binding_id,session_date,instrument_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
)


def encode(value):
    return json.dumps(
        jsonable_encoder(value, custom_encoder={Decimal: str}),
        sort_keys=True,
        separators=(",", ":"),
    )


class ExecutionStore:
    def __init__(self, repo):
        self.repo = repo

    async def ensure_schema(self):
        for sql in SCHEMA:
            await self.repo.execute(sql)

    async def enabled(self):
        return await self.repo.fetch_all("""SELECT b.* FROM screener_strategy_bindings b WHERE enabled=1
            OR EXISTS (SELECT 1 FROM screener_strategy_intents i WHERE i.binding_id=b.binding_id
                AND i.state IN ('PREPARED','SUBMITTED')) ORDER BY binding_id""")

    @asynccontextmanager
    async def locked(self, binding_id):
        async with self.repo.session_factory() as session:
            result = await session.execute(
                "SELECT * FROM screener_strategy_bindings WHERE binding_id=? FOR UPDATE",
                (binding_id,),
            )
            bindings = await self.repo._consume(result, many=True)
            if not bindings:
                raise ValueError("SCREENER_BINDING_MISSING")
            await session.execute(
                "INSERT IGNORE INTO screener_strategy_execution(binding_id,state_json) VALUES (?,'{}')",
                (binding_id,),
            )
            result = await session.execute(
                "SELECT * FROM screener_strategy_execution WHERE binding_id=? FOR UPDATE",
                (binding_id,),
            )
            row = (await self.repo._consume(result, many=True))[0]
            state = json.loads(row["state_json"])
            yield session, bindings[0], state
            await session.execute(
                "UPDATE screener_strategy_execution SET state_json=?,error_code=NULL,updated_at=CURRENT_TIMESTAMP(6) WHERE binding_id=?",
                (encode(state), binding_id),
            )
            await session.commit()

    async def intents(self, binding_id, session=None, *, day=None, active_only=False):
        sql = "SELECT * FROM screener_strategy_intents WHERE binding_id=?"
        args = (binding_id,)
        if day is not None:
            sql += " AND (session_date=? OR state IN ('PREPARED','SUBMITTED'))"
            args += (day,)
        elif active_only:
            sql += " AND state IN ('PREPARED','SUBMITTED')"
        sql += " ORDER BY created_at,intent_id"
        if session is None:
            return await self.repo.fetch_all(sql, args)
        return await self.repo._consume(await session.execute(sql + " FOR UPDATE", args), many=True)

    async def prepare(
        self, session, *, identity, binding, day, instrument, intent, protection, expires
    ):
        await session.execute(
            """INSERT INTO screener_strategy_intents
            (intent_id,binding_id,session_date,instrument_id,request_json,protection_json,state,expires_at)
            VALUES (?,?,?,?,?,?,'PREPARED',?)""",
            (
                identity,
                binding,
                day,
                instrument,
                encode(intent),
                encode(protection),
                expires.replace(tzinfo=None),
            ),
        )

    async def result(self, session, identity, state, result):
        await session.execute(
            "UPDATE screener_strategy_intents SET state=?,result_json=?,updated_at=CURRENT_TIMESTAMP(6) WHERE intent_id=?",
            (state, encode(result), identity),
        )

    async def error(self, binding_id, error):
        await self.repo.execute(
            "UPDATE screener_strategy_execution SET error_code=?,updated_at=CURRENT_TIMESTAMP(6) WHERE binding_id=?",
            (str(error)[:512], binding_id),
        )
