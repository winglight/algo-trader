import pytest
from unittest.mock import AsyncMock

from src.broker_runner.trade_update_journal import record_and_publish_trade_update, unsolicited_trade_update


@pytest.mark.asyncio
async def test_callback_is_published_after_commit_and_original_payload_is_preserved():
    payload = {"adapter_id":"ibkr_paper", "adapter_order_ref":"51", "last_fill_price":2.75,
               "message":{"source":"execDetailsEvent", "req_id":-1}}
    order = []
    journal = AsyncMock()

    async def commit(raw):
        assert raw is payload
        order.append("commit")
        return 41

    async def publish(topic, update):
        assert topic == "trade_updates"
        assert update == {**payload, "message": {**payload["message"], "runner_callback_sequence": 41}}
        order.append("publish")

    journal.append.side_effect = commit
    await record_and_publish_trade_update(payload, journal, publish)
    assert order == ["commit", "publish"]


@pytest.mark.asyncio
async def test_journal_failure_cannot_publish_an_unretained_callback():
    journal, publish = AsyncMock(), AsyncMock()
    journal.append.side_effect = OSError("journal unavailable")
    with pytest.raises(OSError):
        await record_and_publish_trade_update({"adapter_id":"adapter"}, journal, publish)
    publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_query_result_does_not_reach_the_live_feed():
    journal, publish = AsyncMock(), AsyncMock()
    await record_and_publish_trade_update({"message": {"source": "poll.open_orders"}}, journal, publish)
    journal.append.assert_not_awaited()
    publish.assert_not_awaited()


@pytest.mark.parametrize("source,request_id,expected", [
    ("orderStatusEvent", None, True),
    ("execDetailsEvent", -1, True),
    ("execDetailsEvent", 10, False),
    ("commissionReportEvent", "10", False),
    ("poll.open_orders", None, False),
    ("poll.completed_orders", None, False),
])
def test_only_unsolicited_updates_are_stored(source, request_id, expected):
    payload = {"message":{"source":source, "req_id":request_id}}
    assert unsolicited_trade_update(payload) == expected
