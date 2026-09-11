from src.server.notification_localization import build_global_halt_localized_content
from src.server.notifications import Notification


def test_global_halt_notification_content_is_bilingual() -> None:
    localized = build_global_halt_localized_content(
        symbol="MNQ",
        metrics={
            "event": "GLOBAL_TRADING_HALTED",
            "scope": "daily",
            "until": "2026-09-14T04:00:00+00:00",
            "remaining_duration": "2天14小时",
            "trigger_loss_streak_days": 1,
            "loss_streak_days": 2,
            "consecutive_loss_days_threshold": 2,
        },
    )

    assert localized["en"]["title"] == "Risk Alert · daily"
    assert "Consecutive losing days 2.00 ≥ threshold 2.00" in localized["en"]["message"]
    assert not any("当" <= character <= "龥" for character in localized["en"]["message"])
    assert "连续亏损天数 2.00 ≥ 阈值 2.00" in localized["zh"]["message"]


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
