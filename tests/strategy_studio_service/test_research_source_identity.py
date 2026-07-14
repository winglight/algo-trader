import pytest

from src.strategy_studio_service.research_service import StudioResearchService


@pytest.mark.parametrize(
    ("source_type", "url", "expected"),
    [
        ("youtube", "https://youtu.be/AbCd123?t=20", "youtube:abcd123"),
        ("youtube", "https://www.youtube.com/watch?v=AbCd123&feature=share", "youtube:abcd123"),
        ("github", "https://github.com/OpenAI/Example.git/issues/5", "github:openai/example"),
        ("tradingview", "https://www.tradingview.com/script/AbC123-My-Indicator/?utm_source=x", "tradingview:abc123"),
        ("tradingview", "https://www.tradingview.com/v/AbC123/", "tradingview:abc123"),
        ("reddit", "https://www.reddit.com/r/algotrading/comments/AbC123/a_post/?utm_source=x", "reddit:abc123"),
        ("reddit", "https://redd.it/AbC123", "reddit:abc123"),
    ],
)
def test_source_identity_key_uses_platform_native_identifier(
    source_type: str,
    url: str,
    expected: str,
) -> None:
    assert StudioResearchService._source_identity_key(source_type, url) == expected
