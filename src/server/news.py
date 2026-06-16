"""Async client wrappers for the news sentiment service gateway."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "NewsQueryParams",
    "NewsArticle",
    "NewsQueryResponse",
    "SentimentSignal",
    "RecentSignalsResponse",
    "PredictionItem",
    "PredictionRequestPayload",
    "PredictionResponsePayload",
    "TrainNewsModelRequest",
    "TrainJobAcceptedResponse",
    "ModelMetadata",
    "NewsOverviewResponse",
    "NewsServiceClient",
    "NewsServiceError",
    "NewsServiceResponseError",
    "NewsServiceUnavailable",
    "NewsLlmSymbolConfig",
    "NewsLlmConnectionConfig",
    "NewsLlmDataBlocks",
    "NewsLlmPromptTemplate",
    "NewsLlmConfig",
    "NewsLlmConfigResponse",
    "NewsLlmConfigUpdateRequest",
    "NewsLlmPromptTestRequest",
    "NewsLlmPromptTestResult",
    "NewsLlmRuntimeSnapshot",
    "NewsLlmLogEntry",
    "NewsLlmLogsResponse",
    "NewsLlmSignalEntry",
    "NewsLlmSignalsResponse",
    "NewsSourceRuntimeStatusPayload",
    "NewsSourcePayload",
    "NewsSourcesResponsePayload",
    "NewsSourcesUpdateRequestPayload",
    "NewsSourceTestRequestPayload",
    "NewsSourceTestSamplePayload",
    "NewsSourceTestResponsePayload",
    "NewsJobStartRequestPayload",
    "NewsJobStatusPayload",
    "NewsJobListPayload",
]


class NewsQueryParams(BaseModel):
    """Query string parameters accepted by the news listing endpoint."""

    model_config = ConfigDict(extra="ignore")

    symbol: str | None = None
    limit: int | None = Field(default=None, ge=1)

    def to_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if self.symbol:
            params["symbol"] = self.symbol
        if self.limit is not None:
            params["limit"] = str(self.limit)
        return params


class NewsArticle(BaseModel):
    """Representation of a news article entry."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    source: str | None = None
    title: str
    summary: str | None = None
    content: str | None = None
    symbols: Sequence[str] = Field(default_factory=list)
    sentiment: float = 0.0
    sentiment_tag: str | None = Field(default=None, alias="sentiment_tag")
    sentiment_reason: str | None = Field(default=None, alias="sentiment_reason")
    published_at: str = Field(alias="published_at")


class NewsQueryResponse(BaseModel):
    """Response returned when listing news articles."""

    model_config = ConfigDict(extra="ignore")

    items: Sequence[NewsArticle] = Field(default_factory=list)
    total: int = 0


class NewsJobStartRequestPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str | None = None
    limit: int = Field(default=20, ge=1, le=200)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"limit": self.limit}
        if self.symbol:
            payload["symbol"] = self.symbol
        return payload


class NewsJobStatusPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    job_id: str
    job_type: str
    status: str
    symbol: str | None = None
    limit: int = 20
    progress: float = 0.0
    processed: int = 0
    total: int = 0
    message: str | None = None
    result: Mapping[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class NewsJobListPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: Sequence[NewsJobStatusPayload] = Field(default_factory=list)


class SentimentSignal(BaseModel):
    """Representation of a published sentiment signal."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True, protected_namespaces=())

    id: str
    probability: float = 0.0
    rating: int = 0
    symbols: Sequence[str] = Field(default_factory=list)
    model_version: str = Field(alias="model_version")
    created_at: str = Field(alias="created_at")
    published_at: str | None = Field(default=None, alias="published_at")
    text: str | None = None


class RecentSignalsResponse(BaseModel):
    """Response returned when fetching recent sentiment signals."""

    model_config = ConfigDict(extra="ignore")

    signals: Sequence[SentimentSignal] = Field(default_factory=list)


class PredictionItem(BaseModel):
    """Single item included in a batch prediction request."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    text: str
    symbols: Sequence[str] = Field(default_factory=list)
    published_at: str | None = Field(default=None, alias="published_at")

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class PredictionRequestPayload(BaseModel):
    """Payload submitted to generate sentiment predictions."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True, protected_namespaces=())

    items: Sequence[PredictionItem] = Field(default_factory=list)
    model_version: str | None = Field(default=None, alias="model_version")
    publish: bool = True

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(by_alias=True, exclude_none=True)
        payload["items"] = [item.to_payload() for item in self.items]
        return payload


class PredictionResponsePayload(BaseModel):
    """Response returned after running sentiment inference."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True, protected_namespaces=())

    model_version: str = Field(alias="model_version")
    signals: Sequence[SentimentSignal] = Field(default_factory=list)


class TrainNewsModelRequest(BaseModel):
    """Request payload when submitting a news model training job."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    dataset: str
    notes: str | None = None
    hyperparameters: Mapping[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class TrainJobAcceptedResponse(BaseModel):
    """Response returned after accepting a training job."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    job_id: str = Field(alias="job_id")
    status: str = Field(default="accepted")


class ModelMetadata(BaseModel):
    """Metadata describing a news model version."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    version: str
    registered_at: str = Field(alias="registered_at")
    description: str | None = None
    metrics: Mapping[str, float] = Field(default_factory=dict)


class SymbolHeatEntry(BaseModel):
    """Aggregated statistics for a symbol."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    symbol: str
    articles: int = 0
    avg_sentiment: float = Field(default=0.0, alias="avg_sentiment")


class NewsHeadlineSummary(BaseModel):
    """Summary describing a notable news headline."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    title: str
    sentiment: float
    published_at: str = Field(alias="published_at")
    source: str | None = None
    symbols: Sequence[str] = Field(default_factory=list)


class SentimentSignalSummary(BaseModel):
    """Lightweight representation of a news sentiment signal."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True, protected_namespaces=())

    id: str
    probability: float
    rating: int
    symbols: Sequence[str] = Field(default_factory=list)
    model_version: str = Field(alias="model_version")
    created_at: str = Field(alias="created_at")


class LabelDistributionEntry(BaseModel):
    """Distribution record describing sentiment labels."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    label: str
    count: int
    ratio: float


class NewsOverviewResponse(BaseModel):
    """Aggregated overview returned by the news service."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    active_model: ModelMetadata | None = Field(default=None, alias="active_model")
    symbol_heat: Sequence[SymbolHeatEntry] = Field(
        default_factory=list, alias="symbol_heat"
    )
    top_headlines: Sequence[NewsHeadlineSummary] = Field(
        default_factory=list, alias="top_headlines"
    )
    recent_signals: Sequence[SentimentSignalSummary] = Field(
        default_factory=list, alias="recent_signals"
    )
    pending_training_jobs: int = Field(
        default=0, alias="pending_training_jobs"
    )
    label_distribution: Sequence[LabelDistributionEntry] = Field(
        default_factory=list, alias="label_distribution"
    )


class NewsSourceRuntimeStatusPayload(BaseModel):
    """Runtime status snapshot for one source."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    last_run_at: str | None = Field(default=None, alias="last_run_at")
    last_success_at: str | None = Field(default=None, alias="last_success_at")
    last_error: str | None = Field(default=None, alias="last_error")
    last_error_class: str | None = Field(default=None, alias="last_error_class")
    last_items_count: int = Field(default=0, alias="last_items_count")
    last_ingested_count: int = Field(default=0, alias="last_ingested_count")
    last_latency_ms: float = Field(default=0.0, alias="last_latency_ms")
    avg_latency_ms: float = Field(default=0.0, alias="avg_latency_ms")
    total_runs: int = Field(default=0, alias="total_runs")
    total_errors: int = Field(default=0, alias="total_errors")
    empty_runs: int = Field(default=0, alias="empty_runs")
    healthy: bool = True


class NewsSourcePayload(BaseModel):
    """Managed source configuration payload."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    source_id: str = Field(alias="source_id")
    type: str = "mock"
    enabled: bool = True
    schedule: Mapping[str, Any] = Field(default_factory=dict)
    params: Mapping[str, Any] = Field(default_factory=dict)
    runtime_status: NewsSourceRuntimeStatusPayload = Field(
        default_factory=NewsSourceRuntimeStatusPayload,
        alias="runtime_status",
    )
    interval_seconds: int = Field(default=300, alias="interval_seconds")
    name: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(by_alias=True, exclude_none=True)
        payload["runtime_status"] = self.runtime_status.model_dump(
            by_alias=True, exclude_none=True
        )
        return payload


class NewsSourcesResponsePayload(BaseModel):
    """Response returned when listing managed news sources."""

    model_config = ConfigDict(extra="ignore")

    sources: Sequence[NewsSourcePayload] = Field(default_factory=list)


class NewsSourcesUpdateRequestPayload(BaseModel):
    """Request payload used to update news source configuration."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    sources: Sequence[NewsSourcePayload] = Field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        return {"sources": [item.to_payload() for item in self.sources]}


class NewsSourceTestRequestPayload(BaseModel):
    """Request payload used to execute one source test run."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    source_id: str = Field(alias="source_id")
    params: Mapping[str, Any] = Field(default_factory=dict)
    limit: int = 5
    ingest: bool = False
    sample_size: int = Field(default=5, alias="sample_size")

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class NewsSourceTestSamplePayload(BaseModel):
    """Sample headline returned by source testing API."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    source: str
    title: str
    summary: str
    symbols: Sequence[str] = Field(default_factory=list)
    sentiment: float = 0.0
    published_at: str = Field(alias="published_at")


class NewsSourceTestResponsePayload(BaseModel):
    """Response payload returned after source test execution."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    source_id: str = Field(alias="source_id")
    source_type: str = Field(alias="source_type")
    status: str
    message: str
    fetched_count: int = Field(default=0, alias="fetched_count")
    ingested_count: int = Field(default=0, alias="ingested_count")
    latency_ms: float = Field(default=0.0, alias="latency_ms")
    error_class: str | None = Field(default=None, alias="error_class")
    error_message: str | None = Field(default=None, alias="error_message")
    diagnostics: Mapping[str, Any] = Field(default_factory=dict)
    runtime_status: NewsSourceRuntimeStatusPayload = Field(
        default_factory=NewsSourceRuntimeStatusPayload,
        alias="runtime_status",
    )
    samples: Sequence[NewsSourceTestSamplePayload] = Field(default_factory=list)


class NewsLlmSymbolConfig(BaseModel):
    """Symbol subscription entry for the news LLM workflow."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    symbol: str
    interval_seconds: int = Field(default=900, alias="intervalSeconds")
    enabled: bool = True


class NewsLlmConnectionConfig(BaseModel):
    """Connection settings for the LLM provider."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    url: str = ""
    token: str = ""
    model: str = ""
    timeout_seconds: int = Field(default=30, alias="timeoutSeconds")


class NewsLlmDataBlocks(BaseModel):
    """Optional data blocks to include in a prompt template."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    market_data: bool = Field(default=True, alias="marketData")
    position_data: bool = Field(default=True, alias="positionData")
    news: bool = Field(default=True, alias="news")


class NewsLlmPromptTemplate(BaseModel):
    """Prompt template definition used to build LLM requests."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    group: str = Field(default="trade")
    name: str
    template: str
    updated_at: str | None = Field(default=None, alias="updatedAt")
    data_blocks: NewsLlmDataBlocks = Field(
        default_factory=NewsLlmDataBlocks, alias="dataBlocks"
    )
    market_data_mapping: dict[str, str] = Field(
        default_factory=dict, alias="marketDataMapping"
    )


class NewsLlmConfig(BaseModel):
    """Persisted news LLM configuration payload."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    symbols: Sequence[NewsLlmSymbolConfig] = Field(default_factory=list)
    llm: NewsLlmConnectionConfig = Field(default_factory=NewsLlmConnectionConfig)
    prompts: Sequence[NewsLlmPromptTemplate] = Field(default_factory=list)
    active_prompt_id: str | None = Field(default=None, alias="activePromptId")
    market_data: Mapping[str, Any] | None = Field(default=None, alias="marketData")
    position_data: Mapping[str, Any] | None = Field(
        default=None, alias="positionData"
    )


class NewsLlmConfigResponse(BaseModel):
    """Response returned when reading or updating the news LLM config."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    config: NewsLlmConfig
    updated_at: str | None = Field(default=None, alias="updatedAt")


class NewsLlmConfigUpdateRequest(BaseModel):
    """Request payload used when updating the news LLM config."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    config: NewsLlmConfig

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(by_alias=True, exclude_none=True)
        payload["config"] = self.config.model_dump(by_alias=True, exclude_none=True)
        return payload


class NewsLlmPromptTestRequest(BaseModel):
    """Request payload used to test a prompt template."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    prompt_id: str | None = Field(default=None, alias="promptId")
    sample: str = ""
    symbol: str | None = None
    max_news_items: int = Field(default=20, alias="maxNewsItems")
    run_llm: bool = Field(default=True, alias="runLlm")
    market_data: Mapping[str, Any] | None = Field(default=None, alias="marketData")
    position_data: Mapping[str, Any] | None = Field(default=None, alias="positionData")

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class NewsLlmPromptTestResult(BaseModel):
    """Response returned when testing a prompt template."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    ok: bool
    message: str
    response_snippet: str | None = Field(default=None, alias="responseSnippet")
    rendered_prompt: str | None = Field(default=None, alias="renderedPrompt")
    payload_context: Mapping[str, Any] = Field(default_factory=dict, alias="payloadContext")
    attachments: Mapping[str, str] = Field(default_factory=dict)
    llm_response: Any = Field(default=None, alias="llmResponse")
    llm_log_id: str | None = Field(default=None, alias="llmLogId")


class NewsLlmRuntimeSnapshot(BaseModel):
    """Runtime market and position snapshots for News LLM tests."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    symbol: str | None = None
    market_data: Mapping[str, Any] | None = Field(default=None, alias="marketData")
    position_data: Mapping[str, Any] | None = Field(default=None, alias="positionData")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class NewsLlmLogEntry(BaseModel):
    """News LLM request/response log entry payload."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    status: str
    created_at: str = Field(alias="createdAt")
    model: str | None = None
    duration_ms: float | None = Field(default=None, alias="durationMs")
    prompt_id: str | None = Field(default=None, alias="promptId")
    symbol: str | None = None
    symbols: Sequence[str] = Field(default_factory=list)
    request_id: str | None = Field(default=None, alias="requestId")
    request: str | None = None
    response: str | None = None
    error: str | None = None


class NewsLlmLogsResponse(BaseModel):
    """Response returned when listing News LLM logs."""

    model_config = ConfigDict(extra="ignore")

    items: Sequence[NewsLlmLogEntry] = Field(default_factory=list)
    total: int = 0


class NewsLlmSignalEntry(BaseModel):
    """News LLM trading signal entry."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    symbol: str
    rating: float
    confidence: float
    status: str
    created_at: str = Field(alias="createdAt")
    strategy: str | None = None
    order_id: str | None = Field(default=None, alias="orderId")
    execution_status: str | None = Field(default=None, alias="executionStatus")
    execution_message: str | None = Field(default=None, alias="executionMessage")


class NewsLlmSignalsResponse(BaseModel):
    """Response returned when listing News LLM trading signals."""

    model_config = ConfigDict(extra="ignore")

    items: Sequence[NewsLlmSignalEntry] = Field(default_factory=list)
    total: int = 0


class NewsServiceError(RuntimeError):
    """Base exception raised when the news service proxy fails."""


@dataclass(slots=True)
class NewsServiceResponseError(NewsServiceError):
    """Raised when the downstream news service returns an error response."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - formatting helper
        message = self.detail or "News service returned an error"
        return f"{message} (status={self.status_code})"


class NewsServiceUnavailable(NewsServiceError):
    """Raised when the news service cannot be reached."""


class NewsServiceClient:
    """HTTP client wrapper communicating with the news sentiment service."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._base_url_resolver = base_url_resolver

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def list_news(self, params: NewsQueryParams) -> NewsQueryResponse:
        response = await self._request(
            "GET", "/news-service/news", params=params.to_params()
        )
        return NewsQueryResponse.model_validate(response)

    async def list_recent_signals(
        self, *, limit: int | None = None
    ) -> RecentSignalsResponse:
        query: dict[str, Any] = {}
        if limit is not None:
            query["limit"] = str(limit)
        response = await self._request(
            "GET", "/news-service/news/signals", params=query or None
        )
        return RecentSignalsResponse.model_validate(response)

    async def submit_training_job(
        self, payload: TrainNewsModelRequest
    ) -> TrainJobAcceptedResponse:
        response = await self._request(
            "POST",
            "/news-service/news/train_jobs",
            json=payload.to_payload(),
            expected_status={202, 200},
        )
        return TrainJobAcceptedResponse.model_validate(response)

    async def predict(
        self, payload: PredictionRequestPayload
    ) -> PredictionResponsePayload:
        response = await self._request(
            "POST", "/news-service/news/predict", json=payload.to_payload()
        )
        return PredictionResponsePayload.model_validate(response)

    async def get_model_metadata(self, version: str) -> ModelMetadata:
        response = await self._request(
            "GET", f"/news-service/news/models/{version}"
        )
        return ModelMetadata.model_validate(response)

    async def activate_model(self, version: str) -> ModelMetadata:
        response = await self._request(
            "POST",
            f"/news-service/news/models/{version}/activate",
            expected_status={200, 202},
        )
        return ModelMetadata.model_validate(response)

    async def get_overview(self) -> NewsOverviewResponse:
        response = await self._request("GET", "/news-service/news/overview")
        return NewsOverviewResponse.model_validate(response)

    async def list_sources(self) -> NewsSourcesResponsePayload:
        response = await self._request("GET", "/news-service/news/sources")
        return NewsSourcesResponsePayload.model_validate(response)

    async def update_sources(
        self, payload: NewsSourcesUpdateRequestPayload
    ) -> NewsSourcesResponsePayload:
        response = await self._request(
            "PUT", "/news-service/news/sources", json=payload.to_payload()
        )
        return NewsSourcesResponsePayload.model_validate(response)

    async def test_source(
        self, payload: NewsSourceTestRequestPayload
    ) -> NewsSourceTestResponsePayload:
        response = await self._request(
            "POST", "/news-service/news/sources/test", json=payload.to_payload()
        )
        return NewsSourceTestResponsePayload.model_validate(response)

    async def start_refresh_job(
        self, payload: NewsJobStartRequestPayload
    ) -> NewsJobStatusPayload:
        response = await self._request(
            "POST", "/news-service/news/jobs/refresh", json=payload.to_payload()
        )
        return NewsJobStatusPayload.model_validate(response)

    async def start_sentiment_job(
        self, payload: NewsJobStartRequestPayload
    ) -> NewsJobStatusPayload:
        response = await self._request(
            "POST", "/news-service/news/jobs/sentiment", json=payload.to_payload()
        )
        return NewsJobStatusPayload.model_validate(response)

    async def list_jobs(self, *, limit: int = 20) -> NewsJobListPayload:
        response = await self._request(
            "GET", "/news-service/news/jobs", params={"limit": str(limit)}
        )
        return NewsJobListPayload.model_validate(response)

    async def get_job(self, job_id: str) -> NewsJobStatusPayload:
        response = await self._request("GET", f"/news-service/news/jobs/{job_id}")
        return NewsJobStatusPayload.model_validate(response)

    async def get_news_llm_config(self) -> NewsLlmConfigResponse:
        response = await self._request("GET", "/news-service/news-llm/config")
        return NewsLlmConfigResponse.model_validate(response)

    async def update_news_llm_config(
        self, payload: NewsLlmConfigUpdateRequest
    ) -> NewsLlmConfigResponse:
        response = await self._request(
            "PUT", "/news-service/news-llm/config", json=payload.to_payload()
        )
        return NewsLlmConfigResponse.model_validate(response)

    async def test_news_llm_prompt(
        self, payload: NewsLlmPromptTestRequest
    ) -> NewsLlmPromptTestResult:
        response = await self._request(
            "POST", "/news-service/news-llm/prompts/test", json=payload.to_payload()
        )
        return NewsLlmPromptTestResult.model_validate(response)

    async def get_news_llm_runtime_snapshot(
        self, *, symbol: str | None = None
    ) -> NewsLlmRuntimeSnapshot:
        query: dict[str, Any] = {}
        if symbol:
            query["symbol"] = symbol
        response = await self._request(
            "GET", "/news-service/news-llm/runtime-snapshot", params=query or None
        )
        return NewsLlmRuntimeSnapshot.model_validate(response)

    async def list_news_llm_logs(
        self,
        *,
        status: str | None = None,
        start: str | None = None,
        end: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> NewsLlmLogsResponse:
        query: dict[str, Any] = {}
        if status:
            query["status"] = status
        if start:
            query["start"] = start
        if end:
            query["end"] = end
        if page is not None:
            query["page"] = str(page)
        if page_size is not None:
            query["page_size"] = str(page_size)
        response = await self._request(
            "GET", "/news-service/llm/logs", params=query or None
        )
        return NewsLlmLogsResponse.model_validate(response)

    async def list_news_llm_signals(
        self,
        *,
        status: str | None = None,
        execution_status: str | None = None,
        symbol: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> NewsLlmSignalsResponse:
        query: dict[str, Any] = {}
        if status:
            query["status"] = status
        if execution_status:
            query["execution_status"] = execution_status
        if symbol:
            query["symbol"] = symbol
        if page is not None:
            query["page"] = str(page)
        if page_size is not None:
            query["page_size"] = str(page_size)
        response = await self._request(
            "GET", "/news-service/news-llm/signals", params=query or None
        )
        return NewsLlmSignalsResponse.model_validate(response)

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._base_url_resolver is not None:
            resolved = await self._base_url_resolver()
            normalized = resolved.rstrip("/") if resolved else ""
            if normalized and normalized != self._base_url:
                self._base_url = normalized
                if self._client is not None:
                    await self._client.aclose()
                    self._client = None
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        expected_status: set[int] | None = None,
    ) -> Any:
        client = await self._ensure_client()
        try:
            response = await client.request(method, path, params=params, json=json)
        except httpx.RequestError as exc:  # pragma: no cover - network errors
            raise NewsServiceUnavailable("News service request failed") from exc

        allowed = expected_status or {200}
        if response.status_code not in allowed and response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise NewsServiceResponseError(response.status_code, detail)

        if response.status_code in {204}:
            return {}

        try:
            return response.json()
        except ValueError as exc:
            raise NewsServiceResponseError(
                response.status_code,
                "News service returned invalid JSON",
            ) from exc

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None
        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            if isinstance(detail, str):
                return detail
        return response.text or None
