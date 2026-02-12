from pathlib import Path

import httpx
import pytest

from src.strategy import screener_ai as screener_ai_module


def test_build_upstream_headers_adds_browser_user_agent_and_bearer_token() -> None:
    headers = screener_ai_module._build_upstream_headers(token="secret-token")

    assert headers["Accept"] == "application/x-ndjson"
    assert headers["Content-Type"] == "application/json"
    assert "Mozilla/5.0" in headers["User-Agent"]
    assert headers["Authorization"] == "Bearer secret-token"


def test_build_upstream_headers_keeps_explicit_auth_scheme() -> None:
    headers = screener_ai_module._build_upstream_headers(token="Token abc123")

    assert headers["Authorization"] == "Token abc123"


def test_build_status_error_message_for_cloudflare_challenge() -> None:
    request = httpx.Request("POST", "https://ai.broyustudio.com/chat")
    response = httpx.Response(
        403,
        request=request,
        headers={
            "content-type": "text/html; charset=UTF-8",
            "cf-mitigated": "challenge",
        },
        text="<!DOCTYPE html><html><body>Just a moment...</body></html>",
    )
    error = httpx.HTTPStatusError("403 Forbidden", request=request, response=response)

    message = screener_ai_module._build_status_error_message(error)

    assert "AI upstream request failed (403)" in message
    assert "Cloudflare challenge" in message


@pytest.mark.asyncio
async def test_stream_chat_completion_sends_user_agent_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _FakeStreamResponse:
        def __init__(self, request: httpx.Request) -> None:
            self.request = request
            self.status_code = 200

        def raise_for_status(self) -> None:
            return None

        async def aiter_lines(self):
            yield '{"content":"ok"}'

    class _FakeStreamContext:
        def __init__(self, response: _FakeStreamResponse) -> None:
            self._response = response

        async def __aenter__(self) -> _FakeStreamResponse:
            return self._response

        async def __aexit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001, ANN201
            return False

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            pass

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001, ANN201
            return False

        def stream(self, method: str, url: str, **kwargs):
            headers = kwargs.get("headers") or {}
            json_payload = kwargs.get("json")
            request = httpx.Request(method, url, headers=headers, json=json_payload)
            captured["request"] = request
            return _FakeStreamContext(_FakeStreamResponse(request))

    monkeypatch.setattr(screener_ai_module.httpx, "AsyncClient", _FakeAsyncClient)

    chunks: list[str] = []
    async for chunk in screener_ai_module._stream_chat_completion(
        url="https://ai.broyustudio.com",
        token="secret-token",
        timeout_seconds=30,
        request_payload={"messages": [{"role": "user", "content": "ping"}], "stream": True},
    ):
        chunks.append(chunk)

    assert chunks == ["ok"]
    request = captured["request"]
    assert isinstance(request, httpx.Request)
    assert request.headers.get("User-Agent", "").startswith("Mozilla/5.0")
    assert request.headers.get("Authorization") == "Bearer secret-token"


def test_extract_filter_definitions_supports_key_based_entries() -> None:
    metadata_payload = {
        "source": "fallback",
        "metadata": {
            "filterDefinitions": [
                {
                    "key": "priceAbove",
                    "label": "Price Above",
                    "type": "double",
                    "description": "Require minimum price",
                    "min": 0,
                    "max": 100000,
                    "step": 0.01,
                }
            ]
        },
    }

    filters = screener_ai_module._extract_filter_definitions(metadata_payload)

    assert len(filters) == 1
    assert filters[0]["name"] == "priceAbove"
    assert filters[0]["label"] == "Price Above"
    assert filters[0]["type"] == "double"


def test_build_ib_filter_guide_is_not_empty_for_key_based_filters() -> None:
    filters = screener_ai_module._extract_filter_definitions(
        {
            "filterDefinitions": [
                {
                    "key": "volumeAbove",
                    "label": "Volume Above",
                    "type": "integer",
                }
            ]
        }
    )

    guide = screener_ai_module._build_ib_filter_guide(filters)

    assert "volumeAbove" in guide
    assert "label=Volume Above" in guide


def test_build_prompt_filter_section_omits_unreliable_fallback_metadata() -> None:
    rule, section = screener_ai_module._build_prompt_filter_section(
        filter_definitions=[
            {
                "name": "priceAbove",
                "label": "Price Above",
                "type": "double",
            }
        ],
        metadata_source="fallback",
        attach_filter_list_file=False,
    )

    assert "fallback" in rule
    assert section == ""


def test_build_prompt_filter_section_includes_guide_for_reliable_metadata() -> None:
    rule, section = screener_ai_module._build_prompt_filter_section(
        filter_definitions=[
            {
                "name": "priceAbove",
                "label": "Price Above",
                "type": "double",
            }
        ],
        metadata_source="market_data_service",
        attach_filter_list_file=False,
    )

    assert "优先使用下方字段清单" in rule
    assert "IB 字段清单" in section
    assert "priceAbove" in section


def test_build_prompt_filter_section_uses_attachment_mode_when_enabled() -> None:
    rule, section = screener_ai_module._build_prompt_filter_section(
        filter_definitions=[
            {
                "name": "priceAbove",
                "label": "Price Above",
                "type": "double",
            }
        ],
        metadata_source="market_data_service",
        attach_filter_list_file=True,
    )

    assert "作为附件提供" in rule
    assert section == ""


def test_build_filter_definitions_attachment_skips_fallback_source() -> None:
    attachment = screener_ai_module._build_filter_definitions_attachment(
        filter_definitions=[
            {"name": "priceAbove", "label": "Price Above", "type": "double"}
        ],
        metadata_source="fallback",
    )
    assert attachment is None


def test_build_filter_definitions_attachment_returns_json_payload() -> None:
    attachment = screener_ai_module._build_filter_definitions_attachment(
        filter_definitions=[
            {
                "name": "priceAbove",
                "label": "Price Above",
                "type": "double",
                "description": "Require minimum price",
            }
        ],
        metadata_source="market_data_service",
    )
    assert isinstance(attachment, dict)
    assert attachment["name"] == "ib_filter_definitions.json"
    payload = screener_ai_module._safe_parse_json(attachment["content"])
    assert isinstance(payload, dict)
    assert isinstance(payload.get("filterDefinitions"), list)
    assert payload["filterDefinitions"][0]["name"] == "priceAbove"


def test_build_chat_request_payload_includes_file_data_message() -> None:
    payload = screener_ai_module._build_chat_request_payload(
        prompt="ping",
        images=[],
        model="gpt-4o",
        is_new_session=True,
        filter_list_attachment={
            "name": "ib_filter_definitions.json",
            "mime_type": "application/json",
            "content": '{"filterDefinitions":[]}',
        },
    )
    messages = payload.get("messages")
    assert isinstance(messages, list)
    file_messages = [
        message
        for message in messages
        if isinstance(message, dict) and isinstance(message.get("file_data"), dict)
    ]
    assert file_messages
    assert file_messages[0]["file_data"]["name"] == "ib_filter_definitions.json"


def test_config_from_payload_parses_attach_filter_list_file_alias() -> None:
    config = screener_ai_module.ScreenerAiConfig.from_payload(
        {
            "url": "https://example.test/chat",
            "attachFilterListFile": "true",
        }
    )
    assert config.attach_filter_list_file is True


def test_normalize_conditions_keeps_filters_with_key_based_definitions() -> None:
    definitions = screener_ai_module._extract_filter_definitions(
        {
            "filterDefinitions": [
                {
                    "key": "priceAbove",
                    "label": "Price Above",
                    "type": "double",
                }
            ]
        }
    )
    payload = {
        "instrument": "STK",
        "location_code": "STK.US.MAJOR",
        "scan_code": "HOT_BY_VOLUME",
        "number_of_rows": 10,
        "filters": [{"field": "priceAbove", "value": 1}],
    }

    conditions = screener_ai_module._normalize_conditions(payload, definitions)

    assert conditions["filters"] == [{"field": "priceAbove", "value": 1}]


def test_normalize_conditions_supports_top_level_filter_fields() -> None:
    definitions = screener_ai_module._extract_filter_definitions(
        {
            "filterDefinitions": [
                {"key": "priceAbove", "label": "Price Above", "type": "double"},
                {"key": "volumeAbove", "label": "Volume Above", "type": "integer"},
            ]
        }
    )
    payload = {
        "instrument": "STK",
        "location_code": "STK.US.MAJOR",
        "scan_code": "HOT_BY_VOLUME",
        "number_of_rows": 10,
        "priceAbove": 1,
        "volumeAbove": 500000,
    }

    conditions = screener_ai_module._normalize_conditions(payload, definitions)

    assert conditions["filters"] == [
        {"field": "priceAbove", "value": 1},
        {"field": "volumeAbove", "value": 500000},
    ]


@pytest.mark.asyncio
async def test_config_store_initialize_prefers_database_over_file(tmp_path: Path) -> None:
    class _Repo:
        async def load(self):
            return (
                screener_ai_module.ScreenerAiConfig(
                    url="https://db.example/chat",
                    token="db-token",
                    model="gpt-4.1",
                    timeout_seconds=180,
                    is_new_session=False,
                ),
                "2026-02-12T06:00:00+00:00",
            )

        async def save(self, config):  # noqa: ANN001
            raise AssertionError("save should not be called when DB already has config")

    path = tmp_path / "screener_ai_config.json"
    path.write_text(
        '{"config":{"url":"https://file.example/chat","token":"file-token","model":"gpt-4","timeout_seconds":120,"is_new_session":true}}',
        encoding="utf-8",
    )
    store = screener_ai_module.ScreenerAiConfigStore(path, repository=_Repo())

    await store.initialize()

    config = store.get_config()
    assert config.url == "https://db.example/chat"
    assert config.token == "db-token"
    assert store.updated_at == "2026-02-12T06:00:00+00:00"


@pytest.mark.asyncio
async def test_config_store_initialize_migrates_file_to_database(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    class _Repo:
        async def load(self):
            return None

        async def save(self, config):  # noqa: ANN001
            captured["config"] = config
            return "2026-02-12T06:10:00+00:00"

    path = tmp_path / "screener_ai_config.json"
    path.write_text(
        '{"config":{"url":"https://file.example/chat","token":"file-token","model":"gpt-4","timeout_seconds":90,"is_new_session":true}}',
        encoding="utf-8",
    )
    store = screener_ai_module.ScreenerAiConfigStore(path, repository=_Repo())

    await store.initialize()

    migrated = captured.get("config")
    assert isinstance(migrated, screener_ai_module.ScreenerAiConfig)
    assert migrated.url == "https://file.example/chat"
    assert migrated.token == "file-token"
    assert store.updated_at == "2026-02-12T06:10:00+00:00"


@pytest.mark.asyncio
async def test_config_store_save_uses_database_when_available(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    class _Repo:
        async def load(self):
            return None

        async def save(self, config):  # noqa: ANN001
            captured["config"] = config
            return "2026-02-12T06:20:00+00:00"

    path = tmp_path / "screener_ai_config.json"
    store = screener_ai_module.ScreenerAiConfigStore(path, repository=_Repo())

    saved, updated_at = await store.save_config(
        screener_ai_module.ScreenerAiConfig(
            url="https://db.example/chat",
            token="db-token",
            model="gpt-4o",
            timeout_seconds=60,
            is_new_session=True,
        )
    )

    assert isinstance(captured.get("config"), screener_ai_module.ScreenerAiConfig)
    assert saved.url == "https://db.example/chat"
    assert updated_at == "2026-02-12T06:20:00+00:00"
    assert not path.exists()


@pytest.mark.asyncio
async def test_stream_generate_includes_filters_for_key_based_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_store = screener_ai_module.ScreenerAiConfigStore(tmp_path / "screener_ai_config.json")
    await config_store.save_config(
        screener_ai_module.ScreenerAiConfig(
            url="https://example.test/chat",
            token="",
            model="gpt-4",
            timeout_seconds=120,
            is_new_session=True,
        )
    )
    log_store = screener_ai_module.ScreenerAiLogStore(tmp_path / "screener_ai.log")

    async def metadata_provider() -> dict[str, object]:
        return {
            "source": "fallback",
            "filterDefinitions": [
                {
                    "key": "priceAbove",
                    "label": "Price Above",
                    "type": "double",
                }
            ],
        }

    captured: dict[str, object] = {}

    async def fake_stream_chat_completion(
        *,
        url: str,
        token: str,
        timeout_seconds: int,
        request_payload: dict[str, object],
    ):
        captured["url"] = url
        captured["request_payload"] = request_payload
        _ = token, timeout_seconds
        yield (
            '{"instrument":"STK","location_code":"STK.US.MAJOR","scan_code":"HOT_BY_VOLUME",'
            '"number_of_rows":10,"filters":[{"field":"priceAbove","value":1}]}'
        )

    monkeypatch.setattr(
        screener_ai_module,
        "_stream_chat_completion",
        fake_stream_chat_completion,
    )

    service = screener_ai_module.ScreenerAiGenerationService(
        config_store=config_store,
        log_store=log_store,
        metadata_provider=metadata_provider,
    )

    events = [
        event
        async for event in service.stream_generate(
            user_input="在美股中筛选成交量前10且价格超过1美元",
            images=[],
            current_profile=None,
        )
    ]
    result_event = next(event for event in events if event.get("type") == "result")
    conditions = result_event.get("conditions")

    assert isinstance(conditions, dict)
    assert conditions.get("filters") == [{"field": "priceAbove", "value": 1}]

    request_payload = captured.get("request_payload")
    assert isinstance(request_payload, dict)
    messages = request_payload.get("messages")
    assert isinstance(messages, list) and messages
    prompt = messages[-1]["content"]
    assert isinstance(prompt, str)
    assert "fallback 或获取失败" in prompt
    assert "IB 字段清单（共" not in prompt


@pytest.mark.asyncio
async def test_stream_generate_includes_filter_list_file_attachment_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_store = screener_ai_module.ScreenerAiConfigStore(tmp_path / "screener_ai_config.json")
    await config_store.save_config(
        screener_ai_module.ScreenerAiConfig(
            url="https://example.test/chat",
            token="",
            model="gpt-4",
            timeout_seconds=120,
            is_new_session=True,
            attach_filter_list_file=True,
        )
    )
    log_store = screener_ai_module.ScreenerAiLogStore(tmp_path / "screener_ai.log")

    async def metadata_provider() -> dict[str, object]:
        return {
            "source": "market_data_service",
            "filterDefinitions": [
                {
                    "key": "priceAbove",
                    "label": "Price Above",
                    "type": "double",
                }
            ],
        }

    captured: dict[str, object] = {}

    async def fake_stream_chat_completion(
        *,
        url: str,
        token: str,
        timeout_seconds: int,
        request_payload: dict[str, object],
    ):
        captured["request_payload"] = request_payload
        _ = url, token, timeout_seconds
        yield (
            '{"instrument":"STK","location_code":"STK.US.MAJOR","scan_code":"HOT_BY_VOLUME",'
            '"number_of_rows":10,"filters":[{"field":"priceAbove","value":1}]}'
        )

    monkeypatch.setattr(
        screener_ai_module,
        "_stream_chat_completion",
        fake_stream_chat_completion,
    )

    service = screener_ai_module.ScreenerAiGenerationService(
        config_store=config_store,
        log_store=log_store,
        metadata_provider=metadata_provider,
    )

    _ = [
        event
        async for event in service.stream_generate(
            user_input="在美股中筛选成交量前10且价格超过1美元",
            images=[],
            current_profile=None,
        )
    ]

    request_payload = captured.get("request_payload")
    assert isinstance(request_payload, dict)
    messages = request_payload.get("messages")
    assert isinstance(messages, list) and messages
    file_message = next(
        (
            message
            for message in messages
            if isinstance(message, dict) and isinstance(message.get("file_data"), dict)
        ),
        None,
    )
    assert isinstance(file_message, dict)
    prompt = messages[-1]["content"]
    assert isinstance(prompt, str)
    assert "作为附件提供" in prompt
