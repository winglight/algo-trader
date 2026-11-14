import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

spec = importlib.util.spec_from_file_location(
    "recovery",
    Path(__file__).parents[1] / "src/strategy_spec_service/signal_recovery.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def repo(events):
    async def exists(**args):
        return args["event_name"] in events

    return SimpleNamespace(runtime_event_exists=exists)


class Tests(unittest.IsolatedAsyncioTestCase):
    async def classify(self, events, client=None):
        return await m.classify_generated_signal(
            repo(events), client, signal_id="s", intent_id="i"
        )

    async def test_generated_not_receipt(self):
        for events, expected in [
            (set(), "new"),
            ({"signal.generated"}, "retry_before_submit"),
            ({"signal.generated", "order.submit_blocked"}, "terminal"),
            ({"signal.generated", "order.submit_skipped"}, "terminal"),
        ]:
            with self.subTest(events=events):
                self.assertEqual(await self.classify(events), expected)

    async def test_unknown_never_resends(self):
        for items, expected in [
            ([], "unknown"),
            ([{"command_id": "different"}], "unknown"),
            ([{"command_id": "i"}], "recorded"),
            ([{"command_id": "i"}, {"command_id": "i"}], "unknown"),
        ]:
            client = SimpleNamespace(
                list_orders=AsyncMock(return_value={"items": items}),
                submit_order_intent=AsyncMock(),
            )
            self.assertEqual(
                await self.classify(
                    {"signal.generated", "order.intent.submitted"}, client
                ),
                expected,
            )
            self.assertEqual(client.list_orders.await_args.args[0]["command_id"], "i")
            client.submit_order_intent.assert_not_awaited()

    async def test_query_failure_unknown(self):
        client = SimpleNamespace(
            list_orders=AsyncMock(side_effect=RuntimeError("offline"))
        )
        self.assertEqual(
            await self.classify({"signal.generated", "order.submit_failed"}, client),
            "unknown",
        )


if __name__ == "__main__":
    unittest.main()
