from __future__ import annotations

from queue_manager.queue import TaskQueue
from queue_manager.settings import QueueSettings

from server.market_data import BackfillManager, MarketDataCatalog


def test_backfill_manager_has_queue_flag(tmp_path) -> None:
    catalog = MarketDataCatalog(base_path=tmp_path)
    queue = TaskQueue(QueueSettings(name="backfill-test"))

    manager_with_queue = BackfillManager(queue, catalog=catalog)
    assert manager_with_queue.has_queue is True

    manager_without_queue = BackfillManager(None, catalog=catalog)
    assert manager_without_queue.has_queue is False
