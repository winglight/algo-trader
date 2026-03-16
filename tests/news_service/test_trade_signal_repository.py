from __future__ import annotations

from src.news_service.trade_signal_repository import _needs_longtext_upgrade


def test_needs_longtext_upgrade_for_varchar_column() -> None:
    assert _needs_longtext_upgrade("varchar(191)")


def test_needs_longtext_upgrade_skips_text_types() -> None:
    assert not _needs_longtext_upgrade("text")
    assert not _needs_longtext_upgrade("longtext")
