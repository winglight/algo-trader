"""Dependency container for the news sentiment service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Mapping, MutableMapping, MutableSequence, Optional, Sequence
from uuid import uuid4
import re
import json
import logging

from fastapi import Depends, Request

from pathlib import Path

from .background.ingestor import NewsIngestor
from .background.publisher import InMemorySignalBackend, SignalPublisher
from .config import NewsServiceSettings, load_settings
from .inference.cache import PredictionCache
from .inference.predictor import SentimentPredictor
from .market_data import MarketDataClient
from .news_llm_runs import NewsLlmRunStore, resolve_news_llm_runs_path
from .news_config import (
    NewsBusinessConfigStore,
    build_sources_from_business_config,
    resolve_news_business_config_path,
)
from src.llm import (
    LlmLogStore,
    LlmPromptTemplate,
    LlmPromptTemplateRepository,
    LlmPromptTemplateStore,
    LlmProviderConfigRepository,
    LlmProviderConfigStore,
    LlmService,
    default_prompt_templates,
    resolve_llm_log_path,
    resolve_llm_prompt_templates_path,
    resolve_llm_provider_config_path,
)
from .news_llm import (
    NEWS_LLM_MODULE,
    NEWS_LLM_SENTIMENT_GROUP,
    NEWS_LLM_TRADE_GROUP,
    NewsLlmConfigStore,
    NewsLlmPayloadBuilder,
)
from .schemas import ModelMetadata, NewsItem
from .sources import NewsSourceRegistry
from .trade_signal_repository import NewsTradeSignalRepository
from .time_utils import NEWS_STORAGE_TIMEZONE, to_utc

_NEWS_SENTIMENT_TEMPLATE_ID = "news-sentiment-default"
_NEWS_TRADE_TEMPLATE_ID = "news-llm-trade-default"
LOGGER = logging.getLogger(__name__)
_LLM_PROVIDER_CONFIG_REPOSITORY: LlmProviderConfigRepository | None = None
_LLM_PROMPT_TEMPLATE_REPOSITORY: LlmPromptTemplateRepository | None = None


class InMemoryNewsRepository:
    """In-memory repository used for development and unit tests."""

    def __init__(
        self,
        default_model_version: str,
        *,
        storage_path: Path | None = None,
        retention_days: int = 7,
    ) -> None:
        self._news: MutableSequence[NewsItem] = []
        self._models: MutableMapping[str, ModelMetadata] = {}
        self._training_jobs: MutableMapping[str, Mapping[str, object]] = {}
        self._default_model_version: str = default_model_version
        self._active_model_version: str = default_model_version
        self._storage_path = storage_path
        self._retention_days = max(1, int(retention_days))
        if self._storage_path is not None:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            self._load_news()

        self.register_model_version(
            default_model_version,
            description="Initial placeholder sentiment model",
            metrics={"accuracy": 0.0},
        )

    def add_news_items(self, items: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
        existing_index = {item.id: index for index, item in enumerate(self._news)}
        existing_fingerprint = {
            _news_item_fingerprint(item): index
            for index, item in enumerate(self._news)
        }
        inserted: list[NewsItem] = []
        for payload in items:
            item = NewsItem(**payload)
            item = item.model_copy(
                update={
                    "published_at": to_utc(
                        item.published_at,
                        assume_tz=NEWS_STORAGE_TIMEZONE,
                    )
                }
            )
            index = existing_index.get(item.id)
            if index is not None:
                self._news[index] = item
                existing_fingerprint[_news_item_fingerprint(item)] = index
                continue
            fingerprint = _news_item_fingerprint(item)
            dedupe_index = existing_fingerprint.get(fingerprint)
            if dedupe_index is not None:
                self._news[dedupe_index] = item
                existing_index[item.id] = dedupe_index
                existing_fingerprint[fingerprint] = dedupe_index
                continue
            self._news.insert(0, item)
            inserted.append(item)
            existing_index = {entry.id: offset for offset, entry in enumerate(self._news)}
            existing_fingerprint = {
                _news_item_fingerprint(entry): offset
                for offset, entry in enumerate(self._news)
            }
        self._prune_stale_news()
        self._persist_news()
        return [item.model_dump(mode="json") for item in inserted]

    def list_news(
        self,
        *,
        symbol: Optional[str],
        limit: int,
        source: Optional[str] = None,
        offset: int = 0,
        sort_by: str = "published_at",
        sort_order: str = "desc",
    ) -> Sequence[NewsItem]:
        self._prune_stale_news()
        if symbol:
            requested = symbol.strip().upper()
            filtered = [
                item
                for item in self._news
                if _news_item_matches_symbol(item, requested)
            ]
        else:
            filtered = list(self._news)
        if source:
            requested_source = source.strip().lower()
            filtered = [
                item for item in filtered if requested_source in str(item.source or "").strip().lower()
            ]
        reverse = str(sort_order or "desc").strip().lower() != "asc"
        normalized_sort_by = str(sort_by or "published_at").strip().lower()
        if normalized_sort_by == "title":
            filtered.sort(key=lambda item: (item.title or "").strip().lower(), reverse=reverse)
        else:
            filtered.sort(key=lambda item: item.published_at, reverse=reverse)
        filtered = _dedupe_news_items(filtered)
        start = max(0, int(offset))
        end = start + max(1, int(limit))
        return filtered[start:end]

    def count_news(self, *, symbol: Optional[str], source: Optional[str] = None) -> int:
        self._prune_stale_news()
        return len(self.list_news(symbol=symbol, source=source, limit=max(len(self._news), 1), offset=0))

    def iter_news(self) -> Sequence[NewsItem]:
        """Return all stored news items in insertion order."""

        return tuple(self._news)

    def create_training_job(self, payload: Mapping[str, object]) -> str:
        job_id = str(uuid4())
        self._training_jobs[job_id] = dict(payload)
        return job_id

    def get_training_job(self, job_id: str) -> Optional[Mapping[str, object]]:
        return self._training_jobs.get(job_id)

    def register_model_version(
        self,
        version: str,
        *,
        description: Optional[str] = None,
        metrics: Optional[Mapping[str, float]] = None,
    ) -> None:
        metadata = ModelMetadata(
            version=version,
            description=description,
            metrics=metrics or {},
            registered_at=datetime.now(UTC),
        )
        self._models[version] = metadata
        if version == self._default_model_version:
            self._active_model_version = version

    def get_model(self, version: str) -> Optional[ModelMetadata]:
        return self._models.get(version)

    def get_latest_model(self) -> ModelMetadata:
        if not self._models:
            raise LookupError("no models registered")
        last_version = next(reversed(self._models))
        return self._models[last_version]

    def get_active_model(self) -> ModelMetadata:
        model = self._models.get(self._active_model_version)
        if model is None:
            raise LookupError("active model version not available")
        return model

    def activate_model(self, version: str) -> ModelMetadata:
        model = self.get_model(version)
        if model is None:
            raise KeyError(f"model version {version} not found")
        self._active_model_version = version
        return model

    def clear(self) -> None:
        self._news.clear()
        self._training_jobs.clear()
        self._active_model_version = self._default_model_version
        self._persist_news()

    def iter_training_jobs(self) -> Sequence[Mapping[str, object]]:
        """Return a snapshot of pending training jobs."""

        return tuple(self._training_jobs.values())

    def _load_news(self) -> None:
        if self._storage_path is None or not self._storage_path.exists():
            return
        try:
            payload = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.exception("Failed to load news repository cache: %s", self._storage_path)
            return
        items = payload.get("items") if isinstance(payload, Mapping) else None
        if not isinstance(items, list):
            return
        restored: list[NewsItem] = []
        for entry in items:
            if not isinstance(entry, Mapping):
                continue
            try:
                restored.append(NewsItem.model_validate(entry))
            except Exception:
                continue
        self._news = restored
        self._prune_stale_news()

    def _persist_news(self) -> None:
        if self._storage_path is None:
            return
        payload = {"items": [item.model_dump(mode="json") for item in self._news]}
        try:
            self._storage_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            LOGGER.exception("Failed to persist news repository cache: %s", self._storage_path)

    def _prune_stale_news(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(days=self._retention_days)
        retained: list[NewsItem] = []
        for item in self._news:
            published = to_utc(item.published_at, assume_tz=NEWS_STORAGE_TIMEZONE)
            if published >= cutoff:
                retained.append(item)
        if len(retained) != len(self._news):
            self._news = retained


@dataclass(frozen=True)
class _Container:
    settings: NewsServiceSettings
    repository: InMemoryNewsRepository
    ingestor: NewsIngestor
    publisher: SignalPublisher
    backend: InMemorySignalBackend
    predictor: SentimentPredictor
    cache: PredictionCache
    llm_config_store: NewsLlmConfigStore
    market_data_client: MarketDataClient | None
    llm_payload_builder: NewsLlmPayloadBuilder
    llm_provider_config_store: LlmProviderConfigStore
    llm_prompt_template_store: LlmPromptTemplateStore
    llm_log_store: LlmLogStore
    llm_service: LlmService
    source_registry: NewsSourceRegistry
    news_config_store: NewsBusinessConfigStore


_SYMBOL_ROOT_PATTERN = re.compile(r"^[A-Z]+")
_FUTURES_SYMBOL_PATTERN = re.compile(r"^([A-Z]+?)([FGHJKMNQUVXZ])?(\d{1,4})$")


def _symbol_matches(requested: str, candidate: str) -> bool:
    if not requested or not candidate:
        return False
    normalized_candidate = str(candidate).strip().upper()
    if requested == normalized_candidate:
        return True
    requested_root = _symbol_root(requested)
    candidate_root = _symbol_root(normalized_candidate)
    if requested_root == candidate_root:
        return True
    if requested_root.startswith("M") and requested_root[1:] == candidate_root:
        return True
    if candidate_root.startswith("M") and candidate_root[1:] == requested_root:
        return True
    return False


def _symbol_root(value: str) -> str:
    normalized = value.strip().upper()
    futures_match = _FUTURES_SYMBOL_PATTERN.match(normalized)
    if futures_match:
        return futures_match.group(1)
    match = _SYMBOL_ROOT_PATTERN.match(normalized)
    if not match:
        return normalized
    return match.group(0)


def _news_item_text_matches_symbol(item: NewsItem, requested: str) -> bool:
    requested_root = _symbol_root(requested)
    if requested_root in _FUTURES_SYMBOL_ALIASES:
        candidate_tokens = _FUTURES_SYMBOL_ALIASES[requested_root]
    else:
        candidate_tokens = {requested.strip().upper(), requested_root}
        if requested_root.startswith("M"):
            candidate_tokens.add(requested_root[1:])
        else:
            candidate_tokens.add(f"M{requested_root}")
    haystack = " ".join(
        str(part or "").upper()
        for part in (item.title, item.summary, item.content)
    )
    if not haystack.strip():
        return True
    for token in candidate_tokens:
        normalized = str(token).strip().upper()
        if not normalized:
            continue
        pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(normalized)}(?![A-Z0-9])")
        if pattern.search(haystack):
            return True
    return False


def _news_item_matches_symbol(item: NewsItem, requested: str) -> bool:
    normalized_requested = str(requested or "").strip().upper()
    if not normalized_requested:
        return True
    normalized_symbols = [
        str(candidate or "").strip().upper()
        for candidate in item.symbols
        if str(candidate or "").strip()
    ]
    if any(candidate == normalized_requested for candidate in normalized_symbols):
        return True
    return any(
        _symbol_matches(normalized_requested, candidate)
        and _news_item_text_matches_symbol(item, normalized_requested)
        for candidate in normalized_symbols
    )


_FUTURES_SYMBOL_ALIASES: dict[str, set[str]] = {
    "NQ": {
        "NQ",
        "MNQ",
        "NDQ",
        "NASDAQ",
        "NASDAQ 100",
        "NASDAQ-100",
        "NASDAQ100",
        "E-MINI NASDAQ",
        "E MINI NASDAQ",
        "NASDAQ FUTURES",
        "QQQ",
        "INVESCO QQQ",
    },
    "ES": {
        "ES",
        "MES",
        "S&P 500",
        "SP 500",
        "S&P500",
        "SP500",
        "E-MINI S&P",
        "E MINI S&P",
        "S&P FUTURES",
        "SP FUTURES",
    },
    "RTY": {
        "RTY",
        "M2K",
        "RUSSELL 2000",
        "RUSSELL2000",
        "RUT",
    },
}


def _news_item_fingerprint(item: NewsItem) -> str:
    symbols = ",".join(sorted(sym.strip().upper() for sym in item.symbols if sym.strip()))
    source = str(item.source or "").strip().lower()
    title = item.title.strip().lower()
    published_at = to_utc(item.published_at, assume_tz=NEWS_STORAGE_TIMEZONE).isoformat()
    return f"{source}|{title}|{published_at}|{symbols}"


def _dedupe_news_items(items: Sequence[NewsItem]) -> list[NewsItem]:
    deduped: list[NewsItem] = []
    seen: dict[str, int] = {}
    for item in items:
        symbols = ",".join(sorted(sym.strip().upper() for sym in item.symbols if sym.strip()))
        title = item.title.strip().lower()
        published_at = to_utc(item.published_at, assume_tz=NEWS_STORAGE_TIMEZONE).isoformat()
        fingerprint = f"{title}|{published_at}|{symbols}"
        existing_index = seen.get(fingerprint)
        if existing_index is None:
            seen[fingerprint] = len(deduped)
            deduped.append(item)
            continue
        existing = deduped[existing_index]
        existing_has_content = bool(str(existing.content or "").strip())
        candidate_has_content = bool(str(item.content or "").strip())
        if candidate_has_content and not existing_has_content:
            deduped[existing_index] = item
    return deduped


@lru_cache()
def _create_container() -> _Container:
    settings = load_settings()
    backend = InMemorySignalBackend()
    cache_path = Path(settings.ingestion.cache_path)
    cache_path.mkdir(parents=True, exist_ok=True)
    news_config_store = NewsBusinessConfigStore(resolve_news_business_config_path())
    business_config = news_config_store.get_config()
    source_settings = build_sources_from_business_config(business_config) or settings.ingestion.sources
    repository = InMemoryNewsRepository(
        settings.default_model_version,
        storage_path=cache_path / "news_items.json",
        retention_days=settings.ingestion.retention_days,
    )
    ingestor = NewsIngestor(repository, settings.ingestion)
    source_registry = NewsSourceRegistry(ingestor, source_settings)
    model_root = Path(settings.model_registry_path)
    model_root.mkdir(parents=True, exist_ok=True)

    publisher = SignalPublisher(
        settings.publisher.signal_channel,
        backend,
        activation_channel=settings.inference.activation_channel,
    )
    predictor = SentimentPredictor(model_root)
    cache = PredictionCache(
        ttl_seconds=settings.inference.cache.ttl_seconds,
        max_items=settings.inference.cache.max_items,
    )
    config_path = Path(__file__).resolve().parents[2] / "data" / "news_llm_config.json"
    llm_config_store = NewsLlmConfigStore(config_path)
    news_prompts = [
        LlmPromptTemplate(
            id=entry.id,
            module=NEWS_LLM_MODULE,
            group=getattr(entry, "group", NEWS_LLM_TRADE_GROUP),
            name=entry.name,
            template=entry.template,
            description=None,
            output_schema_hint=None,
            enabled=True,
            updated_at=entry.updated_at,
        )
        for entry in llm_config_store.get_config().prompts
    ]
    news_prompts.extend(
        [
            LlmPromptTemplate(
                id=_NEWS_TRADE_TEMPLATE_ID,
                module=NEWS_LLM_MODULE,
                group=NEWS_LLM_TRADE_GROUP,
                name="News LLM Trade Default",
                template=(
                    "你是新闻交易分析引擎。请基于附件生成交易信号："
                    "news.csv（title,published_at,symbol,content）、"
                    "market_data.csv（timestamp,open,high,low,close,volume，最近开市4小时的5m数据）、"
                    "positions.csv（symbol,local_symbol,position,avg_cost）。"
                    "输出 JSON：{\"signals\":[{\"symbol\":\"{{symbol}}\",\"action\":\"buy|sell|hold\","
                    "\"confidence\":0~1,\"qty\":正数或null,\"sl\":价格或null,\"tp\":价格或null,"
                    "\"strategy\":\"reason\"}]}。如果 action=buy 或 sell，必须给出 qty/sl/tp；"
                    "如果 action=hold，则 qty/sl/tp 必须为 null。"
                ),
                description=None,
                output_schema_hint="news trade signals json",
                enabled=True,
                updated_at=datetime.now(UTC).isoformat(),
            ),
            LlmPromptTemplate(
                id=_NEWS_SENTIMENT_TEMPLATE_ID,
                module=NEWS_LLM_MODULE,
                group=NEWS_LLM_SENTIMENT_GROUP,
                name="News Sentiment Default",
                template=(
                    "你是金融新闻情绪分析器。请只基于附件 news.csv 逐条评分，不要合并新闻。"
                    "news.csv 字段：id,title,published_at,symbol,content。"
                    "请返回 JSON：{\"items\":[{\"id\":\"新闻ID\",\"sentiment\":-1到1之间小数,"
                    "\"tag\":\"推荐买入|推荐卖出|看涨|看跌|中性\",\"reason\":\"简短依据\"}]}"
                    "。必须为每条新闻返回一条 items 记录，id 必须与 news.csv 中原始 id 完全一致。"
                    "symbol={{symbol}}。"
                ),
                description=None,
                output_schema_hint="news sentiment json",
                enabled=True,
                updated_at=datetime.now(UTC).isoformat(),
            ),
        ]
    )
    market_data_client = None
    if settings.market_data.url:
        market_data_client = MarketDataClient(
            settings.market_data.url,
            timeout_seconds=settings.market_data.timeout_seconds,
        )
    source_registry.set_market_data_client(market_data_client)
    llm_payload_builder = NewsLlmPayloadBuilder(market_data_client)
    llm_provider_config_store = LlmProviderConfigStore(
        resolve_llm_provider_config_path(),
        repository=_LLM_PROVIDER_CONFIG_REPOSITORY,
    )
    llm_prompt_template_store = LlmPromptTemplateStore(
        resolve_llm_prompt_templates_path(),
        repository=_LLM_PROMPT_TEMPLATE_REPOSITORY,
        defaults=[*default_prompt_templates(), *news_prompts],
    )
    existing_templates = llm_prompt_template_store.list_templates()
    normalized_existing_templates: list[LlmPromptTemplate] = []
    templates_changed = False
    for template in existing_templates:
        normalized_template = template
        if (
            template.module == NEWS_LLM_MODULE
            and template.id == _NEWS_TRADE_TEMPLATE_ID
            and (template.group or "default").strip().lower() != NEWS_LLM_TRADE_GROUP
        ):
            normalized_template = LlmPromptTemplate(
                id=template.id,
                module=template.module,
                group=NEWS_LLM_TRADE_GROUP,
                name=template.name,
                template=template.template,
                description=template.description,
                output_schema_hint=template.output_schema_hint,
                enabled=template.enabled,
                updated_at=template.updated_at,
            )
            templates_changed = True
        normalized_existing_templates.append(normalized_template)
    existing_templates = normalized_existing_templates
    existing_prompt_keys = {(template.module, template.id) for template in existing_templates}
    pending_news_prompts = [
        item for item in news_prompts if (item.module, item.id) not in existing_prompt_keys
    ]
    if pending_news_prompts or templates_changed:
        llm_prompt_template_store._templates = [*existing_templates, *pending_news_prompts]
        llm_prompt_template_store._persist_file()
    llm_log_store = LlmLogStore(resolve_llm_log_path())
    llm_service = LlmService(
        config_store=llm_provider_config_store,
        template_store=llm_prompt_template_store,
        log_store=llm_log_store,
    )
    return _Container(
        settings=settings,
        repository=repository,
        ingestor=ingestor,
        publisher=publisher,
        backend=backend,
        predictor=predictor,
        cache=cache,
        llm_config_store=llm_config_store,
        market_data_client=market_data_client,
        llm_payload_builder=llm_payload_builder,
        llm_provider_config_store=llm_provider_config_store,
        llm_prompt_template_store=llm_prompt_template_store,
        llm_log_store=llm_log_store,
        llm_service=llm_service,
        source_registry=source_registry,
        news_config_store=news_config_store,
    )


def reset_container_for_tests() -> None:
    """Reset the cached container to guarantee test isolation."""

    try:
        settings = load_settings()
        cache_file = Path(settings.ingestion.cache_path) / "news_items.json"
        if cache_file.exists():
            cache_file.unlink()
    except Exception:
        pass
    _create_container.cache_clear()


def configure_llm_store_repositories(session_factory) -> None:
    global _LLM_PROVIDER_CONFIG_REPOSITORY, _LLM_PROMPT_TEMPLATE_REPOSITORY

    if session_factory is None:
        _LLM_PROVIDER_CONFIG_REPOSITORY = None
        _LLM_PROMPT_TEMPLATE_REPOSITORY = None
    else:
        _LLM_PROVIDER_CONFIG_REPOSITORY = LlmProviderConfigRepository(session_factory)
        _LLM_PROMPT_TEMPLATE_REPOSITORY = LlmPromptTemplateRepository(session_factory)
    _create_container.cache_clear()


async def initialize_llm_store_state() -> None:
    container = _create_container()
    await container.llm_provider_config_store.initialize()
    await container.llm_prompt_template_store.initialize()


def get_settings() -> NewsServiceSettings:
    return _create_container().settings


def get_repository() -> InMemoryNewsRepository:
    return _create_container().repository


def get_ingestor() -> NewsIngestor:
    return _create_container().ingestor


def get_signal_publisher() -> SignalPublisher:
    return _create_container().publisher


def get_signal_backend() -> InMemorySignalBackend:
    return _create_container().backend


def get_predictor() -> SentimentPredictor:
    return _create_container().predictor


def get_prediction_cache() -> PredictionCache:
    return _create_container().cache


def get_news_llm_config_store() -> NewsLlmConfigStore:
    return _create_container().llm_config_store


def get_market_data_client() -> MarketDataClient | None:
    return _create_container().market_data_client


def get_market_data_client_from_request(request: Request) -> MarketDataClient | None:
    client = getattr(request.app.state, "market_data_client", None)
    if client is not None:
        return client
    return get_market_data_client()


def get_news_llm_payload_builder() -> NewsLlmPayloadBuilder:
    return _create_container().llm_payload_builder


def get_news_llm_payload_builder_from_request(
    request: Request,
) -> NewsLlmPayloadBuilder:
    builder = getattr(request.app.state, "news_llm_payload_builder", None)
    if builder is not None:
        return builder
    return get_news_llm_payload_builder()


def get_llm_provider_config_store() -> LlmProviderConfigStore:
    return _create_container().llm_provider_config_store


def get_llm_prompt_template_store() -> LlmPromptTemplateStore:
    return _create_container().llm_prompt_template_store


def get_llm_log_store() -> LlmLogStore:
    return _create_container().llm_log_store


def get_llm_service() -> LlmService:
    return _create_container().llm_service


def get_source_registry() -> NewsSourceRegistry:
    return _create_container().source_registry


def get_news_business_config_store() -> NewsBusinessConfigStore:
    return _create_container().news_config_store


def get_trade_signal_repository(request: Request) -> NewsTradeSignalRepository | None:
    return getattr(request.app.state, "trade_signal_repository", None)


def get_news_llm_run_store() -> NewsLlmRunStore:
    return NewsLlmRunStore(resolve_news_llm_runs_path())


SettingsDependency = Depends(get_settings)
RepositoryDependency = Depends(get_repository)
IngestorDependency = Depends(get_ingestor)
SignalPublisherDependency = Depends(get_signal_publisher)
PredictorDependency = Depends(get_predictor)
PredictionCacheDependency = Depends(get_prediction_cache)
NewsLlmConfigStoreDependency = Depends(get_news_llm_config_store)
MarketDataClientDependency = Depends(get_market_data_client_from_request)
NewsLlmPayloadBuilderDependency = Depends(get_news_llm_payload_builder_from_request)
LlmProviderConfigStoreDependency = Depends(get_llm_provider_config_store)
LlmPromptTemplateStoreDependency = Depends(get_llm_prompt_template_store)
LlmLogStoreDependency = Depends(get_llm_log_store)
LlmServiceDependency = Depends(get_llm_service)
SourceRegistryDependency = Depends(get_source_registry)
NewsBusinessConfigStoreDependency = Depends(get_news_business_config_store)
TradeSignalRepositoryDependency = Depends(get_trade_signal_repository)
NewsLlmRunStoreDependency = Depends(get_news_llm_run_store)


__all__ = [
    "get_settings",
    "get_repository",
    "get_ingestor",
    "get_signal_publisher",
    "get_signal_backend",
    "get_predictor",
    "get_prediction_cache",
    "get_news_llm_config_store",
    "get_market_data_client",
    "get_market_data_client_from_request",
    "get_news_llm_payload_builder",
    "get_news_llm_payload_builder_from_request",
    "get_llm_provider_config_store",
    "get_llm_prompt_template_store",
    "get_llm_log_store",
    "get_llm_service",
    "get_source_registry",
    "get_news_business_config_store",
    "get_trade_signal_repository",
    "configure_llm_store_repositories",
    "initialize_llm_store_state",
    "reset_container_for_tests",
    "SettingsDependency",
    "RepositoryDependency",
    "IngestorDependency",
    "SignalPublisherDependency",
    "PredictorDependency",
    "PredictionCacheDependency",
    "NewsLlmConfigStoreDependency",
    "MarketDataClientDependency",
    "NewsLlmPayloadBuilderDependency",
    "LlmProviderConfigStoreDependency",
    "LlmPromptTemplateStoreDependency",
    "LlmLogStoreDependency",
    "LlmServiceDependency",
    "SourceRegistryDependency",
    "NewsBusinessConfigStoreDependency",
    "TradeSignalRepositoryDependency",
    "InMemoryNewsRepository",
]
