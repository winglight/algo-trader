"""Offline regressions for order callbacks and legacy-schema orphan protection.

Execute the actual methods from the checked-out source without importing optional
broker/service dependencies. SQL runs against fresh in-memory SQLite databases;
there are no external endpoints, order submissions, or account fixtures.
"""
from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timezone
from enum import Enum
import logging
from pathlib import Path
import sqlite3
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parents[2]


def methods(path, class_name, names):
    tree = ast.parse((ROOT / path).read_text())
    owner = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                 and node.name == class_name)
    body = [node for node in owner.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in names]
    assert {node.name for node in body} == set(names)
    selected = ast.Module(body=[
        ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
        ast.ClassDef(name=class_name, bases=[], keywords=[], body=body, decorator_list=[]),
    ], type_ignores=[])
    namespace = {
        "__name__": "offline_orders",
        "__package__": "offline_orders",
        "asyncio": asyncio, "datetime": datetime, "timezone": timezone,
        "LOGGER": logging.getLogger(__name__),
    }
    exec(compile(ast.fix_missing_locations(selected), str(ROOT / path), "exec"), namespace)
    return namespace[class_name], namespace


class OrderStatus(str, Enum):
    SUBMITTED = "Submitted"
    PENDING_SUBMIT = "PendingSubmit"
    INACTIVE = "Inactive"


RepositoryMethods, repository_globals = methods(
    "src/orders/repository.py", "OrderRepository",
    {"deactivate_unidentified", "_get_available_columns", "_record_changed"},
)
repository_globals["OrderStatus"] = OrderStatus


class Session:
    def __init__(self, repository):
        self.repository = repository
        self.callbacks = []

    async def __aenter__(self):
        return self

    async def execute(self, sql, parameters=()):
        if sql.lstrip().startswith("UPDATE"):
            self.repository.update_attempts += 1
            if self.repository.before_update is not None:
                self.repository.before_update()
        return self.repository.connection.execute(sql, parameters)

    def after_commit(self, callback):
        self.callbacks.append(callback)

    async def __aexit__(self, exc_type, exc, traceback):
        if exc_type is not None:
            self.repository.connection.rollback()
            return
        self.repository.connection.commit()
        for callback in self.callbacks:
            callback()


class Repository(RepositoryMethods):
    _LOGGER = logging.getLogger(__name__)

    def __init__(self, columns):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        definitions = {
            "id": "INTEGER PRIMARY KEY", "status": "TEXT", "rejection_reason": "TEXT",
            "updated_at": "TEXT", "created_at": "TEXT", "adapter_order_id": "TEXT",
            "filled_quantity": "REAL DEFAULT 0", "is_deleted": "INTEGER DEFAULT 0",
            "reduce_only": "INTEGER DEFAULT 0", "position_effect": "TEXT", "raw_payload": "TEXT",
        }
        self.connection.execute("CREATE TABLE orders (" + ", ".join(
            name + " " + definition for name, definition in definitions.items()
            if name in columns) + ")")
        self._orders_columns = None
        self._columns_lock = asyncio.Lock()
        self.listener = Mock()
        self._change_listeners = [self.listener]
        self.session_factory = lambda: Session(self)
        self.update_attempts = 0
        self.before_update = None

    async def fetch_all(self, sql, parameters=()):
        return [dict(row) for row in self.connection.execute(sql, parameters)]

    async def get_by_id(self, order_id):
        row = self.connection.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return SimpleNamespace(**dict(row)) if row else None

    @staticmethod
    def _format_datetime(value):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def insert(self, **fields):
        values = {
            "id": 1, "status": "Submitted", "rejection_reason": None,
            "updated_at": "2026-11-16 12:00:00", "created_at": "2026-11-16 12:00:00",
            "adapter_order_id": None, "filled_quantity": 0, "is_deleted": 0,
            "reduce_only": 0, "position_effect": "OPEN",
        }
        available = {row["name"] for row in self.connection.execute("PRAGMA table_info(orders)")}
        values.update(fields)
        values = {key: value for key, value in values.items() if key in available}
        self.connection.execute("INSERT INTO orders (" + ", ".join(values) + ") VALUES ("
                                + ", ".join("?" for _ in values) + ")", tuple(values.values()))
        self.connection.commit()


ALL_COLUMNS = {
    "id", "status", "rejection_reason", "updated_at", "created_at",
    "adapter_order_id", "filled_quantity", "is_deleted", "reduce_only", "position_effect", "raw_payload",
}
CUTOFF = datetime(2026, 11, 16, 12, 1, tzinfo=timezone.utc)


class UnidentifiedSchemaTests(unittest.IsolatedAsyncioTestCase):
    def repository(self, missing=()):
        repository = Repository(ALL_COLUMNS - set(missing))
        self.addCleanup(repository.connection.close)
        return repository

    async def test_legacy_schema_retains_order_without_attempting_update(self):
        for missing in ({"reduce_only"}, {"position_effect"}, {"reduce_only", "position_effect"}):
            with self.subTest(missing=missing):
                repository = self.repository(missing)
                repository.insert()
                before = vars(await repository.get_by_id(1))
                with self.assertLogs(__name__, level="WARNING") as logs:
                    actual = await repository.deactivate_unidentified(1, cutoff=CUTOFF)
                self.assertEqual(vars(actual), before)
                self.assertEqual(repository.update_attempts, 0)
                repository.listener.assert_not_called()
                self.assertIn("exit protection", logs.output[0])
                for name in missing:
                    self.assertIn(name, logs.output[0])

    async def test_legacy_missing_record_returns_none(self):
        repository = self.repository({"reduce_only"})
        with self.assertLogs(__name__, level="WARNING"):
            self.assertIsNone(await repository.deactivate_unidentified(404, cutoff=CUTOFF))
        self.assertEqual(repository.update_attempts, 0)
        repository.listener.assert_not_called()

    async def test_complete_schema_inactivates_only_eligible_entry_after_commit(self):
        for status in ("Submitted", "PendingSubmit"):
            with self.subTest(status=status):
                repository = self.repository()
                repository.insert(status=status)
                actual = await repository.deactivate_unidentified(1, cutoff=CUTOFF)
                self.assertEqual(actual.status, "Inactive")
                self.assertTrue(actual.rejection_reason.startswith("Auto-inactive: zombie order"))
                repository.listener.assert_called_once_with(1)
                repository.listener.reset_mock()
                await repository.deactivate_unidentified(1, cutoff=CUTOFF)
                repository.listener.assert_not_called()

    async def test_complete_schema_preserves_financial_fences(self):
        protections = [
            {"adapter_order_id": "native-id"}, {"filled_quantity": 1}, {"is_deleted": 1},
            {"reduce_only": 1}, {"position_effect": "CLOSE"}, {"position_effect": "REDUCE"},
            {"raw_payload": '{"metadata":{"cryptoStrategyMarket":{}}}'},
            {"status": "Filled"}, {"created_at": "2026-11-16 12:02:00"},
        ]
        for fields in protections:
            with self.subTest(fields=fields):
                repository = self.repository()
                repository.insert(**fields)
                before = vars(await repository.get_by_id(1))
                actual = await repository.deactivate_unidentified(1, cutoff=CUTOFF)
                self.assertEqual(vars(actual), before)
                repository.listener.assert_not_called()

    async def test_native_identity_or_fill_racing_update_wins(self):
        for fields in ({"adapter_order_id": "racing-native-id"}, {"filled_quantity": 1}):
            with self.subTest(fields=fields):
                repository = self.repository()
                repository.insert()
                def race():
                    for name, value in fields.items():
                        repository.connection.execute("UPDATE orders SET " + name + " = ? WHERE id = 1", (value,))
                    repository.connection.commit()
                repository.before_update = race
                actual = await repository.deactivate_unidentified(1, cutoff=CUTOFF)
                self.assertEqual(actual.status, "Submitted")
                for name, value in fields.items():
                    self.assertEqual(getattr(actual, name), value)
                repository.listener.assert_not_called()


ServiceMethods, _ = methods(
    "src/orders/service.py", "OrderExecutionService",
    {"_maybe_publish_status", "_maybe_publish_fill", "_flush_order_updates_loop"},
)


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    def service(self, ui_events):
        service = ServiceMethods()
        service._publish_spec_daily_metrics = AsyncMock()
        service._has_publishable_status_change = Mock(return_value=True)
        service._change_signals = None
        service._publisher = SimpleNamespace(publish=AsyncMock())
        service._settings = SimpleNamespace(
            enable_status_events=ui_events, enable_fill_events=ui_events,
            redis_status_channel="orders.status", redis_fill_channel="orders.fill",
        )
        service._serialise_record = Mock(return_value={})
        service._channel = lambda value: value
        service._publish_broker_rejection_alert = AsyncMock()
        service._publish_spec_daily_metrics = AsyncMock()
        service._assessment_gate = object()
        return service

    def record(self):
        return SimpleNamespace(
            id=1, command_id="offline-command", metrics_owner_id=None,
            execution_target_id=None, adapter_order_id="offline-native",
            symbol="OFFLINE", side=SimpleNamespace(value="BUY"), reduce_only=False,
            position_effect=None, filled_quantity=1, avg_fill_price=10, fill_price=10,
            status=SimpleNamespace(value="Filled"),
        )

    async def test_status_never_assesses_fill_and_fill_uses_actual_delta(self):
        for ui_events in (False, True):
            with self.subTest(ui_events=ui_events):
                service = self.service(ui_events)
                record = self.record()
                now = datetime.now(timezone.utc)
                module = ModuleType("offline_orders.copilot_assessment")
                module.post_event = AsyncMock()
                with patch.dict(sys.modules, {"offline_orders.copilot_assessment": module}):
                    await service._maybe_publish_status(record, now, True, None)
                    module.post_event.assert_not_awaited()
                    await service._maybe_publish_fill(record, now, .5, None)
                    module.post_event.assert_awaited_once_with(
                        service._assessment_gate, record, "FILL",
                        event_time=now.isoformat(), fill_delta=.5,
                    )
                self.assertEqual(service._publisher.publish.await_count, 2 if ui_events else 0)

    async def test_flush_loop_survives_two_status_callbacks_without_fill(self):
        service = self.service(False)
        record = self.record()
        service._flush_event = asyncio.Event()
        completed = asyncio.Event()
        calls = 0

        async def flush():
            nonlocal calls
            await service._maybe_publish_status(record, datetime.now(timezone.utc), True, None)
            calls += 1
            completed.set()

        service._flush_order_updates = flush
        module = ModuleType("offline_orders.copilot_assessment")
        module.post_event = AsyncMock()
        with patch.dict(sys.modules, {"offline_orders.copilot_assessment": module}):
            task = asyncio.create_task(service._flush_order_updates_loop())
            try:
                for _ in range(2):
                    completed.clear()
                    service._flush_event.set()
                    await asyncio.wait_for(completed.wait(), timeout=1)
                    self.assertFalse(task.done())
                self.assertEqual(calls, 2)
                module.post_event.assert_not_awaited()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
