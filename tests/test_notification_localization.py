from src.server.notifications import Notification


def test_legacy_market_data_notification_gets_english_content() -> None:
    notification = Notification(
        title="市场数据恢复通知",
        message="market-data 自动恢复已升级为market-data 服务重启。原因：行情流持续无最新数据。",
        category="system",
        metadata={
            "service": "market_data",
            "action": "service_restart",
            "reason": "persistent_stream_stale",
            "symbol": "MNQ",
            "stream": "bars",
        },
    )

    localized = notification.to_dict()["metadata"]["localized_content"]

    assert localized["en"]["title"] == "Market Data Recovery Notification"
    assert "Symbol: MNQ" in localized["en"]["message"]
    assert "Stream: bars" in localized["en"]["message"]


def test_explicit_localized_content_is_preserved() -> None:
    content = {
        "zh": {"title": "中文", "message": "中文正文"},
        "en": {"title": "English", "message": "English body"},
    }
    notification = Notification(
        title="中文",
        message="中文正文",
        metadata={"localized_content": content},
    )

    assert notification.to_dict()["metadata"]["localized_content"] == content
