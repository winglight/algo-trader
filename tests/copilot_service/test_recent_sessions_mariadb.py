"""Run only against an explicitly configured disposable BUG-869 database."""

import asyncio
import os
from urllib.parse import urlsplit
from time import perf_counter
import pytest
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.copilot_service.repository import CopilotRepository


pytestmark = pytest.mark.skipif(
    not os.getenv("COPILOT_TEST_MARIADB_URL"), reason="isolated MariaDB required"
)


def test_disposable_copilot_schema_upgrade_owner_ordering_and_indexes():
    async def check():
        dsn = os.environ["COPILOT_TEST_MARIADB_URL"]
        p = urlsplit(dsn)
        assert p.hostname == "127.0.0.1" and p.path.startswith("/copilot_test_bug869_")
        engine = create_async_engine(DatabaseSettings(dsn=dsn))
        repo = CopilotRepository(engine.session_factory())
        try:
            await repo.ensure_schema()
            await repo.execute("ALTER TABLE copilot_sessions DROP INDEX copilot_recent_owner")
            await repo.execute("ALTER TABLE copilot_turns DROP INDEX copilot_first_turn")
            await repo.ensure_schema()
            await repo.ensure_schema()
            own = "1" * 64
            foreign = "2" * 64
            async with repo.session_factory() as session:
                for i in range(160):
                    key = f"fixture-{i:04}"
                    await session.execute(
                        "INSERT INTO copilot_sessions(id,owner,scope_key,scope_json,created_at,updated_at) VALUES (?,?,?,?,1,?)",
                        (key, own if i < 2 else foreign, f"{i:064x}", "{}", i),
                    )
                for key, text in [("turn-z", "later-tie"), ("turn-a", "first-tie")]:
                    await session.execute(
                        """INSERT INTO copilot_turns(id,session_id,request_id,input_digest,feature,state,input_json,created_at,updated_at)
                        VALUES (?,'fixture-0001',?,?,'chat','completed',?,1,1)""",
                        (key, key, "a" * 64, '{"text":"' + text + '"}'),
                    )
                await session.commit()
            started = perf_counter()
            items = await repo.recent_sessions(own, 50)
            print("isolated indexed sessions query seconds:", round(perf_counter() - started, 6))
            assert [i["id"] for i in items] == ["fixture-0001", "fixture-0000"] and items[0][
                "title"
            ] == "first-tie"
            for table, key, columns in [
                ("copilot_sessions", "copilot_recent_owner", ["owner", "updated_at", "id"]),
                ("copilot_turns", "copilot_first_turn", ["session_id", "created_at", "id"]),
            ]:
                index = await repo.fetch_all(
                    "SHOW INDEX FROM " + table + " WHERE Key_name=?", (key,)
                )
                assert [
                    i["Column_name"] for i in sorted(index, key=lambda i: i["Seq_in_index"])
                ] == columns
            plan = await repo.fetch_all(
                "EXPLAIN SELECT s.id,(SELECT t.input_json FROM copilot_turns t WHERE t.session_id=s.id ORDER BY t.created_at,t.id LIMIT 1) first_input FROM copilot_sessions s WHERE s.owner=? ORDER BY s.updated_at DESC,s.id DESC LIMIT 20",
                (own,),
            )
            print(
                [
                    {
                        k: r.get(k)
                        for k in ("table", "type", "possible_keys", "key", "rows", "Extra")
                    }
                    for r in plan
                ]
            )
        finally:
            await engine.dispose()

    asyncio.run(check())
