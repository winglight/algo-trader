from __future__ import annotations

import asyncio
import json
from pathlib import Path
import unittest

from src.screeners.dashboard_snapshot import DashboardSnapshotPublisher, latest_candidate_page


def item(screener_id="test-a", symbol="TEST"):
    return {
        "definition": {"id": screener_id, "revision": 1},
        "candidateDefinition": {"id": screener_id, "revision": 1},
        "runtime": {"state": "RUNNING"},
        "recentCandidates": {"items": [{"symbol": symbol}], "limit": 100},
    }


class DashboardSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []
        self.calls = []

        async def load(screener_id):
            self.calls.append(screener_id)
            return item(screener_id)

        async def publish(channel, payload):
            self.sent.append((channel, json.loads(payload)))

        self.publisher = DashboardSnapshotPublisher(load, publish, debounce_seconds=0)

    async def asyncTearDown(self):
        await self.publisher.close()

    async def drain(self):
        for _ in range(100):
            if not self.publisher._tasks:
                return
            await asyncio.sleep(0)
        self.fail("publisher did not drain")

    async def test_one_changed_screener_is_coalesced_not_all_definitions(self):
        for _ in range(50):
            self.publisher.notify("test-a")
        await self.drain()
        self.assertEqual(self.calls, ["test-a"])
        channel, envelope = self.sent[0]
        self.assertEqual(channel, "screeners:runtime:test-a:events")
        self.assertTrue(envelope["complete"])
        self.assertEqual(envelope["payload"], item())

    async def test_change_during_read_gets_one_trailing_snapshot(self):
        entered, release = asyncio.Event(), asyncio.Event()
        reads = 0

        async def load(screener_id):
            nonlocal reads
            reads += 1
            if reads == 1:
                entered.set()
                await release.wait()
            return item(screener_id, f"TEST{reads}")

        self.publisher.load = load
        self.publisher.notify("test-a")
        await entered.wait()
        for _ in range(10):
            self.publisher.notify("test-a")
        release.set()
        await self.drain()
        self.assertEqual(reads, 2)
        self.assertEqual([event["sequence"] for _, event in self.sent], [1, 2])
        self.assertEqual(self.sent[-1][1]["payload"]["recentCandidates"]["items"][0]["symbol"], "TEST2")

    async def test_recovery_and_events_share_per_screener_order(self):
        first = await self.publisher.snapshot("test-a")
        other = await self.publisher.snapshot("test-b")
        self.publisher.notify("test-a")
        await self.drain()
        self.assertEqual((first["sequence"], other["sequence"], self.sent[0][1]["sequence"]), (1, 1, 2))
        self.assertEqual(first["streamId"], self.sent[0][1]["streamId"])

    async def test_concurrent_dashboard_reads_share_the_result_even_if_one_waiter_cancels(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def load(screener_id):
            self.calls.append(screener_id)
            started.set()
            await release.wait()
            return item(screener_id)

        self.publisher.load = load
        first = asyncio.create_task(self.publisher.read("test-a"))
        await started.wait()
        second = asyncio.create_task(self.publisher.read("test-a"))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        result = await second
        self.assertEqual(result["sequence"], 1)
        self.assertEqual(self.calls, ["test-a"])

    async def test_oversize_is_invalidation_not_silent_partial_snapshot(self):
        self.publisher.max_push_bytes = 16
        self.publisher.notify("test-a")
        await self.drain()
        envelope = self.sent[0][1]
        self.assertFalse(envelope["complete"])
        self.assertNotIn("payload", envelope)
        self.assertEqual(envelope["reason"], "snapshot_too_large")
        recovered = await self.publisher.snapshot("test-a")
        self.assertTrue(recovered["complete"])
        self.assertEqual(recovered["payload"], item())

    async def test_load_failure_retains_error_without_polling(self):
        async def fail(_id):
            self.calls.append(_id)
            raise RuntimeError("sensitive upstream detail")

        self.publisher.load = fail
        self.publisher.notify("test-a")
        await self.drain()
        self.assertEqual(self.calls, ["test-a"])
        envelope = self.sent[0][1]
        self.assertFalse(envelope["complete"])
        self.assertEqual(envelope["reason"], "snapshot_unavailable")
        self.assertNotIn("sensitive", json.dumps(envelope))

    async def test_close_cancels_inflight_and_future_notifications(self):
        entered = asyncio.Event()
        async def wait(_id):
            entered.set()
            await asyncio.Event().wait()
        self.publisher.load = wait
        self.publisher.notify("test-a")
        await entered.wait()
        await self.publisher.close()
        self.publisher.notify("test-b")
        await asyncio.sleep(0)
        self.assertFalse(self.publisher._tasks)
        self.assertFalse(self.sent)

    def test_latest_saved_cycle_contract_preserves_history_metadata(self):
        page = {"items": [{"cycle_id": "new", "symbol": "AAA"}, {"cycle_id": "new", "symbol": "BBB"},
                          {"cycle_id": "old", "symbol": "CCC"}], "total": 300, "hasMore": True, "limit": 100}
        recent = latest_candidate_page(page)
        self.assertEqual([row["symbol"] for row in recent["items"]], ["AAA", "BBB"])
        self.assertEqual(recent["candidateCount"], 2)
        self.assertTrue(recent["hasMore"])
        self.assertEqual(recent["total"], 300)
        self.assertEqual(latest_candidate_page({"items": []})["items"], [])

    def test_runtime_source_wires_canonical_loader_not_bounded_trace(self):
        root = Path(__file__).resolve().parents[2]
        service = (root / "src/screeners/service.py").read_text()
        runtime = (root / "src/screeners/runtime_coordinator.py").read_text()
        routes = (root / "src/screeners/routes/runtime.py").read_text()
        self.assertIn('dashboard.notify(self.definition.id)', runtime)
        self.assertIn('enrich_display=False', service)
        self.assertIn('recentCandidates": latest_candidate_page(page)', service)
        self.assertIn('/runtime/dashboard"', routes)


if __name__ == "__main__":
    unittest.main()
