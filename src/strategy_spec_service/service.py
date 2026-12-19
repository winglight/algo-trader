"""Core import, query, and update logic for the Strategy Spec service."""

from __future__ import annotations

from ati_shared_sdk.common.performance_attribution import allocate_order, decode_json
from ati_shared_sdk.common.execution_feedback import has_execution_feedback

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import re
import time as time_module
import uuid
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ati_shared_sdk.common.license_state import (
    LocalLicenseManager,
    default_cloud_gateway_url,
)
from ati_shared_sdk.common.history_requirements import (
    HistoryCoveragePlanner,
    HistoryRequirement,
)
from ati_shared_sdk.common.ml_strategy_package import (
    MlObservationMetrics,
    MlObservationReport,
    MlObservationReportEnvelope,
    MlStrategyPackageError,
    MlStrategyRuntimeSpec,
    MlPaperMetrics,
    MlPaperReport,
    MlPaperReportEnvelope,
    compute_ml_paper_protocol_hash,
    compute_ml_observation_protocol_hash,
    sign_ml_paper_report,
    sign_ml_observation_report,
    verify_ml_strategy_runtime_spec,
)
from ati_shared_sdk.common.runtime_parity import (
    canonicalize_runtime_feature_trace,
    canonicalize_runtime_risk_decision_trace,
    canonicalize_runtime_signal_trace,
)
from ati_shared_sdk.common.spec_compatibility import (
    SpecUpgradeGuidance,
    SpecUpgradeRequiredError,
    local_runtime_upgrade_guidance,
)
from ati_shared_sdk.common.strategy_bundle_signing import (
    sign_release_metadata,
    verify_release_metadata_signature,
)
from ati_shared_sdk.common.stage_graph_runtime import StageGraphExecutionContext, StageGraphRuntime
from ati_shared_sdk.common.workflow_timeframes import (
    normalize_workflow_timeframe_token,
    require_fixed_bar_timeframe_seconds,
)
from ati_shared_sdk.common.workflow_runtime import (
    StrategyStudioSubscriptionTarget,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowEngine,
    StrategyStudioWorkflowExecutionProfile,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowOutputContract,
)
from ati_shared_sdk.common.schemas import canonical_decimal_string
from ati_shared_sdk.common.schemas import (
    ExitEngineSpec,
    OrderIntent,
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecCompatibilityReport,
    StrategySpecDocument,
    StrategySpecReleaseMetadata,
    TradeSignal,
    build_subscription_item_id,
    build_strategy_spec_identity,
    compute_strategy_spec_hash,
)
from ati_shared_sdk.common.risk_ee_spec import (
    require_executable_exit_engine_spec,
    resolve_ee_rule_semantic,
    validate_strategy_spec_risk_ee,
)
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule
from ati_shared_sdk.common.pretrade_risk import resolve_pretrade_risk_distance
from ati_shared_sdk.common.strategy_v3_runtime import (
    compile_strategy_v3_exit,
    compile_strategy_v3_risk,
    normalize_persisted_strategy_v3_risk_overlay,
)
from ati_shared_sdk.common.broker.contracts import (
    ContractParams,
    infer_security_type,
)
from ati_shared_sdk.common.broker.asset_capability import (
    normalize_asset_class,
    require_broker_capability,
)
from ati_shared_sdk.common.market_hours import (
    is_market_open,
    is_us_equity_holiday,
    next_market_open,
)
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient
from ati_shared_sdk.common.market_data.api import MarketDataHistoryCacheSyncRequest
from ati_shared_sdk.common.market_data.api import MarketDataHistoryCacheTarget
from ati_shared_sdk.common.market_data.api import MarketDataServiceResponseError
from ati_shared_sdk.common.market_data.api import MarketDataServiceUnavailable
from ati_shared_sdk.common.market_data.api import MarketDataSubscriptionStartRequest
from ati_shared_sdk.common.market_data.api import MarketDataSubscriptionStopRequest
from ati_shared_sdk.common.market_data.history_cache import RedisHistoryBarCache
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.common.orders_api import OrderServiceClient, OrderServiceError, OrderServiceResponseError
from ati_shared_sdk.common.notification_localization import build_global_halt_localized_content
from ati_shared_sdk.common.risk_api import (
    OrderEvaluationRequest, RiskServiceClient, RiskServiceResponseError, RiskServiceUnavailable,
)
from .repository import StrategySpecRepository
from .runtime_evaluation_repository import StrategySpecRuntimeEvaluationRepository
from .schemas import (
    MlStrategyArtifactSummary,
    MlStrategyDeploymentOverviewResponse,
    MlStrategyRollbackRequest,
    StrategySpecBundleSaveResponse,
    StrategySpecBrokerCompatibility,
    StrategySpecCloudWorkflowImportRequest,
    StrategySpecCloudWorkflowListResponse,
    StrategySpecCloudWorkflowSummary,
    StrategySpecCreateFromSpecRequest,
    StrategySpecDeploymentCreateRequest,
    StrategySpecOneShotCandidateEvent,
    StrategySpecScreenerDeploymentRequest,
    StrategySpecScreenerDeploymentResponse,
    StrategySpecDeploymentListItem,
    StrategySpecDeploymentListResponse,
    StrategySpecDeploymentPerformanceListResponse,
    StrategySpecDeploymentPerformanceRangeSummary,
    StrategySpecDeploymentPerformanceSummary,
    StrategySpecDeploymentSummary,
    StrategySpecDeploymentUpdateRequest,
    StrategySpecDeploymentDetailBundle,
    StrategySpecDeploymentDetailResponse,
    StrategySpecImportIssue,
    StrategySpecImportRequest,
    StrategySpecImportResponse,
    StrategySpecImportSummary,
    StrategySpecInstallUpdateRequest,
    StrategySpecInstallUpdateResponse,
    StrategySpecPackageDetailResponse,
    StrategySpecPackageListResponse,
    StrategySpecPerformanceDayPoint,
    StrategySpecPerformanceDetailResponse,
    StrategySpecPerformanceOrderSummary,
    StrategySpecPackageSummary,
    StrategySpecPerformanceSummaryResponse,
    StrategySpecRuntimeEventListResponse,
    StrategySpecRuntimeLogGroupsResponse,
    StrategySpecRuntimeEventSummary,
    StrategySpecRuntimeParityShadowResponse,
    StrategySpecRuntimeSummaryResponse,
    StrategySpecRiskEEApplyResponse,
    StrategySpecRiskEEEditableApplyRequest,
    StrategySpecRiskEEEditablePayload,
    StrategySpecRiskEditableFields,
    StrategySpecEEEditableFields,
    StrategySpecRiskEEOverlayRequest,
    StrategySpecRiskEESpecPayload,
    StrategySpecRiskEESummaryResponse,
    StrategySpecRiskEEValidationResponse,
    StrategySpecRuntimeRuleDisplaySection,
    StrategySpecRuntimeRuleIssue,
    StrategySpecUpdateCheckItem,
    StrategySpecUpdateCheckRequest,
    StrategySpecUpdateCheckResponse,
    StrategySpecVersionSummary,
)
from .unified_runtime_shadow import capture_paper_runtime_parity_shadow

_RUNTIME_HEARTBEAT_BUCKET_SECONDS = 30
_DEFAULT_ENTRY_COOLDOWN_SECONDS = 120.0
_RUNTIME_LOG_GROUP_FETCH_LIMIT = 50
_RUNTIME_UPDATE_CHANNEL = "strategy_spec.runtime"
_NOTIFICATIONS_CHANNEL = "notifications"
_MARKET_DATA_HISTORY_CACHE_TIMEOUT_SECONDS = 2.0
_MARKET_DATA_HISTORY_WARM_WAKE_TIMEOUT_SECONDS = 10.0
_DEPLOYMENT_STARTUP_HISTORY_TIMEOUT_SECONDS = 240.0
_RUNTIME_CONTRACT_IDENTITY_TTL_SECONDS = 2 * 60 * 60.0
_WORKFLOW_NODE_HISTORY_CACHE_TIMEOUT_SECONDS = 8.0
_MARKET_DATA_SUBSCRIPTION_SNAPSHOT_TIMEOUT_SECONDS = 3.0
_MARKET_DATA_SUBSCRIPTION_REENSURE_INTERVAL_SECONDS = 60.0
_MARKET_DATA_SUBSCRIPTION_RECOVERY_MIN_SECONDS = 60.0
_MARKET_DATA_SUBSCRIPTION_RECOVERY_MAX_SECONDS = 900.0
_MARKET_DATA_SUBSCRIPTION_RECOVERY_INTERVAL_FACTOR = 0.6
_UNPROCESSED_LIVE_PUSH_RUNTIME_RECOVERY_COOLDOWN_SECONDS = 30.0
_LIVE_PUSH_PROCESSING_GRACE_SECONDS = 30.0
_SUBSCRIPTION_RECOVERY_STATE_KEY = "subscriptionRecovery"
_RUNTIME_BLOCKING_ERROR_STATE_KEY = "runtimeBlockingError"
_WORKFLOW_VALIDATION_ERROR_CODE = "workflow_validation_failed"
_SUBSCRIPTION_RECOVERY_NONE = "none"
_SUBSCRIPTION_RECOVERY_QUEUED = "queued"
_SUBSCRIPTION_RECOVERY_SKIPPED_BY_COOLDOWN = "skipped_by_cooldown"
_SUBSCRIPTION_RECOVERY_IN_PROGRESS = "in_progress"
_SUBSCRIPTION_RECOVERY_START_FAILED = "start_failed"
_SUBSCRIPTION_RECOVERY_RECOVERED = "recovered"
LOGGER = logging.getLogger(__name__)
RESEARCH_ONLY_AUDIT_IMPORT_ERROR = "This Studio Audit version is research-only and cannot be imported for trading."
_MARKET_DATA_SUBSCRIPTION_SOURCE = "strategy_spec_runtime"
_TRADING_TIMEZONE = ZoneInfo("America/New_York")
_CME_INDEX_FUTURE_ROOTS = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K"}


def _normalize_runtime_timeframe(value: Any) -> str | None:
    return normalize_workflow_timeframe_token(value)


def _resolve_spec_primary_timeframe(bundle: StrategyPackageBundle) -> str | None:
    """Keep the exported decision clock; never infer it from subscription order."""
    manifest = getattr(bundle, "manifest", None)
    return _resolve_exit_primary_timeframe(
        bundle.normalized_spec, universe=getattr(manifest, "universe_spec", None)
    )


def _graph_decision_timeframe(spec: StrategySpecDocument) -> str | None:
    """Follow declared row-cardinality inputs in legacy graphs, never source order."""
    graph = getattr(spec, "stage_graph_spec", None)
    if graph is None:
        return None
    nodes = {node.node_id: node for node in graph.nodes if node.enabled}
    visited: set[str] = set()

    def follow(node_id: str | None) -> str | None:
        if node_id not in nodes or node_id in visited:
            return None
        visited.add(node_id)
        node = nodes[node_id]
        if node.type == "source.market_bars":
            token = node.config.get("timeframe")
            if token is None:
                return None
            require_fixed_bar_timeframe_seconds(token)
            return normalize_workflow_timeframe_token(token)
        cardinality_inputs = {
            "execution.trade_signal_batch": "decision",
            "feature.indicator_pack": "bars",
            "feature.state_machine": "features",
            "feature.asof_join": "primary",
            "feature.market_regime_classifier": "primary",
        }
        incoming = [edge for edge in graph.edges if edge.to_node_id == node_id]
        if node.type == "decision.signal_rule_engine":
            anchor = node.config.get("anchorInput")
            if not isinstance(anchor, str) or not anchor.strip():
                return None
            incoming = [edge for edge in incoming if edge.to_input_alias == anchor]
        elif node.type in cardinality_inputs:
            incoming = [edge for edge in incoming if edge.to_input_key == cardinality_inputs[node.type]]
        else:
            return None
        return follow(incoming[0].from_node_id) if len(incoming) == 1 else None

    return follow(graph.output_node_id)


def _resolve_exit_primary_timeframe(
    spec: StrategySpecDocument, *, universe: Mapping[str, Any] | None = None,
) -> str | None:
    """Use the same declared decision clock for live execution and EE compilation."""
    bars = [item for item in spec.data_subscription_spec.subscriptions if item.stream == "bars"]
    available = set()
    for item in bars:
        require_fixed_bar_timeframe_seconds(item.timeframe)
        available.add(normalize_workflow_timeframe_token(item.timeframe))
    explicit = getattr(spec, "primary_timeframe", None)
    if explicit is None and isinstance(universe, Mapping):
        explicit = universe.get("primaryTimeframe")
    if explicit is not None:
        require_fixed_bar_timeframe_seconds(explicit)
        primary = normalize_workflow_timeframe_token(explicit)
        if primary not in available:
            raise ValueError("primaryTimeframe must reference an available bar subscription")
        return primary
    markers = {
        normalize_workflow_timeframe_token(item.timeframe)
        for item in bars
        if isinstance(item.metadata, Mapping) and (
            item.metadata.get("source") == "execution_profile"
            or item.metadata.get("role") == "decision_clock"
            or item.metadata.get("sourceRole") == "decision_clock"
        )
    }
    if len(markers) == 1:
        return next(iter(markers))
    if len(available) == 1:
        return next(iter(available))
    if available:
        graph_primary = _graph_decision_timeframe(spec)
        if graph_primary in available:
            return graph_primary
        raise ValueError("Multi-timeframe StrategySpec requires explicit primaryTimeframe or one decision_clock subscription")
    return None


class CloudAuthorizationRequiredError(RuntimeError):
    """Raised when the bound cloud account session is missing or expired."""


class CloudAuthorizationForbiddenError(RuntimeError):
    """Raised when the bound cloud account is authenticated but not allowed."""


class _HistoryCacheTransportUnavailable(RuntimeError):
    """A pre-evaluation, read-only bar-cache transport failure."""


class StrategySpecService:
    """Provide bundle persistence and cloud update checks."""

    def __init__(
        self,
        repository: StrategySpecRepository | None = None,
        *,
        request_timeout: float = 10.0,
        cloud_base_url: str | None = None,
        orders_client: OrderServiceClient | None = None,
        risk_client: RiskServiceClient | None = None,
        market_data_client: MarketDataServiceClient | None = None,
        redis_manager: RedisClientManager | None = None,
        event_publisher: PubSubChannel | None = None,
        runtime_evaluation_repository: StrategySpecRuntimeEvaluationRepository | None = None,
        runtime_heartbeat_interval_seconds: float = 15.0,
        bundle_signature_key_id: str = "studio-default",
        bundle_signature_secret: str = "strategy-studio-dev-signing-secret",
        require_bundle_signature: bool = True,
        ml_bundle_signature_key_id: str = "ml-research-local",
        ml_bundle_signature_secret: str = "",
        require_ml_bundle_signature: bool = True,
        ml_inference_runtime_url: str | None = None,
        ml_inference_runtime_timeout: float = 5.0,
        ml_observation_signing_key_id: str = "local-spec-runtime-observation",
        ml_observation_signing_secret: str = "",
        broker_capability_provider: Callable[[], Awaitable[tuple[str, Mapping[str, Any]]]]
        | None = None,
        broker_contract_qualifier: Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]]
        | None = None,
        agent_decision_executor: Callable[
            ...,
            Awaitable[Mapping[str, Any]],
        ]
        | None = None,
        agent_provider_status_provider: Callable[
            [],
            Awaitable[Mapping[str, Any]],
        ]
        | None = None,
    ) -> None:
        self._repository = repository
        self._request_timeout = request_timeout
        # Shared across symbols and requests; do not multiply DB reads per caller.
        self._risk_snapshot_bundle_slots = asyncio.Semaphore(4)
        # Browser-facing Cloud URLs stay fixed. A co-located deployment may
        # provide the Cloud Gateway's internal service URL at process startup so
        # server-to-server calls do not traverse an edge challenge. Request
        # headers and callback payloads are never allowed to override it.
        self._cloud_base_url = (
            str(cloud_base_url or default_cloud_gateway_url()).strip().rstrip("/")
            or default_cloud_gateway_url()
        )
        self._orders_client = orders_client
        self._risk_client = risk_client
        self._market_data_client = market_data_client
        self._redis_manager = redis_manager
        from .deployment_events import DeploymentChanges
        self._deployment_changes = getattr(repository, "changes", None) or DeploymentChanges()
        self._history_bar_cache = RedisHistoryBarCache(redis_manager)
        self._event_publisher = event_publisher
        self._runtime_evaluation_repository = runtime_evaluation_repository
        self._workflow_engine = StrategyStudioWorkflowEngine(
            market_data_client=market_data_client,
            agent_decision_executor=agent_decision_executor,
        )
        self._agent_provider_status_provider = agent_provider_status_provider
        from ati_shared_sdk.common.broker.instrument_factory import BrokerContractFactory
        self._contract_factory = BrokerContractFactory()
        self._runtime_heartbeat_interval_seconds = max(
            5.0,
            float(runtime_heartbeat_interval_seconds),
        )
        self._bundle_signature_key_id = (
            str(bundle_signature_key_id or "").strip() or "studio-default"
        )
        self._bundle_signature_secret = (
            str(bundle_signature_secret or "").strip() or "strategy-studio-dev-signing-secret"
        )
        self._require_bundle_signature = bool(require_bundle_signature)
        self._ml_bundle_signature_key_id = (
            str(ml_bundle_signature_key_id or "").strip() or "ml-research-local"
        )
        self._ml_bundle_signature_secret = str(ml_bundle_signature_secret or "")
        self._require_ml_bundle_signature = bool(require_ml_bundle_signature)
        self._ml_inference_runtime_url = (
            str(ml_inference_runtime_url or "").strip().rstrip("/") or None
        )
        self._ml_inference_runtime_timeout = max(
            0.5, float(ml_inference_runtime_timeout)
        )
        self._ml_observation_signing_key_id = (
            str(ml_observation_signing_key_id or "").strip()
            or "local-spec-runtime-observation"
        )
        self._ml_observation_signing_secret = str(
            ml_observation_signing_secret or ""
        )
        self._broker_capability_provider = broker_capability_provider
        self._broker_contract_qualifier = broker_contract_qualifier
        self._deployment_tasks: dict[int, asyncio.Task[None]] = {}
        self._stopping = False
        self._runtime_passes: set[asyncio.Event] = set()
        self._deployment_startup_tasks: dict[int, asyncio.Task[None]] = {}
        self._deployment_bar_wakeup_tasks: dict[int, asyncio.Task[None]] = {}
        self._deployment_wakeup_events: dict[int, asyncio.Event] = {}
        self._deployment_run_locks: dict[int, asyncio.Lock] = {}
        self._deployment_last_bar_wakeup_keys: dict[int, set[tuple[str, str, str]]] = {}
        self._deployment_unprocessed_live_push_recovery_at: dict[int, datetime] = {}
        self._one_shot_candidate_task: asyncio.Task[None] | None = None
        self._one_shot_monitor_tasks: dict[int, asyncio.Task[None]] = {}
        self._runtime_contract_identity_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._runtime_contract_identity_ttl_seconds = _RUNTIME_CONTRACT_IDENTITY_TTL_SECONDS
        self._subscription_recovery_tasks: dict[int, asyncio.Task[None]] = {}
        self._subscription_recovery_queued_at: dict[int, datetime] = {}
        self._subscription_recovery_force_existing: dict[int, bool] = {}
        self._subscription_recovery_subscription_ids: dict[int, set[str]] = {}
        self._subscription_recovery_states: dict[int, dict[str, Any]] = {}
        self._runtime_update_publish_signatures: dict[int, str] = {}
        self._package_list_cache: StrategySpecPackageListResponse | None = None
        self._package_list_cache_expires_at = 0.0
        self._package_list_cache_lock = asyncio.Lock()
        self._task_lock = asyncio.Lock()
        self._screener_deployment_lock = asyncio.Lock()
        self._manual_screener_deployment_lock = asyncio.Lock()
        self._completed_trade_limit_lock = asyncio.Lock()

    def _require_verified_ml_runtime_spec(
        self,
        bundle: StrategyPackageBundle,
    ) -> MlStrategyRuntimeSpec:
        if str(bundle.manifest.package_type or "").strip().upper() != "ML_STRATEGY_PACKAGE":
            raise ValueError("deployment_is_not_ml_strategy_package")
        raw = bundle.manifest.runtime_specs.get("mlStrategy")
        if not isinstance(raw, Mapping):
            raise MlStrategyPackageError("ml_strategy_runtime_spec_missing")
        if self._require_ml_bundle_signature and not self._ml_bundle_signature_secret:
            raise MlStrategyPackageError("ml_package_trust_secret_not_configured")
        return verify_ml_strategy_runtime_spec(
            raw,
            key_id=self._ml_bundle_signature_key_id,
            secret=self._ml_bundle_signature_secret,
            require_signature=self._require_ml_bundle_signature,
        )

    @staticmethod
    def _ml_execution_mode(ml_runtime: MlStrategyRuntimeSpec) -> str:
        return "PAPER" if ml_runtime.package_stage == "PAPER_CANDIDATE" else "SHADOW"

    @staticmethod
    def _ml_runtime_override(ml_runtime: MlStrategyRuntimeSpec) -> dict[str, Any]:
        release = ml_runtime.release_manifest
        if release is None:
            raise MlStrategyPackageError("ml_strategy_release_manifest_missing")
        return {
            "mlRuntime": {
                "schemaVersion": "ml-local-deployment.v1",
                "executionMode": StrategySpecService._ml_execution_mode(ml_runtime),
                "modelStrategyId": ml_runtime.model_strategy_id,
                "researchRunId": ml_runtime.research_run_id,
                "decisionContract": ml_runtime.decision_contract,
                "researchTrack": ml_runtime.research_track,
                "strategyPackageHash": release.strategy_package_hash,
                "runtimeId": ml_runtime.runtime_manifest.runtime_id,
                "runtimeImageDigest": ml_runtime.runtime_manifest.image_digest,
            }
        }

    async def _require_compatible_ml_inference_runtime(
        self,
        ml_runtime: MlStrategyRuntimeSpec,
    ) -> dict[str, Any]:
        if self._ml_inference_runtime_url is None:
            raise RuntimeError("ml_inference_runtime_unavailable")
        try:
            async with httpx.AsyncClient(
                base_url=self._ml_inference_runtime_url,
                timeout=self._ml_inference_runtime_timeout,
            ) as client:
                response = await client.get("/healthz")
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError("ml_inference_runtime_unavailable") from exc
        if not isinstance(payload, Mapping) or str(payload.get("status")) != "ready":
            raise RuntimeError("ml_inference_runtime_unavailable")
        expected = ml_runtime.runtime_manifest
        if (
            payload.get("runtimeId") != expected.runtime_id
            or expected.contract_version not in list(payload.get("supportedContractVersions") or [payload.get("contractVersion")])
            or payload.get("imageDigest") != expected.image_digest
            or payload.get("sourceRevision") != expected.source_revision
            or (expected.shared_kernel_digest is not None
                and (payload.get("sharedKernel") or {}).get("sourceDigest") != expected.shared_kernel_digest)
            or (ml_runtime.research_track == "SUPERVISED_SEQUENCE"
                and (payload.get("modelFormats") or {}).get("ONNX_CPU") is not True)
            or ml_runtime.decision_contract
            not in list(payload.get("supportedContracts") or [])
            or payload.get("executionEnvironment") != "container"
        ):
            raise RuntimeError("ml_inference_runtime_identity_mismatch")
        return {**dict(payload), "contractVersion": expected.contract_version}

    async def _evaluate_ml_shadow_decision(
        self,
        *,
        ml_runtime: MlStrategyRuntimeSpec,
        workflow: StrategyStudioWorkflowDefinition,
        workflow_inputs: Mapping[str, Any],
        trigger: Mapping[str, Any] | None,
        signal: Mapping[str, Any] | None,
        deployment_id: int | None = None,
    ) -> dict[str, Any]:
        if self._ml_inference_runtime_url is None:
            raise RuntimeError("ml_inference_runtime_unavailable")
        execution_mode = self._ml_execution_mode(ml_runtime)
        trigger_timeframe = _normalize_runtime_timeframe(
            trigger.get("timeframe") if trigger is not None else None
        )
        default_timeframe = _normalize_runtime_timeframe(
            workflow.execution_profile.timeframe
        )
        timeframe = trigger_timeframe or default_timeframe
        bars: list[dict[str, Any]] | None = None
        for node in workflow.nodes:
            value = workflow_inputs.get(node.node_id)
            if not isinstance(value, list) or not value:
                continue
            config_timeframe = _normalize_runtime_timeframe(
                dict(node.config or {}).get("timeframe")
            )
            if timeframe is not None and config_timeframe not in {None, timeframe}:
                continue
            if all(isinstance(item, Mapping) for item in value):
                bars = [dict(item) for item in value[-1000:]]
                break
        if timeframe is None or not bars:
            raise RuntimeError("ml_inference_market_bars_unavailable")
        release = ml_runtime.release_manifest
        if release is None:
            raise RuntimeError("ml_strategy_release_manifest_missing")
        context: dict[str, Any] = {
            "trigger": self._runtime_trigger_payload(trigger),
        }
        if signal is not None:
            context["signal"] = dict(signal)
            if ml_runtime.runtime_manifest.contract_version == "ml-decision.v2":
                context["candidate"] = {
                    "candidateId": str(signal.get("signalId") or hashlib.sha256(json.dumps(dict(signal), sort_keys=True, default=str).encode()).hexdigest()),
                    "candidateAction": str(signal.get("action") or signal.get("side") or "").upper(),
                    "candidateTime": bars[-1].get("end") or bars[-1].get("timestamp"),
                    "sourceStrategyRef": ml_runtime.upstream_strategy_spec_ref.spec_hash,
                }
        if ml_runtime.decision_contract == "TARGET_POSITION":
            model_payload = ml_runtime.model_bundle.payload or {}
            model = model_payload.get("model")
            lookback = (
                model.get("observationLookbackBars")
                if isinstance(model, Mapping)
                else None
            )
            if (
                deployment_id is None
                or not isinstance(lookback, int)
                or isinstance(lookback, bool)
                or lookback < 1
            ):
                raise RuntimeError("ml_target_position_context_unavailable")
            prior_events = await self.repository.list_runtime_events(
                deployment_id=deployment_id,
                limit=max(100, lookback * 4),
            )
            positions = [
                int(value)
                for value in (
                    dict(item.get("payload") or {}).get("targetPosition")
                    for item in sorted(
                        prior_events, key=lambda event: int(event.get("id") or 0)
                    )
                    if item.get("event_name") in {
                        "ml.shadow_decision.recorded",
                        "ml.paper_decision.recorded",
                    }
                )
                if not isinstance(value, bool) and value in {-1, 0, 1}
            ]
            context["positionHistory"] = ([0] * lookback + positions)[-lookback:]
        try:
            async with httpx.AsyncClient(
                base_url=self._ml_inference_runtime_url,
                timeout=self._ml_inference_runtime_timeout,
            ) as client:
                response = await client.post(
                    "/v1/decisions/evaluate",
                    json={
                        "packageHash": release.strategy_package_hash,
                        "runtimeSpec": ml_runtime.model_dump(
                            by_alias=True, mode="json"
                        ),
                        "executionMode": execution_mode,
                        "timeframe": timeframe,
                        "bars": bars,
                        "context": context,
                    },
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError("ml_inference_evaluation_failed") from exc
        if ml_runtime.runtime_manifest.contract_version == "ml-decision.v2":
            from ati_shared_sdk.common.ml_signal import CandidateBinding, MlSignalReceipt, filter_signal, validate_signal_context, validate_signal_policy
            try:
                if (not isinstance(payload, Mapping) or payload.get("schemaVersion") != "ml-decision.v2"
                        or payload.get("packageHash") != release.strategy_package_hash
                        or payload.get("modelStrategyId") != ml_runtime.model_strategy_id
                        or payload.get("decisionContract") != ml_runtime.decision_contract
                        or payload.get("executionMode") != execution_mode):
                    raise ValueError("ml_inference_response_identity_invalid")
                contract, confidence_policy = validate_signal_policy(ml_runtime.decision_policy.payload or {})
                receipt = MlSignalReceipt.model_validate(payload.get("signalReceipt"))
                now = datetime.now(timezone.utc)
                validate_signal_context(receipt, contract_ref=contract.ref, bundle_ref=release.strategy_package_hash,
                    symbol=str(bars[-1].get("symbol") or ""), timeframe=timeframe,
                    decision_time=self._parse_utc_datetime(bars[-1].get("end") or bars[-1].get("timestamp")),
                    now=now, candidate=CandidateBinding.model_validate(context["candidate"]) if "candidate" in context else None)
                result = dict(payload)
                result["consumedAt"] = now.isoformat()
                if ml_runtime.decision_contract == "CANDIDATE_FILTER":
                    result["confidenceFilter"] = filter_signal(receipt, confidence_policy)
                return result
            except (ValueError, TypeError, AttributeError) as exc:
                raise RuntimeError(f"ml_inference_response_contract_invalid:{exc}") from exc
        allowed_decisions = (
            {"ACCEPT", "VETO"}
            if ml_runtime.decision_contract == "CANDIDATE_FILTER"
            else {"BUY", "SELL", "NO_SCORE"}
            if ml_runtime.decision_contract == "SIGNAL_SCORE"
            else {"SHORT", "FLAT", "LONG"}
            if ml_runtime.decision_contract == "TARGET_POSITION"
            else set()
        )
        score = payload.get("score") if isinstance(payload, Mapping) else None
        target_position = (
            payload.get("targetPosition") if isinstance(payload, Mapping) else None
        )
        if (
            not isinstance(payload, Mapping)
            or payload.get("schemaVersion") != "ml-decision.v1"
            or payload.get("packageHash") != release.strategy_package_hash
            or payload.get("modelStrategyId") != ml_runtime.model_strategy_id
            or payload.get("decisionContract") != ml_runtime.decision_contract
            or payload.get("executionMode") != execution_mode
            or payload.get("decision") not in allowed_decisions
            or not isinstance(score, (int, float))
            or isinstance(score, bool)
            or not 0 <= float(score) <= 1
            or (
                ml_runtime.decision_contract == "TARGET_POSITION"
                and (
                    isinstance(target_position, bool)
                    or target_position not in {-1, 0, 1}
                    or payload.get("decision")
                    != {-1: "SHORT", 0: "FLAT", 1: "LONG"}.get(target_position)
                )
            )
            or (
                ml_runtime.decision_contract != "TARGET_POSITION"
                and target_position is not None
            )
        ):
            raise RuntimeError("ml_inference_response_contract_invalid")
        return dict(payload)

    @staticmethod
    def _require_ml_signal_score_node_id(
        workflow: StrategyStudioWorkflowDefinition,
    ) -> str:
        node_ids = [
            str(getattr(node, "node_id", "") or "").strip()
            for node in workflow.nodes
            if str(getattr(node, "node_type", "") or "").strip()
            == "decision.ml_signal_score"
            and bool(getattr(node, "enabled", True))
        ]
        if len(node_ids) != 1 or not node_ids[0]:
            raise RuntimeError("ml_signal_score_workflow_node_required")
        return node_ids[0]

    @staticmethod
    def _require_ml_target_position_node_id(
        workflow: StrategyStudioWorkflowDefinition,
    ) -> str:
        node_ids = [
            str(getattr(node, "node_id", "") or "").strip()
            for node in workflow.nodes
            if str(getattr(node, "node_type", "") or "").strip()
            == "decision.ml_target_position"
            and bool(getattr(node, "enabled", True))
        ]
        if len(node_ids) != 1 or not node_ids[0]:
            raise RuntimeError("ml_target_position_workflow_node_required")
        return node_ids[0]

    def start_one_shot_candidate_consumer(self) -> None:
        if self._redis_manager is None:
            return
        if self._one_shot_candidate_task is None or self._one_shot_candidate_task.done():
            self._one_shot_candidate_task = asyncio.create_task(
                self._run_one_shot_candidate_consumer(),
                name="strategy-spec-one-shot-candidates",
            )

    async def stop_one_shot_candidate_consumer(self) -> None:
        task = self._one_shot_candidate_task
        self._one_shot_candidate_task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run_one_shot_candidate_consumer(self) -> None:
        assert self._redis_manager is not None
        channel = PubSubChannel(self._redis_manager, heartbeat_interval=0.0)
        from ati_shared_sdk.common.event_consumers import consume_events
        async def handle(payload):
            if isinstance(payload, (bytes, bytearray)):
                payload = payload.decode("utf-8")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, Mapping):
                await self.deliver_one_shot_candidate(StrategySpecOneShotCandidateEvent.model_validate(payload))
        await consume_events(channel, "screeners:one-shot:candidates", handle, logger=LOGGER)

    async def publish_report_update(self, report_id: str, report_type: str, *, combination=None) -> None:
        if self._event_publisher is None:
            return
        try:
            await self._event_publisher.publish("strategy_spec.reports", {
                "reportId": report_id, "reportType": report_type,
                **({"combination": combination} if combination is not None else {}),
            })
        except Exception:
            LOGGER.exception("Failed to publish SPEC report update for %s", report_id)

    def update_runtime_clients(
        self,
        *,
        orders_client: OrderServiceClient | None = None,
        risk_client: RiskServiceClient | None = None,
        market_data_client: MarketDataServiceClient | None = None,
        event_publisher: PubSubChannel | None = None,
    ) -> None:
        """Refresh service clients after Redis-backed discovery becomes available."""

        if orders_client is not None:
            self._orders_client = orders_client
        if risk_client is not None:
            self._risk_client = risk_client
        if market_data_client is not None:
            self._market_data_client = market_data_client
            setattr(self._workflow_engine, "_market_data_client", market_data_client)
            self._runtime_contract_identity_cache.clear()
        if event_publisher is not None:
            self._event_publisher = event_publisher

    async def _ensure_market_data_client(self) -> MarketDataServiceClient | None:
        return self._market_data_client

    async def _publish_catalog_change(self, **identity) -> None:
        publisher = getattr(self, '_event_publisher', None)
        if publisher is None:
            return
        try:
            await publisher.publish('strategy_spec.catalog', identity)
        except Exception:
            # The database commit remains authoritative; reconnect performs a read.
            LOGGER.exception('Unable to publish strategy catalog change')

    def _invalidate_package_list_cache(self) -> None:
        self._package_list_cache = None
        self._package_list_cache_expires_at = 0.0

    @property
    def repository(self) -> StrategySpecRepository:
        if self._repository is None:
            raise RuntimeError("Strategy Spec repository is not configured")
        return self._repository

    async def shutdown(self) -> None:
        self._stopping = True
        await asyncio.gather(*(finished.wait() for finished in self._runtime_passes))
        await self.stop_one_shot_candidate_consumer()
        one_shot_monitors = list(self._one_shot_monitor_tasks.values())
        self._one_shot_monitor_tasks.clear()
        for task in one_shot_monitors:
            task.cancel()
        for task in one_shot_monitors:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        async with self._task_lock:
            tasks = [
                *self._deployment_tasks.values(),
                *self._deployment_startup_tasks.values(),
                *self._subscription_recovery_tasks.values(),
                *getattr(self, "_input_repair_tasks", {}).values(),
            ]
            self._deployment_tasks.clear()
            self._deployment_startup_tasks.clear()
            self._subscription_recovery_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                continue
        async with self._task_lock:
            bar_tasks = list(self._deployment_bar_wakeup_tasks.values())
            self._deployment_bar_wakeup_tasks.clear()
            self._deployment_wakeup_events.clear()
            self._deployment_run_locks.clear()
            self._deployment_last_bar_wakeup_keys.clear()
        for task in bar_tasks:
            task.cancel()
        for task in bar_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def resume_running_deployments(self) -> None:
        for deployment in await self.repository.list_deployments():
            if not self._should_resume_deployment(deployment):
                continue
            deployment_id = int(deployment["deployment_id"])
            try:
                bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
                self._require_trading_execution_capabilities(bundle)
                if str(deployment.get("status") or "").strip().lower() == "starting":
                    started = await self.repository.start_deployment_if_current(
                        deployment_id,
                        expected_version_id=int(deployment["version_id"]),
                        expected_deployment_version=int(deployment["deployment_version"]),
                        expected_status=str(deployment["status"]),
                        started_at=datetime.now(timezone.utc),
                    )
                    if not started:
                        continue
                if deployment.get("deployment_type") == "SCREENER_ONE_SHOT" and deployment.get(
                    "one_shot_state"
                ) in {"WAITING_FOR_ENTRY", "IN_POSITION", "COMPLETING"}:
                    self._ensure_one_shot_monitor(deployment_id)
                # Resuming is also a state-only operation. Broker validation,
                # subscriptions and history readiness belong to the async
                # runtime bootstrap and may only produce runtime degradation.
                await self._ensure_startup_bootstrap_task(deployment_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception(
                    "Failed to resume Strategy Spec deployment %s",
                    deployment_id,
                )

    def _deployment_market_data_subscriptions_present(
        self,
        deployment: Mapping[str, Any],
        *,
        snapshots: Mapping[str, Mapping[str, Any]],
    ) -> bool:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return True
        owner_id = self._deployment_owner_id(deployment_id)
        bindings = list(deployment.get("subscription_bindings") or [])
        for binding in bindings:
            if not isinstance(binding, Mapping):
                continue
            stream = str(binding.get("stream") or "").strip().lower()
            subscription_id = self._canonical_market_data_subscription_id(binding)
            if not subscription_id:
                continue
            snapshot = self._market_data_snapshot_for_binding(
                binding,
                snapshots=snapshots,
            )
            if not isinstance(snapshot, Mapping):
                if (
                    stream == "bars"
                    and not self._bar_binding_market_window(
                    binding,
                    now=datetime.now(timezone.utc),
                    )[0]
                ):
                    continue
                if self._binding_realtime_required(binding):
                    return False
                if self._binding_has_current_processed_bar(
                    deployment,
                    binding,
                    now=datetime.now(timezone.utc),
                ):
                    continue
                return False
            subscriber = self._extract_market_data_subscriber(
                snapshot,
                stream=stream,
                owner_id=owner_id,
            )
            if subscriber is None:
                if (
                    stream == "bars"
                    and not self._bar_binding_market_window(
                    binding,
                    now=datetime.now(timezone.utc),
                    )[0]
                ):
                    continue
                if self._binding_realtime_required(binding):
                    return False
                if self._binding_has_current_processed_bar(
                    deployment,
                    binding,
                    now=datetime.now(timezone.utc),
                ):
                    continue
                return False
        return True

    def _deployment_market_data_subscriptions_current(
        self,
        deployment: Mapping[str, Any],
        *,
        snapshots: Mapping[str, Mapping[str, Any]],
        history_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> bool:
        if not self._deployment_market_data_subscriptions_present(
            deployment,
            snapshots=snapshots,
        ):
            return False
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return True
        owner_id = self._deployment_owner_id(deployment_id)
        now = datetime.now(timezone.utc)
        for binding in list(deployment.get("subscription_bindings") or []):
            if not isinstance(binding, Mapping):
                continue
            if str(binding.get("stream") or "").strip().lower() != "bars":
                continue
            subscription_id = self._canonical_market_data_subscription_id(binding)
            if not subscription_id:
                continue
            snapshot = self._market_data_snapshot_for_binding(
                binding,
                snapshots=snapshots,
            )
            subscriber = self._extract_market_data_subscriber(
                snapshot,
                stream="bars",
                owner_id=owner_id,
            )
            if not isinstance(subscriber, Mapping):
                if not self._bar_binding_market_window(binding, now=now)[0]:
                    continue
                if self._binding_realtime_required(binding):
                    return False
                if self._binding_has_current_processed_bar(
                    deployment,
                    binding,
                    now=now,
                ):
                    continue
                return False
            calendar_binding = self._binding_with_recovery_calendar(binding, snapshot, owner_id=owner_id)
            processed_at = (self._processed_bar_timestamp_for_binding(deployment, binding)
                            if self._binding_is_decision_clock(deployment, binding) else None)
            pushed_at = self._parse_datetime(subscriber.get("pushed_at"))
            subscribed_at = self._parse_datetime(subscriber.get("subscribed_at"))
            if self._snapshot_has_only_open_newer_bar(
                binding,
                snapshot,
                processed_at=processed_at,
                now=now,
                history_snapshot=(
                    history_snapshots.get(subscription_id)
                    if history_snapshots is not None
                    else None
                ),
            ):
                continue
            history_snapshot = (
                history_snapshots.get(subscription_id) if history_snapshots is not None else None
            )
            if history_snapshots is not None and (
                    not isinstance(history_snapshot, Mapping)
                    or int(history_snapshot.get("count") or 0) <= 0
            ):
                return False
            history_update_due = self._history_snapshot_update_due(
                calendar_binding,
                history_snapshot if isinstance(history_snapshot, Mapping) else None,
                now=now,
            )
            if (
                history_update_due
                and processed_at is not None
                and (pushed_at is None or processed_at > pushed_at)
                and not self._bar_binding_update_due(
                    calendar_binding,
                    reference_at=processed_at,
                    now=now,
                )
            ):
                history_update_due = False
            if history_update_due:
                return False
            if self._bar_binding_update_due(
                calendar_binding,
                reference_at=processed_at if processed_at is not None else pushed_at or subscribed_at,
                now=now,
            ):
                return False
        return True

    @staticmethod
    def _binding_realtime_required(binding: Mapping[str, Any]) -> bool:
        value = binding.get("realtimeRequired", binding.get("realtime_required", True))
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() not in {"0", "false", "no", "off"}

    @classmethod
    def _processed_bar_timestamp_for_binding(
        cls,
        deployment: Mapping[str, Any],
        binding: Mapping[str, Any],
        latest_bar_at: datetime | None = None,
    ) -> datetime | None:
        runtime_state = deployment.get("runtime_state")
        if not isinstance(runtime_state, Mapping):
            return None
        processed_timestamps: dict[str, Any] = {}
        for state_key in ("lastProcessedBarTimestamps", "lastSucceededBarTimestamps"):
            values = runtime_state.get(state_key)
            if isinstance(values, Mapping):
                processed_timestamps.update(values)
        if not processed_timestamps:
            return None
        candidate_ids = cls._candidate_market_data_subscription_ids(binding)
        latest_processed_at: datetime | None = None
        for subscription_id in candidate_ids:
            processed_at = cls._parse_datetime(processed_timestamps.get(subscription_id))
            if processed_at is None:
                continue
            if latest_processed_at is None or processed_at > latest_processed_at:
                latest_processed_at = processed_at
        if (
            latest_processed_at is not None
            and latest_bar_at is not None
            and latest_processed_at > latest_bar_at
        ):
            return latest_bar_at
        return latest_processed_at

    @staticmethod
    def _binding_is_decision_clock(deployment, binding):
        state = deployment.get("runtime_state") or {}
        primary = _normalize_runtime_timeframe(state.get("primaryTimeframe"))
        return primary is None or _normalize_runtime_timeframe(binding.get("timeframe")) == primary

    @classmethod
    def _subscription_bar_end(
        cls, binding: Mapping[str, Any], bar: Mapping[str, Any],
    ) -> datetime | None:
        explicit_end = cls._parse_datetime(bar.get("end"))
        start = cls._parse_datetime(bar.get("start") or bar.get("timestamp") or bar.get("time"))
        interval = cls._timeframe_interval_delta(str(binding.get("timeframe") or ""))
        if start is None or interval is None:
            return explicit_end
        if interval == timedelta(days=1):
            session_close = cls._cme_daily_provider_bar_close(binding, start)
            if session_close is not None and (
                explicit_end is None or explicit_end == start + interval
            ):
                return session_close
        return explicit_end or start + interval

    @classmethod
    def _latest_bar_timestamp_from_subscription_state(
        cls,
        *,
        binding: Mapping[str, Any],
        historical_bars: Sequence[Any],
        cached_history: Mapping[str, Any] | None,
    ) -> datetime | None:
        if historical_bars:
            latest = historical_bars[-1]
            if isinstance(latest, Mapping):
                return cls._subscription_bar_end(binding, latest)
        if isinstance(cached_history, Mapping):
            last_bar = cached_history.get("lastBar")
            if isinstance(last_bar, Mapping):
                return cls._subscription_bar_end(binding, last_bar)
            return cls._parse_datetime(
                cached_history.get("lastBarAt")
                or cached_history.get("last_bar_at")
                or cached_history.get("last")
            )
        return None

    @classmethod
    def _binding_has_current_processed_bar(
        cls,
        deployment: Mapping[str, Any],
        binding: Mapping[str, Any],
        *,
        now: datetime,
    ) -> bool:
        if str(binding.get("stream") or "").strip().lower() != "bars":
            return False
        processed_at = cls._processed_bar_timestamp_for_binding(deployment, binding)
        if processed_at is None:
            return False
        return not cls._bar_binding_update_due(
            binding,
            reference_at=processed_at,
            now=now,
        )

    @classmethod
    def _snapshot_has_only_open_newer_bar(
        cls,
        binding: Mapping[str, Any],
        snapshot: Mapping[str, Any] | None,
        *,
        processed_at: datetime | None,
        now: datetime,
        history_snapshot: Mapping[str, Any] | None = None,
    ) -> bool:
        if processed_at is None:
            return False
        interval = cls._timeframe_interval_delta(str(binding.get("timeframe") or ""))
        if interval is None:
            return False
        latest_at: datetime | None = None
        historical_bars = snapshot.get("historical_bars") if isinstance(snapshot, Mapping) else None
        if isinstance(historical_bars, Sequence) and not isinstance(
            historical_bars,
            (str, bytes, bytearray),
        ):
            for bar in historical_bars:
                if not isinstance(bar, Mapping):
                    continue
                candidate = cls._parse_datetime(bar.get("timestamp") or bar.get("time"))
                if candidate is None:
                    continue
                if latest_at is None or candidate > latest_at:
                    latest_at = candidate
        if latest_at is None and isinstance(history_snapshot, Mapping):
            last_bar = history_snapshot.get("lastBar")
            latest_at = cls._parse_datetime(
                last_bar.get("timestamp") or last_bar.get("time")
            ) if isinstance(last_bar, Mapping) else cls._parse_datetime(
                history_snapshot.get("lastBarAt") or history_snapshot.get("last_bar_at")
            )
        if latest_at is None:
            return False
        # Processed timestamps are closed-bar ends. The current open bar
        # starts at that boundary; a later start proves a closed bar is missing.
        closes_at = latest_at + interval
        if closes_at <= processed_at:
            return False
        if interval == timedelta(days=1):
            cme_session_close = cls._cme_daily_provider_bar_close(binding, latest_at)
            if cme_session_close is not None:
                # A Monday/holiday-session daily label can be several natural
                # days after the last processed Friday close. Only completed
                # trading sessions can establish a missing closed daily bar;
                # the calendar gap alone must not turn an open bar into lag.
                return cme_session_close > now and not cls._bar_binding_update_due(
                    binding, reference_at=processed_at, now=now
                )
        return latest_at <= processed_at and closes_at > now

    @classmethod
    def _history_snapshot_update_due(
        cls,
        binding: Mapping[str, Any],
        history_snapshot: Mapping[str, Any] | None,
        *,
        now: datetime,
    ) -> bool:
        if not isinstance(history_snapshot, Mapping):
            return False
        if int(history_snapshot.get("count") or 0) <= 0:
            return False
        latest_at = cls._parse_datetime(
            history_snapshot.get("lastBarAt") or history_snapshot.get("last_bar_at")
        )
        last_bar = history_snapshot.get("lastBar")
        if isinstance(last_bar, Mapping):
            latest_at = cls._subscription_bar_end(binding, last_bar)
        if latest_at is None:
            return False
        return cls._bar_binding_update_due(binding, reference_at=latest_at, now=now)

    def _missing_market_data_subscription_bindings(
        self,
        deployment: Mapping[str, Any],
        *,
        subscription_bindings: list[dict[str, Any]],
        snapshots: Mapping[str, Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return []
        owner_id = self._deployment_owner_id(deployment_id)
        missing: list[dict[str, Any]] = []
        for binding in subscription_bindings:
            if not isinstance(binding, Mapping):
                continue
            stream = str(binding.get("stream") or "").strip().lower()
            subscription_id = self._canonical_market_data_subscription_id(binding)
            if not stream or not subscription_id:
                continue
            snapshot = self._market_data_snapshot_for_binding(
                binding,
                snapshots=snapshots,
            )
            if not isinstance(snapshot, Mapping):
                missing.append(dict(binding))
                continue
            subscriber = self._extract_market_data_subscriber(
                snapshot,
                stream=stream,
                owner_id=owner_id,
            )
            if subscriber is None:
                missing.append(dict(binding))
        return missing

    def _recoverable_market_data_subscription_bindings(
        self,
        deployment: Mapping[str, Any],
        *,
        subscription_bindings: list[dict[str, Any]],
        snapshots: Mapping[str, Mapping[str, Any]],
        history_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return []
        owner_id = self._deployment_owner_id(deployment_id)
        now = datetime.now(timezone.utc)
        recoverable: list[dict[str, Any]] = []
        for binding in subscription_bindings:
            if not isinstance(binding, Mapping):
                continue
            stream = str(binding.get("stream") or "").strip().lower()
            subscription_id = self._canonical_market_data_subscription_id(binding)
            if not stream or not subscription_id:
                continue
            snapshot = self._market_data_snapshot_for_binding(
                binding,
                snapshots=snapshots,
            )
            if not isinstance(snapshot, Mapping):
                if (
                    stream == "bars"
                    and not self._bar_binding_market_window(
                    binding,
                    now=now,
                    )[0]
                ):
                    continue
                if self._binding_has_current_processed_bar(
                    deployment,
                    binding,
                    now=now,
                ):
                    continue
                recoverable.append(dict(binding))
                continue
            subscriber = self._extract_market_data_subscriber(
                snapshot,
                stream=stream,
                owner_id=owner_id,
            )
            if not isinstance(subscriber, Mapping):
                if (
                    stream == "bars"
                    and not self._bar_binding_market_window(
                    binding,
                    now=now,
                    )[0]
                ):
                    continue
                if self._binding_has_current_processed_bar(
                    deployment,
                    binding,
                    now=now,
                ):
                    continue
                recoverable.append(dict(binding))
                continue
            if stream != "bars":
                continue
            calendar_binding = self._binding_with_recovery_calendar(binding, snapshot, owner_id=owner_id)
            history_snapshot = (
                history_snapshots.get(subscription_id)
                if history_snapshots is not None
                else None
            )
            pushed_at = self._parse_datetime(subscriber.get("pushed_at"))
            subscribed_at = self._parse_datetime(subscriber.get("subscribed_at"))
            source_reference_at = pushed_at or subscribed_at
            source_update_due = self._bar_binding_update_due(
                calendar_binding,
                reference_at=source_reference_at,
                now=now,
            )
            history_update_due = self._history_snapshot_update_due(
                calendar_binding,
                history_snapshot if isinstance(history_snapshot, Mapping) else None,
                now=now - timedelta(seconds=_LIVE_PUSH_PROCESSING_GRACE_SECONDS),
            )
            if (
                pushed_at is None
                and history_update_due
                and source_update_due
            ) or (
                pushed_at is not None
                and source_update_due
            ) or (
                pushed_at is not None and history_update_due
            ):
                recoverable.append(dict(binding))
        return recoverable

    async def _mark_market_data_subscriptions_ensured(
        self,
        deployment: dict[str, Any],
        *,
        subscription_bindings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return deployment
        runtime_state = dict(deployment.get("runtime_state") or {})
        runtime_state["subscriptionsEnsuredAt"] = datetime.now(timezone.utc).isoformat()
        runtime_state["subscriptionOwnerId"] = self._deployment_owner_id(deployment_id)
        runtime_state["subscriptionSource"] = _MARKET_DATA_SUBSCRIPTION_SOURCE
        existing_bindings = [
            dict(item)
            for item in list(deployment.get("subscription_bindings") or [])
            if isinstance(item, Mapping)
        ]
        should_persist_bindings = not existing_bindings
        effective_bindings = existing_bindings or subscription_bindings
        updated_deployment = {
            **deployment,
            "runtime_state": runtime_state,
            "subscription_bindings": effective_bindings,
        }
        return (
            await self.repository.update_deployment_runtime(
                deployment_id,
                runtime_state=runtime_state,
                subscription_bindings=effective_bindings if should_persist_bindings else None,
            )
        ) or updated_deployment

    @staticmethod
    def _subscription_recovery_payload(
        *,
        status: str,
        reason: str | None = None,
        subscription_ids: Iterable[str] | None = None,
        cooldown_seconds: float | None = None,
        next_allowed_at: datetime | None = None,
        message: str | None = None,
        attempt_count: int | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        payload: dict[str, Any] = {
            "status": status,
            "reason": reason,
            "updatedAt": now.isoformat(),
        }
        ids = [str(item).strip() for item in (subscription_ids or []) if str(item).strip()]
        if ids:
            payload["subscriptionIds"] = ids
        if cooldown_seconds is not None:
            payload["cooldownSeconds"] = float(cooldown_seconds)
        if next_allowed_at is not None:
            payload["nextAllowedAt"] = next_allowed_at.astimezone(timezone.utc).isoformat()
        if message:
            payload["message"] = message
        if attempt_count is not None:
            payload["attemptCount"] = max(0, int(attempt_count))
        return payload

    @staticmethod
    def _subscription_recovery_state_from_deployment(
        deployment: Mapping[str, Any],
    ) -> dict[str, Any]:
        runtime_state = deployment.get("runtime_state")
        if not isinstance(runtime_state, Mapping):
            return {"status": _SUBSCRIPTION_RECOVERY_NONE}
        recovery = runtime_state.get(_SUBSCRIPTION_RECOVERY_STATE_KEY)
        if isinstance(recovery, Mapping):
            return dict(recovery)
        return {"status": _SUBSCRIPTION_RECOVERY_NONE}

    def _subscription_recovery_state_for_deployment(
        self,
        deployment: Mapping[str, Any],
    ) -> dict[str, Any]:
        deployment_id = int(deployment.get("deployment_id") or 0)
        persisted = self._subscription_recovery_state_from_deployment(deployment)
        if deployment_id <= 0:
            return persisted
        live = self._subscription_recovery_states.get(deployment_id)
        if isinstance(live, Mapping):
            return dict(live)
        return persisted

    def _set_subscription_recovery_state_memory(
        self,
        deployment_id: int,
        state: Mapping[str, Any],
    ) -> None:
        if deployment_id > 0:
            self._subscription_recovery_states[deployment_id] = dict(state)

    async def _persist_subscription_recovery_state(
        self,
        deployment: Mapping[str, Any],
        state: Mapping[str, Any],
    ) -> dict[str, Any]:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return dict(deployment)
        runtime_state = dict(deployment.get("runtime_state") or {})
        runtime_state[_SUBSCRIPTION_RECOVERY_STATE_KEY] = dict(state)
        self._set_subscription_recovery_state_memory(deployment_id, state)
        updated = await self.repository.update_deployment_runtime(
            deployment_id,
            runtime_state=runtime_state,
        )
        if updated is not None:
            return updated
        return {**dict(deployment), "runtime_state": runtime_state}

    async def synchronize_running_market_data_subscriptions(self) -> bool:
        if self._market_data_client is None:
            return True
        subscription_snapshots = await self._load_market_data_subscription_snapshots()
        snapshots_available = subscription_snapshots is not None
        snapshots = subscription_snapshots or {}
        synced = True
        for deployment in await self.repository.list_deployments():
            if str(deployment.get("status") or "").strip().lower() != "running":
                continue
            deployment_id = int(deployment.get("deployment_id") or 0)
            if deployment_id <= 0:
                continue
            try:
                projected = await self._ensure_runtime_projection(
                    dict(deployment),
                    project_events=False,
                )
                # History targets are synchronized once by the deployment
                # bootstrap. Periodic health checks only inspect live
                # subscriptions; they must not turn an incomplete cache into
                # repeated historical backfill requests.
                if not list(projected.get("subscription_bindings") or []):
                    await self._ensure_market_data_subscriptions(
                        projected,
                        raise_on_failure=True,
                        collect_history_snapshot=False,
                        force=True,
                    )
                    continue
                if snapshots_available:
                    history_snapshots = await self._load_cached_history_snapshots(
                        projected,
                        snapshots=snapshots,
                    )
                    live_subscription_rows = self._build_live_subscription_summaries(
                        projected,
                        snapshots=snapshots,
                        snapshots_available=True,
                        history_snapshots=history_snapshots,
                    )
                    await self._wake_runtime_for_unprocessed_live_pushes(
                        projected,
                        live_subscription_rows,
                    )
                    # Presence and a recent processed timestamp do not prove
                    # the live transport is still advancing. Repair stale
                    # bindings before the current-data fast path can skip them.
                    self._trigger_missing_market_data_subscription_recovery(
                        projected,
                        snapshots=snapshots,
                        history_snapshots=history_snapshots,
                    )
                    if not self._recoverable_market_data_subscription_bindings(
                        projected,
                        subscription_bindings=list(projected.get("subscription_bindings") or []),
                        snapshots=snapshots,
                        history_snapshots=history_snapshots,
                    ) and self._deployment_market_data_subscriptions_current(
                        projected,
                        snapshots=snapshots,
                        history_snapshots=history_snapshots,
                    ):
                        recovery_state = self._subscription_recovery_state_for_deployment(
                            projected
                        )
                        recovery_status = str(
                            recovery_state.get("status") or _SUBSCRIPTION_RECOVERY_NONE
                        ).strip()
                        if recovery_status not in {
                            _SUBSCRIPTION_RECOVERY_NONE,
                            _SUBSCRIPTION_RECOVERY_RECOVERED,
                        }:
                            recovery_task = self._subscription_recovery_tasks.get(deployment_id)
                            if recovery_task is not None and not recovery_task.done():
                                continue
                            # A live stream can be current while compiler-required
                            # history is still warming. Preserve its retry budget
                            # until coverage, rather than just transport, recovers.
                            history_pending = any(
                                str(state.get("reason") or "").startswith("feature_history_")
                                for state in (
                                    recovery_state,
                                    self._subscription_recovery_state_from_deployment(projected),
                                )
                            )
                            if history_pending and not await self._ensure_workflow_history_coverage(
                                projected, warm_if_missing=False
                            ):
                                self._queue_market_data_subscription_recovery(
                                    projected, force_existing=False
                                )
                                continue
                            subscription_ids = [
                                subscription_id
                                for binding in list(
                                    projected.get("subscription_bindings") or []
                                )
                                if isinstance(binding, Mapping)
                                for subscription_id in [
                                    self._canonical_market_data_subscription_id(binding)
                                ]
                                if subscription_id
                            ]
                            projected = await self._persist_subscription_recovery_state(
                                projected,
                                self._subscription_recovery_payload(
                                    status=_SUBSCRIPTION_RECOVERY_RECOVERED,
                                    reason="periodic_snapshot_confirmed_current",
                                    subscription_ids=subscription_ids,
                                ),
                            )
                            await self._wake_deployment_runtime_for_pending_cached_bars(
                                projected
                            )
                            await self._publish_runtime_update(
                                projected,
                                reason="subscription_recovery_confirmed",
                            )
                        continue
                if snapshots_available:
                    continue
                # Snapshot availability is an observability signal, not proof
                # that a persisted subscription is missing.  Force-restarting
                # every binding here turns a slow snapshot endpoint into a
                # deployment-wide subscription outage.  Keep existing
                # bindings untouched and retry inspection on the next check.
                synced = False
            except asyncio.CancelledError:
                raise
            except Exception:
                synced = False
                LOGGER.exception(
                    "Failed to synchronize market-data subscriptions for Strategy Spec deployment %s",
                    deployment_id,
                )
        return synced

    async def seconds_until_next_market_data_subscription_check(
        self,
        *,
        default_delay_seconds: float,
        min_delay_seconds: float = 1.0,
        max_delay_seconds: float = 900.0,
    ) -> float:
        """Return the next due-time for subscription checks from deployment state.

        This is intentionally timeframe-driven: callers should sleep until the
        next expected bar/check boundary instead of polling at a fixed cadence.
        """
        default_delay = max(float(min_delay_seconds), float(default_delay_seconds))
        max_delay = max(float(min_delay_seconds), float(max_delay_seconds))
        fallback_delay = min(default_delay, max_delay)
        try:
            deployments = await self.repository.list_deployments()
        except Exception:
            LOGGER.exception("Failed to load deployments while scheduling market-data subscription check")
            return fallback_delay
        now = datetime.now(timezone.utc)
        delays: list[float] = []
        for deployment in deployments:
            if str(deployment.get("status") or "").strip().lower() != "running":
                continue
            recovery_state = self._subscription_recovery_state_for_deployment(deployment)
            next_allowed_at = self._parse_datetime(recovery_state.get("nextAllowedAt"))
            if next_allowed_at is not None and next_allowed_at > now:
                # A failed recovery is persisted across service restarts.  Do
                # not fall through to the one-second "no bar timestamp" path,
                # which would otherwise re-poll the market-data snapshot until
                # that persisted retry deadline has elapsed.
                delays.append(
                    max(
                        float(min_delay_seconds),
                        (next_allowed_at - now).total_seconds(),
                    )
                )
                continue
            runtime_state = deployment.get("runtime_state")
            runtime_state_map = runtime_state if isinstance(runtime_state, Mapping) else {}
            cooldown_delay = self._subscription_check_cooldown_delay(
                deployment,
                now=now,
            )
            for binding in list(deployment.get("subscription_bindings") or []):
                if not isinstance(binding, Mapping):
                    continue
                if str(binding.get("stream") or "").strip().lower() != "bars":
                    continue
                interval = self._timeframe_interval_delta(str(binding.get("timeframe") or ""))
                if interval is None:
                    delays.append(float(min_delay_seconds))
                    continue
                reference_at = self._processed_bar_timestamp_for_binding(
                    deployment,
                    binding,
                )
                if reference_at is None:
                    reference_at = (
                        self._parse_datetime(runtime_state_map.get("subscriptionsEnsuredAt"))
                        or self._parse_datetime(deployment.get("last_heartbeat_at"))
                        or self._parse_datetime(deployment.get("started_at"))
                    )
                if reference_at is None:
                    delays.append(float(min_delay_seconds))
                    continue
                due_at = reference_at + interval
                delay = (due_at - now).total_seconds()
                if delay <= 0.0 and cooldown_delay is not None:
                    delay = cooldown_delay
                delays.append(max(float(min_delay_seconds), delay))
        if not delays:
            return fallback_delay
        return min(max_delay, max(float(min_delay_seconds), min(delays)))

    def _subscription_check_cooldown_delay(
        self,
        deployment: Mapping[str, Any],
        *,
        now: datetime,
    ) -> float | None:
        recovery_state = self._subscription_recovery_state_for_deployment(deployment)
        next_allowed_at = self._parse_datetime(recovery_state.get("nextAllowedAt"))
        if next_allowed_at is not None and next_allowed_at > now:
            return max(0.0, (next_allowed_at - now).total_seconds())
        runtime_state = deployment.get("runtime_state")
        if not isinstance(runtime_state, Mapping):
            return None
        ensured_at = self._parse_datetime(runtime_state.get("subscriptionsEnsuredAt"))
        if ensured_at is None:
            return None
        cooldown_seconds = self._market_data_subscription_recovery_interval_seconds(deployment)
        next_due_at = ensured_at + timedelta(seconds=cooldown_seconds)
        if next_due_at <= now:
            return None
        return max(0.0, (next_due_at - now).total_seconds())

    async def synchronize_running_risk_spec_runtime(self) -> bool:
        if self._risk_client is None:
            return True
        deployments = await self.repository.list_deployments()
        # Each registration belongs to a distinct persisted deployment. Bound
        # peer pressure while avoiding a full serial chain of qualification,
        # readiness and registration roundtrips within the reload request.
        concurrency = asyncio.Semaphore(4)

        async def synchronize(deployment):
            if str(deployment.get("status") or "").strip().lower() != "running":
                return True
            deployment_id = int(deployment.get("deployment_id") or 0)
            if deployment_id <= 0:
                return True
            try:
                # Risk recovery uses the persisted deployment and effective
                # SPEC, just like active_risk_runtime_records_for_symbol. A
                # stale display projection must not gate registration or write
                # a new strategy heartbeat during dependency recovery.
                projected = dict(deployment)
                version_id = self._coerce_int(projected.get("version_id"))
                if version_id is None:
                    return True
                async with concurrency:
                    bundle = await self._get_version_bundle_or_raise(version_id)
                    await self._register_risk_spec_runtime(
                        deployment=projected,
                        bundle=bundle,
                        record_event=False,
                    )
                return True
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception(
                    "Failed to synchronize Risk spec runtime for Strategy Spec deployment %s",
                    deployment_id,
                )
                return False

        tasks = [asyncio.create_task(synchronize(deployment)) for deployment in deployments]
        try:
            return all(await asyncio.gather(*tasks))
        finally:
            # Caller/worker cancellation must not leave registrations running
            # after this replay has reported failure or been abandoned.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @classmethod
    def _should_resume_deployment(cls, deployment: Mapping[str, Any]) -> bool:
        status = str(deployment.get("status") or "").strip().lower()
        return status in {"starting", "running"}

    async def _get_version_bundle_or_raise(self, version_id: int) -> StrategyPackageBundle:
        bundle = await self.repository.get_version_bundle(version_id)
        if bundle is None:
            raise KeyError("version not found")
        return bundle

    async def get_version_risk_ee_editable(
        self,
        version_id: int,
    ) -> StrategySpecRiskEEEditablePayload:
        bundle = await self._get_version_bundle_or_raise(version_id)
        effective = self._runtime_rule_payload_from_spec(
            bundle.normalized_spec, universe=bundle.manifest.universe_spec
        )
        return self._runtime_rule_editable(effective)

    async def resolve_version_risk_ee_editable(
        self,
        version_id: int,
        editable: StrategySpecRiskEEEditablePayload,
    ) -> StrategySpecRiskEESpecPayload:
        bundle = await self._get_version_bundle_or_raise(version_id)
        base = self._runtime_rule_payload_from_spec(
            bundle.normalized_spec, universe=bundle.manifest.universe_spec
        )
        resolved = self._apply_editable_runtime_rules(base, editable)
        validation = self._validate_runtime_rule_payload(
            bundle.normalized_spec,
            resolved,
        )
        if not validation.ok:
            raise ValueError(
                "; ".join(
                    f"{issue.path}: {issue.message}" if issue.path else issue.message
                    for issue in validation.issues
                )
            )
        return resolved

    @staticmethod
    def _pick_deployment_default_fields(payload: Mapping[str, Any] | None) -> dict[str, Any]:
        if not payload:
            return {}
        result: dict[str, Any] = {}
        for key in ("deploymentDefaults", "runtimeOverrideDefaults"):
            value = payload.get(key)
            if isinstance(value, Mapping):
                result[key] = dict(value)
        return result

    def _build_deployment_detail_bundle(
        self, bundle: StrategyPackageBundle
    ) -> StrategySpecDeploymentDetailBundle:
        # Select before serializing: compiled workflow/graphs can be large and
        # are not part of this compact presentation projection.
        manifest = bundle.manifest.model_dump(by_alias=True, exclude_none=True,
            include={"schema_version", "package_type", "deploymentDefaults", "runtimeOverrideDefaults"})
        release_metadata = bundle.release_metadata.model_dump(by_alias=True, exclude_none=True,
            include={"bundle_version", "schema_version", "package_key", "version_label", "spec_hash",
                     "deploymentDefaults", "runtimeOverrideDefaults"})
        normalized_spec = bundle.normalized_spec.model_dump(by_alias=True, exclude_none=True,
            include={"api_version", "kind", "metadata", "spec_hash"})
        metadata = (
            normalized_spec.get("metadata")
            if isinstance(normalized_spec.get("metadata"), Mapping)
            else {}
        )
        compact_normalized_spec = {
            "apiVersion": normalized_spec.get("apiVersion"),
            "kind": normalized_spec.get("kind"),
            "metadata": metadata,
            "specHash": normalized_spec.get("specHash"),
        }
        return StrategySpecDeploymentDetailBundle(
            manifest={
                "schemaVersion": manifest.get("schemaVersion"),
                "packageType": manifest.get("packageType"),
                **self._pick_deployment_default_fields(manifest),
            },
            normalizedSpec={key: value for key, value in compact_normalized_spec.items() if value is not None},
            compiledSpec=self._pick_deployment_default_fields(bundle.compiled_spec),
            uiLayout=self._pick_deployment_default_fields(bundle.ui_layout),
            compileDiagnostics={},
            simulationSummary={},
            releaseMetadata={
                key: value
                for key, value in {
                    "bundleVersion": release_metadata.get("bundleVersion"),
                    "schemaVersion": release_metadata.get("schemaVersion"),
                    "packageKey": release_metadata.get("packageKey"),
                    "versionLabel": release_metadata.get("versionLabel"),
                    "specHash": release_metadata.get("specHash"),
                    **self._pick_deployment_default_fields(release_metadata),
                }.items()
                if value is not None
            },
            compatibilityReports=[],
        )

    @staticmethod
    def _build_invalid_stored_spec_summary(
        deployment: Mapping[str, Any], errors: list[dict[str, Any]], raw: Mapping[str, Any]
    ) -> StrategySpecRiskEESummaryResponse:
        normalized = raw.get("normalizedSpec")
        spec = normalized if isinstance(normalized, Mapping) else {}
        projection = spec.get("strategyV3Projection")
        projection = projection if isinstance(projection, Mapping) else {}
        lifecycle = projection.get("exitLifecycle")
        lifecycle = lifecycle if isinstance(lifecycle, Mapping) else {}
        rules = lifecycle.get("rules")
        enabled_main = [
            row for row in rules
            if isinstance(row, Mapping)
            and row.get("enabled", True) is True
            and row.get("semantic") in {
                "protection.staged", "trailing_stop.atr", "profit_giveback.percent"
            }
        ] if isinstance(rules, list) else []
        issues: list[StrategySpecRuntimeRuleIssue] = []
        for error in errors:
            path = ".".join(str(part) for part in error.get("loc", ()))
            message = str(error.get("msg") or "Invalid stored Strategy Spec")
            if path.endswith("exitLifecycle") and len(enabled_main) > 1:
                path = "normalizedSpec.strategyV3Projection.exitLifecycle.rules"
                names = ", ".join(
                    f"{row.get('ruleId')} ({row.get('semantic')})" for row in enabled_main
                )
                message = (
                    f"Multiple main protection rules are enabled: {names}. "
                    "Disable all but one, save a new strategy version, and update the deployment."
                )
            issues.append(StrategySpecRuntimeRuleIssue(
                severity="error", path=path, message=message,
            ))
        return StrategySpecRiskEESummaryResponse(
            deploymentId=int(deployment["deployment_id"]),
            deploymentVersion=int(deployment.get("deployment_version") or 1),
            versionId=int(deployment["version_id"]),
            specHash=spec.get("specHash"),
            source="base_spec",
            supportsHotReload=False,
            requiresDeploymentUpdate=True,
            display={
                "risk": StrategySpecRuntimeRuleDisplaySection(
                    title="Risk", status="invalid stored spec", lines=[]
                ),
                "exitEngine": StrategySpecRuntimeRuleDisplaySection(
                    title="Exit Engine", status="invalid stored spec", lines=[]
                ),
            },
            editable=StrategySpecRiskEEEditablePayload(
                risk=StrategySpecRiskEditableFields(), ee=StrategySpecEEEditableFields()
            ),
            validation=StrategySpecRiskEEValidationResponse(ok=False, issues=issues),
        )

    @classmethod
    def _build_invalid_stored_spec_bundle(
        cls, raw: Mapping[str, Any]
    ) -> StrategySpecDeploymentDetailBundle:
        manifest = raw.get("manifest") if isinstance(raw.get("manifest"), Mapping) else {}
        spec = raw.get("normalizedSpec") if isinstance(raw.get("normalizedSpec"), Mapping) else {}
        metadata = spec.get("metadata") if isinstance(spec.get("metadata"), Mapping) else {}
        release = raw.get("releaseMetadata") if isinstance(raw.get("releaseMetadata"), Mapping) else {}
        return StrategySpecDeploymentDetailBundle(
            manifest={
                "schemaVersion": manifest.get("schemaVersion"),
                "packageType": manifest.get("packageType"),
                **cls._pick_deployment_default_fields(manifest),
            },
            normalizedSpec={
                key: value for key, value in {
                    "apiVersion": spec.get("apiVersion"),
                    "kind": spec.get("kind"),
                    "metadata": dict(metadata),
                    "specHash": spec.get("specHash"),
                }.items() if value is not None
            },
            releaseMetadata={
                key: value for key, value in {
                    "bundleVersion": release.get("bundleVersion"),
                    "schemaVersion": release.get("schemaVersion"),
                    "packageKey": release.get("packageKey"),
                    "versionLabel": release.get("versionLabel"),
                    "specHash": release.get("specHash"),
                }.items() if value is not None
            },
        )

    def _resolve_deployment_symbol(
        self,
        bundle: StrategyPackageBundle,
        symbol_override: str | None,
    ) -> str | None:
        override = (symbol_override or "").strip()
        market = getattr(bundle.normalized_spec, "crypto_market", None)
        if market is not None:
            if override and override.upper() != market.execution_symbol:
                raise ValueError("crypto_strategy_symbol_override_forbidden")
            return market.execution_symbol
        if override:
            return override
        subscriptions = bundle.normalized_spec.data_subscription_spec.subscriptions
        if subscriptions:
            symbol = str(subscriptions[0].symbol or "").strip().upper()
            if symbol:
                return symbol
        manifest_symbols = bundle.manifest.universe_spec.get("symbols", [])
        first_symbol = (
            manifest_symbols[0] if isinstance(manifest_symbols, list) and manifest_symbols else ""
        )
        manifest_symbol = str(first_symbol or "").strip().upper()
        return manifest_symbol or None

    def _build_subscription_bindings(
        self,
        bundle: StrategyPackageBundle,
        deployment: dict[str, Any] | None = None,
        *,
        symbol_override: str | None = None,
    ) -> list[dict[str, Any]]:
        symbol = self._resolve_deployment_symbol(
            bundle,
            symbol_override if symbol_override is not None else deployment.get("symbol_override") if deployment else None,
        )
        wiring = bundle.normalized_spec.execution_wiring_spec
        market = getattr(bundle.normalized_spec, "crypto_market", None)
        bindings: list[dict[str, Any]] = []
        for item in bundle.normalized_spec.data_subscription_spec.subscriptions:
            resolved_symbol = symbol or str(item.symbol or "").strip().upper()
            binding_stream = "latest_price" if item.stream == "ticker" else item.stream
            timeframe = _normalize_runtime_timeframe(item.timeframe) if item.stream == "bars" else item.timeframe
            if item.stream == "bars":
                require_fixed_bar_timeframe_seconds(item.timeframe)
                topic = wiring.bars_topic_template.format(symbol=resolved_symbol, timeframe=timeframe or "unknown")
                cache_key = wiring.bars_cache_key_template.format(symbol=resolved_symbol, timeframe=timeframe or "unknown")
            elif item.stream == "latest_price":
                topic = wiring.latest_price_topic_template.format(symbol=resolved_symbol)
                cache_key = wiring.latest_price_cache_key_template.format(symbol=resolved_symbol)
            elif item.stream == "ticker":
                topic = wiring.latest_price_topic_template.format(symbol=resolved_symbol)
                cache_key = wiring.latest_price_cache_key_template.format(symbol=resolved_symbol)
            elif item.stream == "dom":
                topic = wiring.dom_topic_template.format(symbol=resolved_symbol)
                cache_key = wiring.dom_cache_key_template.format(symbol=resolved_symbol)
            else:
                topic = f"{wiring.market_data_topic_prefix}.{item.stream}.{resolved_symbol}"
                cache_key = f"{wiring.market_data_cache_key_prefix}:{item.stream}:{resolved_symbol}"
            bindings.append(
                {
                    "subscriptionId": build_subscription_item_id(
                        binding_stream,
                        resolved_symbol,
                        timeframe,
                    ),
                    "symbol": resolved_symbol,
                    "stream": binding_stream,
                    "timeframe": timeframe,
                    "historyLookback": item.history_lookback,
                    "realtimeRequired": item.realtime_required,
                    "topic": topic,
                    "cacheKey": cache_key,
                    "metadata": item.metadata,
                    **({
                        "secType": market.instrument.asset_class,
                        "exchange": market.instrument.venue,
                        "currency": market.instrument.settlement_currency,
                        "expectedNativeInstrumentId": market.native_instrument_id,
                        "contractIdentity": {
                            "symbol": market.execution_symbol,
                            "instrumentId": market.instrument.instrument_id,
                            "localSymbol": market.native_instrument_id,
                            "secType": market.instrument.asset_class,
                            "exchange": market.instrument.venue,
                            "currency": market.instrument.settlement_currency,
                        },
                    } if market is not None else {}),
                }
            )
        return bindings

    def _build_history_cache_targets(
        self,
        bundle: StrategyPackageBundle,
        deployment: Mapping[str, Any],
    ) -> list[MarketDataHistoryCacheTarget]:
        manifest = getattr(bundle, "manifest", None)
        normalized_spec = getattr(bundle, "normalized_spec", None)
        data_subscription_spec = getattr(normalized_spec, "data_subscription_spec", None)
        subscriptions = getattr(data_subscription_spec, "subscriptions", None)
        if manifest is None or normalized_spec is None or subscriptions is None:
            return []
        symbol_override = self._string_or_none(deployment.get("symbol_override"))
        resolved_primary_symbol = self._resolve_deployment_symbol(bundle, symbol_override)
        deployment_id = int(deployment.get("deployment_id") or 0)
        package_id = int(deployment.get("package_id") or 0)
        version_id = int(deployment.get("version_id") or 0)
        package_key = str(getattr(manifest, "package_key", "") or "").strip()
        release_metadata = getattr(bundle, "release_metadata", None)
        spec_hash = str(
            getattr(normalized_spec, "spec_hash", None)
            or getattr(release_metadata, "spec_hash", None)
            or ""
        ).strip()
        workflow = self._build_workflow_definition(bundle, dict(deployment))
        workflow_nodes = list(getattr(workflow, "nodes", []) or [])
        range_end = datetime.now(timezone.utc)
        targets: list[MarketDataHistoryCacheTarget] = []
        seen: set[tuple[str, str]] = set()
        for item in subscriptions:
            if item.stream != "bars":
                continue
            symbol = str(resolved_primary_symbol or item.symbol or "").strip().upper()
            timeframe = str(item.timeframe or "").strip()
            if not symbol or not timeframe:
                continue
            key = (symbol, _normalize_runtime_timeframe(timeframe))
            if key in seen:
                continue
            seen.add(key)
            metadata = dict(item.metadata or {})
            normalized_timeframe = _normalize_runtime_timeframe(timeframe)
            history_requirement = HistoryRequirement()
            configured_lookback = 500
            for node in workflow_nodes:
                if str(getattr(node, "type", "") or "").strip().lower() not in {
                    "input.market_bars",
                    "source.market_bars",
                }:
                    continue
                node_config = dict(getattr(node, "config", None) or {})
                node_symbol = str(
                    node_config.get("symbol")
                    or getattr(workflow.execution_profile, "symbol", None)
                    or ""
                ).strip().upper()
                node_timeframe = _normalize_runtime_timeframe(
                    node_config.get("timeframe")
                    or getattr(workflow.execution_profile, "timeframe", None)
                )
                if node_symbol != symbol or node_timeframe != normalized_timeframe:
                    continue
                try:
                    configured_lookback = max(
                        configured_lookback,
                        int(node_config.get("lookbackBars") or 500),
                    )
                except (TypeError, ValueError):
                    pass
                history_requirement = history_requirement.union(
                    self._workflow_required_history_for_node(workflow, node.node_id)
                )
            interval = self._timeframe_interval_delta(timeframe)
            if interval is not None:
                lookback_bars = max(
                    configured_lookback,
                    history_requirement.bar_warmup,
                    50,
                )
                range_start = range_end - self._history_window_delta_for_bars(
                    lookback_bars=lookback_bars,
                    interval=interval,
                )
                if history_requirement.has_calendar_windows:
                    range_start = min(
                        range_start,
                        HistoryCoveragePlanner.conservative_start(
                            range_end,
                            history_requirement,
                            bar_interval_seconds=max(int(interval.total_seconds()), 1),
                        ),
                    )
                metadata.update(
                    {
                        "startTime": range_start.isoformat(),
                        "endTime": range_end.isoformat(),
                        "historyRequirement": history_requirement.as_dict(),
                        "configuredLookbackBars": configured_lookback,
                    }
                )
            metadata.update(
                {
                    "deploymentId": deployment_id,
                    "packageId": package_id,
                    "versionId": version_id,
                    "packageKey": package_key,
                    "specHash": spec_hash,
                    "historyLookback": item.history_lookback,
                }
            )
            targets.append(
                MarketDataHistoryCacheTarget(
                    symbol=symbol,
                    timeframe=timeframe,
                    source=_MARKET_DATA_SUBSCRIPTION_SOURCE,
                    strategy_id=f"spec-deployment:{deployment_id}" if deployment_id else None,
                    subscription_id=build_subscription_item_id(
                        item.stream,
                        symbol,
                        item.timeframe,
                    ),
                    metadata=metadata,
                )
            )
        return targets

    def _workflow_required_history_for_node(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        node_id: str,
    ) -> HistoryRequirement:
        typed_resolver = getattr(self._workflow_engine, "_required_history_for_node", None)
        if callable(typed_resolver):
            try:
                return HistoryRequirement.coerce(typed_resolver(workflow, node_id))
            except (AttributeError, TypeError, ValueError):
                # Compatibility for legacy/imported workflow shapes that do
                # not yet expose the typed edge graph.
                pass
        legacy_resolver = getattr(self._workflow_engine, "_required_lookback_for_node", None)
        if callable(legacy_resolver):
            try:
                return HistoryRequirement.bars(max(int(legacy_resolver(workflow, node_id)), 0))
            except (AttributeError, TypeError, ValueError):
                pass
        return HistoryRequirement()

    async def _sync_history_cache_targets(
        self,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle | None = None,
        *,
        clear: bool = False,
        wait_for_warm: bool = False,
    ) -> None:
        if self._market_data_client is None:
            return
        sync_targets = getattr(self._market_data_client, "sync_history_cache_targets", None)
        if sync_targets is None:
            return
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return
        targets: list[MarketDataHistoryCacheTarget] = []
        if not clear:
            version_id = deployment.get("version_id")
            if bundle is None and version_id is None:
                return
            active_bundle = bundle or await self._get_version_bundle_or_raise(
                int(version_id)
            )
            targets = self._build_history_cache_targets(active_bundle, deployment)
        request = MarketDataHistoryCacheSyncRequest(
            owner_id=self._deployment_owner_id(deployment_id),
            remove_missing=True,
            # Despite the legacy field name, Market Data returns immediately;
            # True schedules its direct historical query in the background.
            # False only registers the target and leaves an empty Redis cache.
            wait_for_warm=wait_for_warm,
            targets=targets,
        )
        try:
            await asyncio.wait_for(
                sync_targets(request),
                timeout=_MARKET_DATA_HISTORY_CACHE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            LOGGER.warning(
                "Timed out syncing Strategy Spec history cache targets",
                extra={"deployment_id": deployment_id, "target_count": len(targets)},
            )
        except MarketDataServiceResponseError as exc:
            if exc.status_code == 404:
                LOGGER.warning(
                    "Market data history cache sync endpoint is unavailable",
                    extra={"deployment_id": deployment_id, "target_count": len(targets)},
                )
                return
            LOGGER.exception(
                "Failed to sync Strategy Spec history cache targets",
                extra={"deployment_id": deployment_id, "target_count": len(targets)},
            )
        except Exception:
            LOGGER.exception(
                "Failed to sync Strategy Spec history cache targets",
                extra={"deployment_id": deployment_id, "target_count": len(targets)},
            )

    async def _ensure_workflow_history_coverage(
        self,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle | None = None,
        *,
        warm_if_missing: bool = True,
    ) -> bool:
        """Repair feature history independently of healthy realtime subscriptions.

        Called from the existing recovery task, so its in-flight deduplication
        and persisted cooldown also bound failed/partial history warm attempts.
        A successful sync request is NOT proof that feature coverage is ready.
        """
        active_bundle = bundle or await self._get_version_bundle_or_raise(
            int(deployment["version_id"])
        )
        workflow = self._build_workflow_definition(active_bundle, dict(deployment))
        required_node_ids = {
            node.node_id
            for node in list(getattr(workflow, "nodes", []) or [])
            if str(node.type or "").strip().lower()
            in {"input.market_bars", "source.market_bars"}
        }
        if not required_node_ids:
            return True
        inputs = await self._build_workflow_runtime_inputs(
            workflow=workflow,
            deployment=deployment,
            end_at=datetime.now(timezone.utc),
            history_coverage_only=True,
        )
        if required_node_ids.issubset(inputs):
            return True
        if not warm_if_missing:
            return False
        # Keep ALL owner targets: sync uses remove_missing=True. The target
        # builder retains compiler-derived bounded windows and symbol overrides;
        # Market Data merges owner demands and deduplicates active target warms.
        await self._sync_history_cache_targets(
            deployment, active_bundle, wait_for_warm=True
        )
        return False

    async def _startup_waits_for_next_session(self, deployment, bundle, now: datetime) -> bool:
        """Recognize a warmed cache at the exact close without dispatching a stale bar."""
        bindings = [b for b in deployment.get("subscription_bindings") or [] if b.get("stream") == "bars"]
        if not bindings:
            return False
        owner = self._deployment_owner_id(int(deployment["deployment_id"]))
        snapshots = await self._load_market_data_subscription_snapshots_for_bindings(
            bindings, owner_id=owner, cache_ttl_seconds=0,
        )
        clocks = {}
        for binding in bindings:
            sid = self._canonical_market_data_subscription_id(binding)
            snapshot = (snapshots or {}).get(sid)
            if (not sid or not snapshot or snapshot.get("subscription_id") != sid
                    or str(snapshot.get("sec_type") or "").upper() not in {"STK", "ETF"}
                    or not snapshot.get("exchange")):
                return False
            # Validate this owner's exact bar stream against the current adapter
            # identity. A persisted binding may be missing or carry an older one.
            qualified = self._binding_with_recovery_calendar(
                {"symbol": binding.get("symbol"), "timeframe": binding.get("timeframe"), "stream": "bars"},
                snapshot, owner_id=owner,
            )
            if not qualified.get("contractIdentity"):
                return False
            opened, next_open = self._bar_binding_market_window(qualified, now=now)
            if opened or next_open is None or next_open <= now:
                return False
            clocks[sid] = (qualified, next_open)
        workflow = self._build_workflow_definition(bundle, dict(deployment))
        inputs = await self._build_workflow_runtime_inputs(
            workflow=workflow, deployment=deployment, end_at=now, history_coverage_only=True,
        )
        issues = self._workflow_market_input_issues(
            workflow=workflow, deployment=deployment, workflow_inputs=inputs, evaluation_at=now,
        )
        if not issues:
            return False
        for issue in issues:
            sid = issue.get("subscriptionId")
            if not sid or sid not in clocks or issue.get("reason") != "stale_required_market_bars":
                return False
            binding, next_open = clocks[sid]
            last = datetime.fromisoformat(issue["latestBarEndAt"])
            before, _ = self._bar_binding_market_window(binding, now=last - timedelta(microseconds=1))
            after, following = self._bar_binding_market_window(binding, now=last)
            if not before or after or following != next_open:
                return False
        return True

    async def _wait_for_startup_history_ready(
        self,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle,
    ) -> None:
        # Read the exact strategy inputs first. The shared warmer's status can
        # include broader owner ranges and is not this strategy's admission
        # evidence. The normal builder and issue checker retain all compiler
        # coverage and live freshness checks, before any signal calculation.
        async def cached_inputs_ready():
            workflow = self._build_workflow_definition(bundle, dict(deployment))
            evaluation_at = datetime.now(timezone.utc)
            available_inputs = await self._build_workflow_runtime_inputs(
                workflow=workflow, deployment=deployment, end_at=evaluation_at)
            return not self._workflow_market_input_issues(
                workflow=workflow, workflow_inputs=available_inputs,
                deployment=deployment, evaluation_at=evaluation_at)
        if await cached_inputs_ready():
            return
        status_reader = getattr(self._market_data_client, "list_history_cache_status", None)
        targets = self._build_history_cache_targets(bundle, deployment)
        target_keys = {
            (target.symbol.strip().upper(), _normalize_runtime_timeframe(target.timeframe))
            for target in targets
        }
        if status_reader is not None and target_keys:
            from .history_events import history_checks, history_subject
            try:
                async for _ in history_checks(
                    self._redis_manager,
                    {history_subject(symbol, timeframe) for symbol, timeframe in target_keys},
                    _DEPLOYMENT_STARTUP_HISTORY_TIMEOUT_SECONDS,
                    signals=getattr(self, "_history_change_signals", None),
                ):
                    if await cached_inputs_ready():
                        break
                    try:
                        rows = await asyncio.wait_for(
                            status_reader(),
                            timeout=_MARKET_DATA_HISTORY_CACHE_TIMEOUT_SECONDS,
                        )
                    except Exception as exc:
                        # The control-plane status endpoint can be busy while
                        # committed bars are usable. Admit only through the
                        # same feature coverage and freshness checks as a
                        # normal live evaluation; never infer ready from HTTP.
                        cached_workflow = self._build_workflow_definition(bundle, dict(deployment))
                        cached_at = datetime.now(timezone.utc)
                        cached_inputs = await self._build_workflow_runtime_inputs(
                            workflow=cached_workflow, deployment=deployment, end_at=cached_at)
                        cached_issues = self._workflow_market_input_issues(
                            workflow=cached_workflow, workflow_inputs=cached_inputs,
                            deployment=deployment, evaluation_at=cached_at)
                        if not cached_issues:
                            break
                        raise RuntimeError(
                            f"startup_history_cache_status_unavailable: {exc}"
                        ) from exc
                    statuses = {
                        (
                            str(row.get("symbol") or "").strip().upper(),
                            _normalize_runtime_timeframe(row.get("timeframe")),
                        ): row
                        for row in rows
                        if isinstance(row, Mapping)
                    }
                    matched = [statuses.get(key) for key in target_keys]
                    failures = [
                        dict(row)
                        for row in matched
                        if isinstance(row, Mapping)
                        and str(row.get("status") or "").strip().lower()
                        in {"error", "failed"}
                    ]
                    if failures:
                        raise RuntimeError(
                            "startup_history_cache_failed: "
                            + json.dumps(failures, separators=(",", ":"), default=str)
                        )
                    if matched and all(
                        isinstance(row, Mapping)
                        and str(row.get("status") or "").strip().lower() == "ready"
                        for row in matched
                    ):
                        break
                else:
                    raise RuntimeError("startup_history_cache_change_transport_unavailable")
            except TimeoutError as exc:
                raise RuntimeError("startup_history_cache_warm_timeout") from exc

        # Validate feature-level coverage once after the cache warmer finishes.
        # Re-running the workflow input builder cannot create missing history
        # and previously emitted duplicate warnings every 500 ms.
        workflow = self._build_workflow_definition(bundle, dict(deployment))
        evaluation_at = datetime.now(timezone.utc)
        workflow_inputs = await self._build_workflow_runtime_inputs(
            workflow=workflow,
            deployment=deployment,
            end_at=evaluation_at,
        )
        issues = self._workflow_market_input_issues(
            workflow=workflow,
            workflow_inputs=workflow_inputs,
            deployment=deployment,
            evaluation_at=evaluation_at,
        )
        if issues:
            raise RuntimeError(
                "startup_history_cache_not_ready: "
                + json.dumps(issues, separators=(",", ":"), default=str)
            )

    def _build_runtime_state(
        self,
        bundle: StrategyPackageBundle,
        *,
        deployment_id: int | None,
        run_id: str | None,
        status: str,
        symbol_override: str | None,
        runtime_profile_key: str,
        subscription_bindings: list[dict[str, Any]],
        started_at: str | None = None,
        last_heartbeat_at: str | None = None,
        existing_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = dict(existing_state or {})
        nodes = bundle.normalized_spec.stage_graph_spec.nodes
        signal_nodes = [node.node_id for node in nodes if node.enabled]
        risk_rules = bundle.normalized_spec.risk_management_spec
        symbol = self._resolve_deployment_symbol(bundle, symbol_override)
        state.update({
            "deploymentId": deployment_id,
            "runId": run_id,
            "status": status,
            "runtimeProfileKey": runtime_profile_key,
            "specHash": bundle.release_metadata.spec_hash,
            "symbol": symbol,
            "stageNodeCount": len(nodes),
            "signalNodeIds": signal_nodes,
            "subscriptionBindingCount": len(subscription_bindings),
            "subscriptionIds": [item["subscriptionId"] for item in subscription_bindings],
            "riskRuleCount": (
                len(risk_rules.strategy_rules)
                + len(risk_rules.asset_rules)
                + len(risk_rules.global_rules)
            ),
            "startedAt": started_at,
            "lastHeartbeatAt": last_heartbeat_at,
        })
        if isinstance(bundle.normalized_spec, StrategySpecDocument):
            state["primaryTimeframe"] = _resolve_spec_primary_timeframe(bundle)
        return state

    async def _ensure_runtime_task(self, deployment_id: int) -> None:
        async with self._task_lock:
            existing = self._deployment_tasks.get(deployment_id)
            if existing is None or existing.done():
                self._deployment_wakeup_events.setdefault(deployment_id, asyncio.Event())
                self._deployment_run_locks.setdefault(deployment_id, asyncio.Lock())
                self._deployment_tasks[deployment_id] = asyncio.create_task(
                    self._run_deployment_loop(deployment_id)
                )
            bar_existing = self._deployment_bar_wakeup_tasks.get(deployment_id)
            if (
                self._redis_manager is not None
                and hasattr(self._redis_manager, "get_pubsub_client")
                and (bar_existing is None or bar_existing.done())
            ):
                self._deployment_bar_wakeup_tasks[deployment_id] = asyncio.create_task(
                    self._run_deployment_bar_wakeup_loop(deployment_id)
                )

    async def _ensure_startup_bootstrap_task(self, deployment_id: int) -> None:
        async with self._task_lock:
            existing = self._deployment_startup_tasks.get(deployment_id)
            if existing is not None and not existing.done():
                return
            self._deployment_startup_tasks[deployment_id] = asyncio.create_task(
                self._run_deployment_startup_bootstrap(deployment_id)
            )

    async def _cancel_startup_bootstrap_task(self, deployment_id: int) -> None:
        async with self._task_lock:
            task = self._deployment_startup_tasks.pop(deployment_id, None)
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return

    async def _cancel_runtime_task(self, deployment_id: int) -> None:
        async with self._task_lock:
            task = self._deployment_tasks.pop(deployment_id, None)
            bar_task = self._deployment_bar_wakeup_tasks.pop(deployment_id, None)
            self._deployment_wakeup_events.pop(deployment_id, None)
            self._deployment_last_bar_wakeup_keys.pop(deployment_id, None)
        if bar_task is not None:
            bar_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bar_task
        if task is None:
            return
        if task is asyncio.current_task():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return

    async def _publish_runtime_update(
        self,
        deployment: Mapping[str, Any],
        *,
        reason: str,
    ) -> None:
        if self._event_publisher is None:
            return
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return
        deployment_payload = dict(deployment)
        runtime_log_groups_payload: dict[str, Any] | None = None
        try:
            runtime_log_groups_payload = (
                await self.get_runtime_log_groups(
                    deployment_id,
                    limit=1,
                    load_history_snapshots=True,
                    compact_payload=True,
                )
            ).model_dump(mode="json", by_alias=True)
            latest_deployment = await self.repository.get_deployment(deployment_id)
            if latest_deployment is not None:
                deployment_payload = latest_deployment
        except Exception:
            LOGGER.exception(
                "Failed to attach runtime log groups to strategy spec runtime update for deployment %s",
                deployment_id,
            )
        payload = {
            "deploymentId": deployment_id,
            "packageId": int(deployment_payload.get("package_id") or 0),
            "versionId": int(deployment_payload.get("version_id") or 0),
            "runId": deployment_payload.get("run_id"),
            "status": deployment_payload.get("status"),
            "reason": reason,
            "publishedAt": datetime.now(timezone.utc).isoformat(),
            "deployment": StrategySpecDeploymentSummary.model_validate(deployment_payload).model_dump(
                mode="json",
                by_alias=True,
            ),
        }
        if runtime_log_groups_payload is not None:
            payload["runtimeLogGroups"] = runtime_log_groups_payload
        signature = self._publish_signature(self._strip_runtime_publish_volatility(payload))
        if self._runtime_update_publish_signatures.get(deployment_id) == signature:
            return
        try:
            await self._event_publisher.publish(_RUNTIME_UPDATE_CHANNEL, payload)
            self._runtime_update_publish_signatures[deployment_id] = signature
        except Exception:
            LOGGER.exception(
                "Failed to publish strategy spec runtime update for deployment %s",
                deployment_id,
            )

    async def _publish_runtime_update_for_event_logs(
        self,
        deployment_id: int,
        *,
        reason: str,
    ) -> None:
        if self._event_publisher is None or deployment_id <= 0:
            return
        try:
            deployment = await self.repository.get_deployment(deployment_id)
        except Exception:
            LOGGER.exception(
                "Failed to load deployment %s for strategy spec runtime log push",
                deployment_id,
            )
            return
        if deployment is None:
            return
        await self._publish_runtime_update(deployment, reason=reason)

    @staticmethod
    def _runtime_blocking_error_fingerprint(
        *,
        code: str,
        detail: str,
        issues: Sequence[Mapping[str, Any]],
        version_id: int,
        workflow_id: str,
    ) -> str:
        canonical = json.dumps(
            {
                "code": code,
                "detail": detail,
                "issues": [dict(item) for item in issues],
                "versionId": version_id,
                "workflowId": workflow_id,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def _set_runtime_blocking_error(
        self,
        deployment: Mapping[str, Any],
        *,
        code: str,
        detail: str,
        issues: Sequence[Mapping[str, Any]],
        workflow_id: str,
    ) -> tuple[dict[str, Any], bool]:
        runtime_state = dict(deployment.get("runtime_state") or {})
        previous = runtime_state.get(_RUNTIME_BLOCKING_ERROR_STATE_KEY)
        previous_error = dict(previous) if isinstance(previous, Mapping) else {}
        fingerprint = self._runtime_blocking_error_fingerprint(
            code=code,
            detail=detail,
            issues=issues,
            version_id=int(deployment.get("version_id") or 0),
            workflow_id=workflow_id,
        )
        if previous_error.get("fingerprint") == fingerprint:
            return dict(deployment), not bool(previous_error.get("alertDispatchedAt"))

        runtime_state[_RUNTIME_BLOCKING_ERROR_STATE_KEY] = {
            "code": code,
            "message": "Workflow validation failed and this deployment cannot process closed bars.",
            "messageZh": "工作流校验失败，此 deployment 无法处理已收盘 K 线。",
            "detail": detail,
            "guidance": "Fix and publish the workflow configuration, then update this deployment. Market-data recovery cannot resolve this error.",
            "guidanceZh": "请修复并发布工作流配置，然后更新此 deployment；行情重订阅无法解决该错误。",
            "severity": "error",
            "recoverable": False,
            "occurredAt": datetime.now(timezone.utc).isoformat(),
            "fingerprint": fingerprint,
            "versionId": int(deployment.get("version_id") or 0),
            "workflowId": workflow_id,
            "issues": [dict(item) for item in issues],
        }
        updated = await self.repository.update_deployment_runtime(
            int(deployment.get("deployment_id") or 0),
            runtime_state=runtime_state,
        )
        return (
            dict(updated)
            if updated is not None
            else {**dict(deployment), "runtime_state": runtime_state},
            True,
        )

    async def _mark_runtime_blocking_error_alerted(
        self,
        deployment: Mapping[str, Any],
    ) -> dict[str, Any]:
        runtime_state = dict(deployment.get("runtime_state") or {})
        current = runtime_state.get(_RUNTIME_BLOCKING_ERROR_STATE_KEY)
        if not isinstance(current, Mapping):
            return dict(deployment)
        runtime_state[_RUNTIME_BLOCKING_ERROR_STATE_KEY] = {
            **dict(current),
            "alertDispatchedAt": datetime.now(timezone.utc).isoformat(),
        }
        updated = await self.repository.update_deployment_runtime(
            int(deployment.get("deployment_id") or 0),
            runtime_state=runtime_state,
        )
        return (
            dict(updated)
            if updated is not None
            else {**dict(deployment), "runtime_state": runtime_state}
        )

    async def _clear_runtime_blocking_error(
        self,
        deployment: Mapping[str, Any],
    ) -> dict[str, Any]:
        runtime_state = dict(deployment.get("runtime_state") or {})
        if _RUNTIME_BLOCKING_ERROR_STATE_KEY not in runtime_state:
            return dict(deployment)
        runtime_state.pop(_RUNTIME_BLOCKING_ERROR_STATE_KEY, None)
        updated = await self.repository.update_deployment_runtime(
            int(deployment.get("deployment_id") or 0),
            runtime_state=runtime_state,
        )
        return (
            dict(updated)
            if updated is not None
            else {**dict(deployment), "runtime_state": runtime_state}
        )

    async def _publish_runtime_blocking_error_alert(
        self,
        *,
        deployment: Mapping[str, Any],
        error: Mapping[str, Any],
    ) -> bool:
        if self._event_publisher is None:
            return False
        deployment_id = int(deployment.get("deployment_id") or 0)
        strategy_name = str(
            deployment.get("package_name")
            or deployment.get("package_key")
            or "Strategy Spec"
        ).strip()
        detail = str(error.get("detail") or error.get("message") or "Workflow validation failed.")
        fingerprint = str(error.get("fingerprint") or "unknown")
        english_title = "Strategy deployment runtime blocked"
        chinese_title = "策略 Deployment 运行已阻塞"
        english_message = (
            f"{strategy_name} deployment #{deployment_id} cannot process closed bars: {detail} "
            "Market-data recovery cannot resolve this workflow configuration error."
        )
        chinese_message = (
            f"{strategy_name} 的 deployment #{deployment_id} 无法处理已收盘 K 线：{detail}。"
            "这是工作流配置错误，行情重订阅无法修复。"
        )
        notification_payload = {
            "id": f"strategy-runtime-error:{deployment_id}:{fingerprint[:16]}",
            "title": chinese_title,
            "message": chinese_message,
            "level": "error",
            "category": "strategy",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "read": False,
            "metadata": {
                "event": "strategy_runtime_error",
                "deploymentId": deployment_id,
                "packageId": int(deployment.get("package_id") or 0),
                "versionId": int(deployment.get("version_id") or 0),
                "strategyId": str(deployment.get("package_key") or ""),
                "strategyName": strategy_name,
                "errorCode": str(error.get("code") or "runtime_blocked"),
                "detail": detail,
                "recoverable": False,
                "localized_content": {
                    "en": {"title": english_title, "message": english_message},
                    "zh": {"title": chinese_title, "message": chinese_message},
                },
            },
        }
        try:
            await self._event_publisher.publish(_NOTIFICATIONS_CHANNEL, notification_payload)
            return True
        except Exception:
            LOGGER.exception(
                "Failed to publish runtime blocking alert for strategy deployment %s",
                deployment_id,
            )
            return False

    def _publish_signature(self, payload: Any) -> str:
        try:
            return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        except Exception:
            return repr(payload)

    def _strip_runtime_publish_volatility(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            volatile_keys = {
                "publishedAt",
                "published_at",
                "updatedAt",
                "updated_at",
                "refreshedAt",
                "refreshed_at",
                "lastHeartbeatAt",
                "last_heartbeat_at",
                "lastEvaluatedAt",
                "last_evaluated_at",
            }
            return {
                key: self._strip_runtime_publish_volatility(item)
                for key, item in value.items()
                if key not in volatile_keys
            }
        if isinstance(value, list):
            return [self._strip_runtime_publish_volatility(item) for item in value]
        if isinstance(value, tuple):
            return [self._strip_runtime_publish_volatility(item) for item in value]
        return value

    async def _publish_order_submission_alert(
        self,
        *,
        deployment: Mapping[str, Any],
        symbol: str,
        side: str,
        quantity: float,
        intent_id: str,
        correlation_id: str,
        reason: str,
        error_type: str,
        order_payload: Mapping[str, Any] | None = None,
    ) -> None:
        if self._event_publisher is None:
            return
        deployment_id = int(deployment.get("deployment_id") or 0)
        strategy_name = str(
            deployment.get("package_name")
            or deployment.get("name")
            or deployment.get("package_key")
            or "Strategy Spec"
        ).strip()
        if error_type == "broker_preflight_unavailable":
            title = "Order not sent because broker execution is unavailable"
            message = f"{strategy_name} {symbol} {side.upper()}. {reason}"
        else:
            title = "Order submission rejected after risk approval"
            message = (
                f"{strategy_name} {symbol} {side.upper()} passed risk but Orders rejected "
                f"the submission: {reason}"
            )
        metadata: dict[str, Any] = {
            "event": "strategy_spec.order_submission_rejected",
            "deploymentId": deployment_id,
            "packageId": int(deployment.get("package_id") or 0),
            "versionId": int(deployment.get("version_id") or 0),
            "strategyId": str(deployment.get("package_key") or ""),
            "strategyName": strategy_name,
            "symbol": symbol,
            "side": side.lower(),
            "quantity": quantity,
            "intentId": intent_id,
            "decisionTraceId": correlation_id,
            "correlationId": correlation_id,
            "reason": reason,
            "errorType": error_type,
        }
        if isinstance(order_payload, Mapping):
            contract_identity = order_payload.get("metadata")
            if isinstance(contract_identity, Mapping):
                for key in (
                    "secType",
                    "sec_type",
                    "localSymbol",
                    "local_symbol",
                    "contractId",
                    "contract_id",
                    "lastTradeDate",
                    "last_trade_date",
                ):
                    value = contract_identity.get(key)
                    if value not in (None, ""):
                        metadata[key] = value
        notification_payload = {
            "id": f"strategy-spec-order-rejected:{intent_id}",
            "title": title,
            "message": message,
            "level": "error",
            "category": "orders",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "read": False,
            "metadata": metadata,
        }
        try:
            await self._event_publisher.publish(_NOTIFICATIONS_CHANNEL, notification_payload)
        except Exception:
            LOGGER.exception(
                "Failed to publish Strategy Spec order submission alert for deployment %s intent %s",
                deployment_id,
                intent_id,
            )

    async def _publish_order_pre_submission_alert(
        self,
        *,
        deployment: Mapping[str, Any],
        symbol: str,
        side: str,
        quantity: float,
        intent_id: str,
        correlation_id: str,
        reason: str,
        contract_identity: Mapping[str, Any] | None = None,
    ) -> None:
        if self._event_publisher is None:
            return
        deployment_id = int(deployment.get("deployment_id") or 0)
        strategy_name = str(
            deployment.get("package_name")
            or deployment.get("name")
            or deployment.get("package_key")
            or "Strategy Spec"
        ).strip()
        title = "Strategy Spec order blocked before submission"
        message = (
            f"{strategy_name} {symbol} {side.upper()} generated a trade signal but "
            f"Strategy Spec blocked order submission: {reason}"
        )
        metadata: dict[str, Any] = {
            "event": "strategy_spec.order_pre_submission_blocked",
            "deploymentId": deployment_id,
            "packageId": int(deployment.get("package_id") or 0),
            "versionId": int(deployment.get("version_id") or 0),
            "strategyId": str(deployment.get("package_key") or ""),
            "strategyName": strategy_name,
            "symbol": symbol,
            "side": side.lower(),
            "quantity": quantity,
            "intentId": intent_id,
            "decisionTraceId": correlation_id,
            "correlationId": correlation_id,
            "reason": reason,
        }
        if isinstance(contract_identity, Mapping):
            metadata["contractIdentity"] = dict(contract_identity)
            for key in (
                "secType",
                "sec_type",
                "localSymbol",
                "local_symbol",
                "contractId",
                "contract_id",
                "lastTradeDate",
                "last_trade_date",
            ):
                value = contract_identity.get(key)
                if value not in (None, ""):
                    metadata[key] = value
        notification_payload = {
            "id": f"strategy-spec-order-blocked:{intent_id}",
            "title": title,
            "message": message,
            "level": "error",
            "category": "orders",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "read": False,
            "metadata": metadata,
        }
        try:
            await self._event_publisher.publish(_NOTIFICATIONS_CHANNEL, notification_payload)
        except Exception:
            LOGGER.exception(
                "Failed to publish Strategy Spec order pre-submission alert for deployment %s intent %s",
                deployment_id,
                intent_id,
            )

    async def _publish_global_halt_risk_alert(
        self,
        *,
        deployment: Mapping[str, Any],
        symbol: str,
        side: str,
        quantity: float,
        intent_id: str,
        correlation_id: str,
        risk_event: Any,
    ) -> None:
        """Forward a global-halt block to the durable notification stream."""
        if self._event_publisher is None:
            return
        metrics = getattr(risk_event, "metrics", None)
        if not isinstance(metrics, Mapping) or metrics.get("event") != "GLOBAL_TRADING_HALTED":
            return
        deployment_id = int(deployment.get("deployment_id") or 0)
        strategy_name = str(
            deployment.get("package_name")
            or deployment.get("name")
            or deployment.get("package_key")
            or "Strategy Spec"
        ).strip()
        rule_id = str(getattr(risk_event, "id", "global_halt") or "global_halt")
        localized_metrics = dict(metrics)
        if not localized_metrics.get("scope") and ":" in rule_id:
            localized_metrics["scope"] = rule_id.split(":", 2)[1]
        localized_content = build_global_halt_localized_content(
            symbol=symbol,
            metrics=localized_metrics,
        )
        notification_payload = {
            "id": f"strategy-spec-global-halt:{intent_id}",
            "title": localized_content["zh"]["title"],
            "message": localized_content["zh"]["message"],
            "level": "critical",
            "category": "risk",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "read": False,
            "metadata": {
                "event": "GLOBAL_TRADING_HALTED",
                "channel": "risk.alert",
                "deploymentId": deployment_id,
                "packageId": int(deployment.get("package_id") or 0),
                "versionId": int(deployment.get("version_id") or 0),
                "strategyId": str(deployment.get("package_key") or ""),
                "strategyName": strategy_name,
                "symbol": symbol,
                "side": side.lower(),
                "quantity": quantity,
                "intentId": intent_id,
                "decisionTraceId": correlation_id,
                "ruleId": rule_id,
                "localized_content": localized_content,
                **localized_metrics,
            },
        }
        try:
            await self._event_publisher.publish(_NOTIFICATIONS_CHANNEL, notification_payload)
        except Exception:
            LOGGER.exception(
                "Failed to publish global halt alert for Strategy Spec deployment %s intent %s",
                deployment_id,
                intent_id,
            )

    async def _run_deployment_loop(self, deployment_id: int) -> None:
        try:
            wakeup = self._deployment_wakeup_events.setdefault(deployment_id, asyncio.Event())
            run_lock = self._deployment_run_locks.setdefault(deployment_id, asyncio.Lock())
            while True:
                await wakeup.wait()
                wakeup.clear()
                deployment = await self.repository.get_deployment(deployment_id)
                if deployment is None or str(deployment.get("status") or "") != "running":
                    return
                try:
                    async with run_lock:
                        await self._run_deployment_once(deployment_id)
                    latest = await self.repository.get_deployment(deployment_id)
                    if latest is None or str(latest.get("status") or "") != "running":
                        return
                except (
                    MarketDataServiceResponseError,
                    MarketDataServiceUnavailable,
                    RuntimeError,
                ) as exc:
                    if not self._is_recoverable_runtime_error(exc):
                        raise
                    await self._record_recoverable_runtime_error(
                        deployment,
                        exc,
                    )
                    latest = await self.repository.get_deployment(deployment_id)
                    if latest is None or str(latest.get("status") or "") != "running":
                        return
                    continue
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Strategy spec runtime loop failed for deployment %s", deployment_id)
            error_message = "strategy spec runtime loop failed"
            deployment = await self.repository.get_deployment(deployment_id)
            if deployment is not None:
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=deployment_id,
                    run_id=deployment.get("run_id"),
                    event_scope="runtime",
                    event_type="runtime",
                    event_name="strategy_spec.runtime.failed",
                    trace_type="deployment",
                    trace_id=f"deployment:{deployment_id}:runtime-failed",
                    severity="error",
                    payload={"deploymentId": deployment_id, "message": error_message},
                )
                await self.repository.update_deployment_runtime(
                    deployment_id,
                    status="error",
                )
                failed = await self.repository.get_deployment(deployment_id)
                if failed is not None:
                    await self._publish_runtime_update(
                        failed,
                        reason="runtime_failed",
                    )
        finally:
            async with self._task_lock:
                current = self._deployment_tasks.get(deployment_id)
                if current is asyncio.current_task():
                    self._deployment_tasks.pop(deployment_id, None)

    async def _run_deployment_bar_wakeup_loop(self, deployment_id: int) -> None:
        if self._redis_manager is None:
            return
        from .deployment_events import wait_for_deployment_change, transport_failure
        from .volume_profile_inputs import wait_for_input_change
        channel = PubSubChannel(self._redis_manager, heartbeat_interval=0.0)
        changes = getattr(self.repository, "signals", None) or self._deployment_changes
        cursor = await changes.open()
        listener = None
        pending: set[asyncio.Task] = set()
        try:
            while True:
                try:
                    channels = await self._bar_wakeup_channels_for_deployment(deployment_id)
                    if not channels:
                        await wait_for_deployment_change(cursor, deployment_id)
                        continue
                    listener = await channel.listen(channels)
                    subjects = await self._volume_profile_history_subjects(deployment_id)
                    changed = asyncio.create_task(wait_for_input_change(cursor, deployment_id, subjects))
                    incoming = asyncio.create_task(anext(listener))
                    pending = {changed, incoming}
                    # One catch-up after attaching/reconnecting closes the gap
                    # between a cache commit and subscription establishment.
                    if subjects:
                        await self._wake_volume_profile_for_history_change(deployment_id)
                    while True:
                        done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        if changed in done:
                            if changed.result() == "deployment":
                                break
                            await self._wake_volume_profile_for_history_change(deployment_id)
                            changed = asyncio.create_task(wait_for_input_change(cursor, deployment_id, subjects))
                        if incoming in done:
                            try:
                                payload = incoming.result()
                            except StopAsyncIteration as exc:
                                raise ConnectionError("Strategy bar event transport ended") from exc
                            try:
                                if await self._bar_payload_matches_running_deployment(deployment_id, payload):
                                    self._log_bar_wakeup_match(deployment_id, payload)
                                    await self._signal_deployment_for_bar_wakeup(deployment_id)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                LOGGER.exception("Rejected Strategy Spec bar event for deployment %s", deployment_id)
                            incoming = asyncio.create_task(anext(listener))
                        pending = {changed, incoming}
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.exception("Strategy spec bar event listener failed for deployment %s", deployment_id)
                    if transport_failure(exc):
                        await asyncio.sleep(1.0)
                    else:
                        await wait_for_deployment_change(cursor, deployment_id)
                finally:
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    pending = set()
                    if listener is not None:
                        with contextlib.suppress(Exception):
                            await listener.aclose()
                        listener = None
        finally:
            async with self._task_lock:
                current = self._deployment_bar_wakeup_tasks.get(deployment_id)
                if current is asyncio.current_task():
                    self._deployment_bar_wakeup_tasks.pop(deployment_id, None)

    async def _volume_profile_history_subjects(self, deployment_id: int) -> set[str]:
        from .history_events import history_subject
        from .volume_profile_inputs import bindings
        deployment = await self.repository.get_deployment(deployment_id)
        if not deployment or deployment.get("status") != "running":
            return set()
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        workflow = self._build_workflow_definition(bundle, deployment)
        return {history_subject(source["symbol"], source["timeframe"])
                for _, sources in bindings(workflow) for source in sources.values()}

    async def _wake_volume_profile_for_history_change(self, deployment_id: int) -> None:
        from .volume_profile_inputs import changed_wait_inputs
        deployment = await self.repository.get_deployment(deployment_id)
        if not deployment or deployment.get("status") != "running":
            return
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        pending = await self._resolve_pending_bar_triggers(deployment=deployment, bundle=bundle)
        if not pending:
            return
        wait = (deployment.get("runtime_state") or {}).get("inputAlignmentWait")
        if (isinstance(wait, Mapping) and wait.get("versionId") == deployment["version_id"]
                and all(self._runtime_trigger_payload(item) == wait.get("trigger") for item in pending)
                and not await changed_wait_inputs(wait, self._history_bar_cache)):
            self._queue_volume_profile_input_repair(deployment, wait)
            return
        await self._signal_deployment_for_bar_wakeup(deployment_id)

    def _queue_volume_profile_input_repair(self, deployment, wait):
        repair = getattr(self._market_data_client, "repair_history_cache_range", None)
        if not callable(repair):
            return
        tasks = getattr(self, "_input_repair_tasks", None)
        if tasks is None:
            tasks = self._input_repair_tasks = {}
        key = (int(deployment["deployment_id"]), wait["anchorStart"], wait["anchorEnd"])
        if key in tasks and not tasks[key].done():
            return
        async def request_repair():
            try:
                response = await repair({
                    "symbol": wait["sources"][0]["symbol"],
                    "timeframes": sorted({s["timeframe"] for s in wait["sources"]}),
                    "start": wait["anchorStart"], "end": wait["anchorEnd"],
                })
                if response.get("status") != "cooldown":
                    await self.repository.record_event(
                        package_id=int(deployment["package_id"]), version_id=int(deployment["version_id"]),
                        deployment_id=int(deployment["deployment_id"]), run_id=deployment.get("run_id"),
                        event_scope="runtime", event_type="deployment", event_name="workflow.inputs_repair_requested",
                        severity="info", payload={**response, "anchorStart":wait["anchorStart"], "anchorEnd":wait["anchorEnd"]})
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.warning("Historical input repair temporarily unavailable for deployment %s", deployment["deployment_id"], exc_info=True)
            finally:
                tasks.pop(key, None)
        tasks[key] = asyncio.create_task(request_repair(), name=f"input-repair-{key[0]}")

    async def _record_volume_profile_input_wait(self, deployment, wait, trigger):
        state = dict(deployment.get("runtime_state") or {})
        wait = {**wait, "trigger": self._runtime_trigger_payload(trigger), "versionId": deployment["version_id"]}
        self._queue_volume_profile_input_repair(deployment, wait)
        if state.get("inputAlignmentWait") == wait:
            return deployment
        state["inputAlignmentWait"] = wait
        updated = await self.repository.update_deployment_runtime(int(deployment["deployment_id"]), runtime_state=state)
        await self.repository.record_event(
            package_id=int(deployment["package_id"]), version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]), run_id=str(deployment.get("run_id") or ""),
            event_scope="runtime", event_type="deployment", event_name="workflow.inputs_waiting",
            trace_type="workflow", trace_id=f"inputs:{deployment['deployment_id']}:{uuid.uuid4().hex[:12]}",
            severity="warning", payload=wait)
        return updated if updated is not None else {**deployment, "runtime_state": state}

    async def _clear_volume_profile_input_wait(self, deployment):
        state = dict(deployment.get("runtime_state") or {})
        wait = state.pop("inputAlignmentWait", None)
        if wait is None:
            return deployment
        updated = await self.repository.update_deployment_runtime(int(deployment["deployment_id"]), runtime_state=state)
        await self.repository.record_event(
            package_id=int(deployment["package_id"]), version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]), run_id=str(deployment.get("run_id") or ""),
            event_scope="runtime", event_type="deployment", event_name="workflow.inputs_ready",
            trace_type="workflow", trace_id=f"inputs:{deployment['deployment_id']}:{uuid.uuid4().hex[:12]}",
            severity="info", payload=wait)
        return updated if updated is not None else {**deployment, "runtime_state": state}

    async def _bar_wakeup_channels_for_deployment(
        self,
        deployment_id: int,
    ) -> list[str]:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None or str(deployment.get("status") or "") != "running":
            return []
        channels: list[str] = []
        seen: set[str] = set()
        for binding in list(deployment.get("subscription_bindings") or []):
            if not isinstance(binding, Mapping):
                continue
            if str(binding.get("stream") or "").strip().lower() != "bars":
                continue
            symbol = str(binding.get("symbol") or "").strip().upper()
            timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
            if not symbol or not timeframe:
                continue
            channel_name = f"market.bar-{symbol}-{timeframe}"
            if channel_name not in seen:
                seen.add(channel_name)
                channels.append(channel_name)
        return channels

    def _wake_deployment_runtime(self, deployment_id: int) -> None:
        event = self._deployment_wakeup_events.setdefault(deployment_id, asyncio.Event())
        event.set()

    async def _signal_deployment_for_bar_wakeup(self, deployment_id: int) -> None:
        """Wake the deployment without blocking the Redis pub/sub consumer.

        Strategy evaluation may take longer than the gap between two bar
        pushes. Running it inline in the listener prevents the listener from
        consuming the next push and turns strategy runtime latency into
        subscription latency. The deployment loop already serializes runs and
        coalesces wakeups through its event, so the listener only needs to make
        sure that loop exists and signal it.
        """
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None or str(deployment.get("status") or "") != "running":
            return
        await self._ensure_runtime_task(deployment_id)
        self._wake_deployment_runtime(deployment_id)

    async def _run_deployment_for_bar_wakeup(self, deployment_id: int) -> None:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None or str(deployment.get("status") or "") != "running":
            return
        run_lock = self._deployment_run_locks.setdefault(deployment_id, asyncio.Lock())
        try:
            async with run_lock:
                await self._run_deployment_once(deployment_id)
        except asyncio.CancelledError:
            raise
        except (
            MarketDataServiceResponseError,
            MarketDataServiceUnavailable,
            RuntimeError,
        ) as exc:
            if not self._is_recoverable_runtime_error(exc):
                raise
            await self._record_recoverable_runtime_error(deployment, exc)
        except Exception:
            LOGGER.exception(
                "Failed to run Strategy Spec deployment %s after bar wakeup",
                deployment_id,
            )

    async def _wake_deployment_runtime_for_pending_cached_bars(
        self,
        deployment: Mapping[str, Any],
        *,
        subscription_ids: Iterable[str] | None = None,
    ) -> bool:
        deployment_id = int(deployment.get("deployment_id") or 0)
        version_id = self._coerce_int(deployment.get("version_id"))
        if deployment_id <= 0 or version_id is None:
            return False
        if str(deployment.get("status") or "").strip().lower() != "running":
            return False
        try:
            bundle = await self._get_version_bundle_or_raise(version_id)
            pending = await self._resolve_pending_bar_triggers(
                deployment=dict(deployment),
                bundle=bundle,
            )
        except Exception:
            LOGGER.exception(
                "Failed to inspect pending cached bars after subscription recovery for deployment %s",
                deployment_id,
            )
            return False
        if not pending:
            return False
        target_ids = {
            str(subscription_id).strip()
            for subscription_id in (subscription_ids or [])
            if str(subscription_id).strip()
        }
        if target_ids:
            pending = [
                item
                for item in pending
                if str(item.get("subscriptionId") or "").strip() in target_ids
            ]
        if not pending:
            return False
        await self._ensure_runtime_task(deployment_id)
        self._wake_deployment_runtime(deployment_id)
        LOGGER.info(
            "Woke Strategy Spec runtime for pending cached bars after subscription recovery",
            extra={
                "deployment_id": deployment_id,
                "pending_trigger_count": len(pending),
                "subscription_ids": [
                    str(item.get("subscriptionId") or "").strip()
                    for item in pending
                    if str(item.get("subscriptionId") or "").strip()
                ],
            },
        )
        return True

    async def _wait_and_wake_deployment_runtime_for_pending_cached_bars(
        self,
        deployment: Mapping[str, Any],
        *,
        subscription_ids: Iterable[str],
    ) -> bool:
        target_ids = {
            str(subscription_id).strip()
            for subscription_id in subscription_ids
            if str(subscription_id).strip()
        }
        from .history_events import history_checks, history_subject
        subjects = set()
        for binding in deployment.get("subscription_bindings") or []:
            if isinstance(binding, Mapping) and binding.get("symbol") and binding.get("timeframe"):
                subjects.add(history_subject(binding["symbol"], binding["timeframe"]))
        for subscription_id in target_ids:
            symbol, separator, timeframe = subscription_id.partition("|")
            if separator:
                subjects.add(history_subject(symbol, timeframe))
        try:
            async for _ in history_checks(
                self._redis_manager, subjects, _MARKET_DATA_HISTORY_WARM_WAKE_TIMEOUT_SECONDS,
                signals=getattr(self, "_history_change_signals", None),
            ):
                latest = await self.repository.get_deployment(
                    int(deployment.get("deployment_id") or 0)
                ) or deployment
                if await self._wake_deployment_runtime_for_pending_cached_bars(
                    latest, subscription_ids=target_ids,
                ):
                    return True
        except TimeoutError:
            pass
        return False

    def _bar_trigger_already_processed(
        self,
        deployment: Mapping[str, Any],
        trigger: Mapping[str, Any],
    ) -> bool:
        pending = dict(deployment.get("runtime_state") or {}).get("featureCheckpointState") or {}
        if pending.get("phase") == "pending" and pending.get("trigger") == dict(trigger):
            return False
        subscription_id = str(trigger.get("subscriptionId") or "").strip()
        timestamp_at = self._parse_utc_datetime(trigger.get("timestamp"))
        if not subscription_id or timestamp_at is None:
            return False
        runtime_state = deployment.get("runtime_state")
        if not isinstance(runtime_state, Mapping):
            return False
        for state_key in (
            "lastSucceededBarTimestamps",
            "lastProcessedBarTimestamps",
        ):
            timestamps = runtime_state.get(state_key)
            if not isinstance(timestamps, Mapping):
                continue
            recorded_at = self._parse_utc_datetime(timestamps.get(subscription_id))
            if recorded_at is not None and recorded_at >= timestamp_at:
                return True
        return False

    def _log_bar_wakeup_match(self, deployment_id: int, payload: Mapping[str, Any]) -> None:
        payload_bar = payload.get("bar")
        symbol = str(payload.get("symbol") or "").strip().upper()
        timeframe = str(payload.get("timeframe") or payload.get("interval") or "").strip()
        timestamp = payload.get("timestamp")
        bar_end_value = None
        is_closed = payload.get("is_closed")
        if isinstance(payload_bar, Mapping):
            symbol = symbol or str(payload_bar.get("symbol") or "").strip().upper()
            timeframe = (
                timeframe
                or str(payload_bar.get("timeframe") or payload_bar.get("interval") or "").strip()
            )
            timestamp = timestamp or payload_bar.get("timestamp")
            bar_end_value = payload_bar.get("end")
            if is_closed is None:
                is_closed = payload_bar.get("is_closed")
        bar_end = self._parse_utc_datetime(bar_end_value)
        wake_lag_seconds = (
            max(0.0, (datetime.now(timezone.utc) - bar_end).total_seconds())
            if bar_end is not None
            else None
        )
        LOGGER.info(
            "Strategy spec bar wakeup matched",
            extra={
                "event": "strategy_spec.runtime.bar_wakeup_matched",
                "deployment_id": deployment_id,
                "symbol": symbol,
                "timeframe": timeframe,
                "timestamp": timestamp,
                "bar_end": bar_end_value,
                "is_closed": is_closed,
                "wake_lag_seconds": wake_lag_seconds,
            },
        )

    async def _bar_payload_matches_running_deployment(
        self,
        deployment_id: int,
        payload: Any,
    ) -> bool:
        if not isinstance(payload, Mapping):
            return False
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None or str(deployment.get("status") or "") != "running":
            return False
        payload_symbol = str(payload.get("symbol") or "").strip().upper()
        payload_timeframe = _normalize_runtime_timeframe(
            payload.get("timeframe") or payload.get("interval")
        )
        payload_timestamp = self._string_or_none(payload.get("timestamp"))
        payload_is_closed = payload.get("is_closed")
        payload_end = payload.get("end")
        bar = payload.get("bar")
        # A Market Data stream restart first republishes its recovered history
        # as a snapshot (``bars``), not as a single live ``bar`` update.  The
        # snapshot can already contain the bar that closed while the stream was
        # unavailable.  Select that latest closed record so recovery wakes the
        # runtime immediately instead of waiting for the next interval.
        if not isinstance(bar, Mapping):
            snapshot_bars = payload.get("bars")
            if isinstance(snapshot_bars, Sequence) and not isinstance(
                snapshot_bars, (str, bytes, bytearray)
            ):
                now = datetime.now(timezone.utc)
                latest_closed_bar: Mapping[str, Any] | None = None
                latest_closed_end: datetime | None = None
                for candidate in snapshot_bars:
                    if not isinstance(candidate, Mapping):
                        continue
                    if not payload_symbol or payload_timeframe is None:
                        continue
                    candidate_end = self._closed_workflow_bar_end(
                        {**dict(candidate), "symbol": candidate.get("symbol") or payload_symbol},
                        timeframe=payload_timeframe,
                        now=now,
                    )
                    if candidate_end is None:
                        continue
                    if latest_closed_end is None or candidate_end > latest_closed_end:
                        latest_closed_bar = candidate
                        latest_closed_end = candidate_end
                if latest_closed_bar is not None:
                    bar = latest_closed_bar
                    payload_timestamp = self._string_or_none(
                        latest_closed_bar.get("timestamp") or latest_closed_bar.get("time")
                    )
                    payload_end = latest_closed_end.isoformat()
                    # Historical bootstrap records do not always carry an
                    # explicit is_closed marker; an end time at or before now
                    # establishes that this selected snapshot record is closed.
                    payload_is_closed = True
        if isinstance(bar, Mapping):
            payload_timestamp = payload_timestamp or self._string_or_none(
                bar.get("timestamp") or bar.get("time")
            )
            if payload_is_closed is None:
                payload_is_closed = bar.get("is_closed")
            payload_end = payload_end or bar.get("end")
        if not payload_symbol or payload_timeframe is None:
            if isinstance(bar, Mapping):
                payload_symbol = payload_symbol or str(bar.get("symbol") or "").strip().upper()
                payload_timeframe = payload_timeframe or _normalize_runtime_timeframe(
                    bar.get("timeframe") or bar.get("interval")
                )
        if not payload_symbol or payload_timeframe is None:
            return False
        if not payload_timestamp:
            return False
        payload_timestamp_at = self._parse_utc_datetime(payload_timestamp)
        if payload_timestamp_at is None:
            return False
        now = datetime.now(timezone.utc)
        for binding in list(deployment.get("subscription_bindings") or []):
            if str(binding.get("stream") or "").strip().lower() != "bars":
                continue
            binding_symbol = str(binding.get("symbol") or "").strip().upper()
            binding_timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
            if binding_symbol == payload_symbol and binding_timeframe == payload_timeframe:
                effective_end_at = self._closed_workflow_bar_end(
                    {
                        **(dict(bar) if isinstance(bar, Mapping) else {}),
                        "symbol": payload_symbol,
                        "timestamp": payload_timestamp,
                        "end": payload_end,
                        "is_closed": payload_is_closed,
                    },
                    timeframe=payload_timeframe,
                    now=now,
                )
                if effective_end_at is None:
                    return False
                wakeup_key = (payload_symbol, payload_timeframe, effective_end_at.isoformat())
                seen_keys = self._deployment_last_bar_wakeup_keys.setdefault(
                    deployment_id,
                    set(),
                )
                if wakeup_key in seen_keys:
                    return False
                seen_keys.add(wakeup_key)
                if len(seen_keys) > 64:
                    seen_keys.pop()
                return True
        return False

    async def _validate_ml_runtime_readiness(
        self,
        bundle: StrategyPackageBundle,
        deployment: Mapping[str, Any],
    ) -> None:
        if str(deployment.get("package_type") or "").strip().upper() != "ML_STRATEGY_PACKAGE":
            return
        ml_runtime = self._require_verified_ml_runtime_spec(bundle)
        release = ml_runtime.release_manifest
        validation = dict(deployment.get("deployment_validation") or {})
        if (
            release is None
            or validation.get("mlRuntimeVerified") is not True
            or validation.get("mlQuarantineStatus") != "VERIFIED"
            or validation.get("mlStrategyPackageHash") != release.strategy_package_hash
        ):
            raise ValueError("ml_strategy_deployment_not_verified")
        if ml_runtime.decision_contract not in {
            "CANDIDATE_FILTER",
            "SIGNAL_SCORE",
            "TARGET_POSITION",
        }:
            raise NotImplementedError(
                f"ml_local_runtime_not_implemented_for:{ml_runtime.decision_contract}"
            )
        if ml_runtime.package_stage == "PAPER_CANDIDATE":
            if ml_runtime.decision_contract != "TARGET_POSITION":
                raise ValueError("ml_paper_candidate_target_position_required")
            # Execution-purpose authorization is enforced at Runner's native
            # writer. Preparing/starting inference never selects a connection.
        # Runtime identity is an execution prerequisite, not a state-transition
        # prerequisite. A mismatch is surfaced as runtime degradation.
        await self._require_compatible_ml_inference_runtime(ml_runtime)

    async def _reload_startup_risk_snapshot(
        self, deployment: Mapping[str, Any], bundle: StrategyPackageBundle,
    ) -> bool:
        """Risk reads SPEC back. Its own registration replay can still be in flight."""
        identity = ("version_id", "deployment_version", "run_id")

        async def still_running() -> bool:
            row = await self.repository.get_deployment(int(deployment["deployment_id"]))
            return (row is not None and row.get("status") == "running"
                    and all(row.get(k) == deployment.get(k) for k in identity))

        # The SDK's readiness check runs before sending. Never repeat a
        # registration after submission, even if its outcome is unknown.
        for stage, operation in (("register", self._register_risk_spec_runtime),
                                 ("reload", self._notify_risk_spec_runtime_reload)):
            delays = iter((1, 2, 4, 8))
            while True:
                try:
                    await operation(deployment=deployment, bundle=bundle)
                except (RiskServiceUnavailable, RiskServiceResponseError) as exc:
                    unsent = isinstance(exc, RiskServiceUnavailable) and str(exc) == "Risk service is not ready"
                    retry_reload = (stage == "reload" and isinstance(exc, RiskServiceResponseError)
                                    and exc.status_code == 503 and exc.detail == "strategy_spec_runtime_reload_failed")
                    delay = next(delays, None)
                    if delay is None or not (unsent or retry_reload):
                        raise
                else:
                    break
                LOGGER.info("Retrying startup Risk %s for deployment %s in %ss",
                            stage, deployment["deployment_id"], delay)
                await asyncio.sleep(delay)
                if not await still_running():
                    return False
        return await still_running()

    async def _run_deployment_startup_bootstrap(self, deployment_id: int) -> None:
        try:
            deployment = await self.repository.get_deployment(deployment_id)
            if deployment is None or str(deployment.get("status") or "") != "running":
                return
            bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
            self._require_trading_execution_capabilities(bundle)
            await self._require_agent_provider_ready(bundle, deployment)
            await self._validate_ml_runtime_readiness(bundle, deployment)
            if not await self._reload_startup_risk_snapshot(deployment, bundle):
                return
            subscription_bindings = self._build_subscription_bindings(bundle, deployment)
            cache_covered = await self._ensure_workflow_history_coverage(deployment, bundle, warm_if_missing=False)
            await self._sync_history_cache_targets(deployment, bundle, wait_for_warm=not cache_covered)
            deployment = await self._start_market_data_subscriptions(
                deployment=deployment,
                subscription_bindings=subscription_bindings,
            )
            await self._ensure_runtime_task(deployment_id)
            wait_for_bar = cache_covered and await self._startup_waits_for_next_session(
                deployment, bundle, datetime.now(timezone.utc),
            )
            if not wait_for_bar:
                await self._wait_for_startup_history_ready(deployment, bundle)
            # Remove a fulfilled startup error only after native cache
            # admission succeeds. Keep unrelated runtime failures observable.
            admitted = await self.repository.get_deployment(deployment_id)
            if admitted is not None:
                admitted_state = dict(admitted.get("runtime_state") or {})
                previous_error = admitted_state.get("lastRuntimeRecoverableError") or {}
                message = str(previous_error.get("message") or "")
                if (message.startswith("startup_history_cache_")
                        or message in {"strategy_spec_runtime_reload_failed (status=503)", "Risk service is not ready"}):
                    admitted_state.pop("lastRuntimeRecoverableError", None)
                admitted_state["startupHistoryReadyAt"] = datetime.now(timezone.utc).isoformat()
                await self.repository.update_deployment_runtime(deployment_id, runtime_state=admitted_state)
            # A closed session has no new bar. The existing live listener wakes
            # the serialized execution path on the next actual market event.
            if not wait_for_bar:
                await self._signal_deployment_for_bar_wakeup(deployment_id)
            current = await self.repository.get_deployment(deployment_id)
            if current is not None and str(current.get("status") or "") == "running":
                await self._publish_runtime_update(current, reason="deployment_started")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            recoverable = self._is_recoverable_runtime_error(exc)
            if recoverable:
                LOGGER.warning("Strategy spec startup waiting for dependencies for deployment %s: %s", deployment_id, exc)
            else:
                LOGGER.exception("Strategy spec startup bootstrap failed for deployment %s", deployment_id)
            current = await self.repository.get_deployment(deployment_id)
            if current is not None:
                await self.repository.record_event(
                    package_id=int(current["package_id"]),
                    version_id=int(current["version_id"]),
                    deployment_id=deployment_id,
                    run_id=current.get("run_id"),
                    event_scope="runtime",
                    event_type="runtime",
                    event_name="runtime.bootstrap_degraded",
                    trace_type="deployment",
                    trace_id=f"deployment:{deployment_id}:bootstrap-degraded",
                    severity="warning" if recoverable else "error",
                    payload={"deploymentId": deployment_id, "message": str(exc)},
                )
                await self._record_recoverable_runtime_error(current, exc)
                await self._publish_runtime_update(current, reason="runtime_bootstrap_degraded")
        finally:
            async with self._task_lock:
                current = self._deployment_startup_tasks.get(deployment_id)
                if current is asyncio.current_task():
                    self._deployment_startup_tasks.pop(deployment_id, None)

    @staticmethod
    def _is_recoverable_runtime_error(exc: Exception) -> bool:
        if isinstance(exc, _HistoryCacheTransportUnavailable):
            return True
        if isinstance(exc, RuntimeError) and str(exc).startswith(
            ("history_cache_not_ready", "startup_history_cache_not_ready", "startup_history_cache_warm_timeout",
             "startup_history_cache_status_unavailable", "crypto_market_binding_unavailable")
        ):
            return True
        if isinstance(exc, MarketDataServiceUnavailable):
            return True
        if not isinstance(exc, MarketDataServiceResponseError):
            return False
        return exc.status_code in {404, 408, 429, 500, 502, 503, 504}

    async def _record_recoverable_runtime_error(
        self,
        deployment: Mapping[str, Any],
        exc: Exception,
    ) -> None:
        deployment_id = int(deployment["deployment_id"])
        now = datetime.now(timezone.utc)
        runtime_state = dict(deployment.get("runtime_state") or {})
        runtime_state["lastRuntimeRecoverableError"] = {
            "message": str(exc),
            "recordedAt": now.isoformat(),
        }
        try:
            await self.repository.update_deployment_runtime(
                deployment_id,
                runtime_state=runtime_state,
                heartbeat_at=now,
            )
        except Exception:
            LOGGER.exception(
                "Failed to persist recoverable runtime error for Strategy Spec deployment %s",
                deployment_id,
            )
        try:
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=deployment_id,
                run_id=deployment.get("run_id"),
                event_scope="runtime",
                event_type="runtime",
                event_name="strategy_spec.runtime.recoverable_error",
                trace_type="deployment",
                trace_id=f"deployment:{deployment_id}:recoverable-runtime-error:{int(now.timestamp())}",
                severity="warning",
                payload={
                    "deploymentId": deployment_id,
                    "message": str(exc),
                    "status": deployment.get("status"),
                },
                occurred_at=now.isoformat(),
            )
        except Exception:
            LOGGER.exception(
                "Failed to record recoverable runtime error for Strategy Spec deployment %s",
                deployment_id,
            )

    async def _run_deployment_once(self, deployment_id: int) -> None:
        if self._stopping:
            return
        finished = asyncio.Event()
        self._runtime_passes.add(finished)
        try:
            await self._evaluate_deployment_pass(deployment_id)
        finally:
            self._runtime_passes.remove(finished)
            finished.set()

    async def _evaluate_deployment_pass(self, deployment_id: int) -> None:
        run_started_at = time_module.perf_counter()
        last_mark = run_started_at
        stage_durations_ms: dict[str, float] = {}

        def mark_stage(name: str) -> None:
            nonlocal last_mark
            now = time_module.perf_counter()
            stage_durations_ms[name] = round((now - last_mark) * 1000.0, 3)
            last_mark = now

        deployment = await self.repository.get_deployment(deployment_id)
        mark_stage("load_deployment")
        if deployment is None or str(deployment.get("status") or "") != "running":
            return
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        self._require_trading_execution_capabilities(bundle)
        mark_stage("admit_capabilities")
        deployment = await self._ensure_runtime_projection(deployment)
        mark_stage("ensure_projection")
        has_subscription_bindings = bool(list(deployment.get("subscription_bindings") or []))
        try:
            deployment = await self._ensure_market_data_subscriptions(
                deployment,
                collect_history_snapshot=False,
            )
        except (MarketDataServiceResponseError, MarketDataServiceUnavailable) as exc:
            if not self._is_recoverable_runtime_error(exc) or not has_subscription_bindings:
                raise
            await self._record_recoverable_runtime_error(deployment, exc)
            LOGGER.warning(
                "Continuing Strategy Spec runtime with Redis cached market data because "
                "market-data subscription control plane is unavailable",
                extra={
                    "deployment_id": deployment_id,
                    "error": str(exc),
                },
            )
        mark_stage("ensure_subscriptions")
        # Projection may select a different installed version. Retain the
        # authoritative post-projection load and validate that bundle too.
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        self._require_trading_execution_capabilities(bundle)
        mark_stage("load_bundle")
        pending_triggers = await self._resolve_pending_bar_triggers(
            deployment=deployment,
            bundle=bundle,
        )
        mark_stage("resolve_triggers")
        trigger_count = 0 if pending_triggers is None else len(pending_triggers)
        if pending_triggers is None:
            deployment = await self._emit_runtime_signal_flow(deployment=deployment, bundle=bundle)
            mark_stage("emit_workflow")
            await self._record_bootstrap_evaluated(deployment)
            mark_stage("record_bootstrap")
            await self._publish_runtime_update(deployment, reason="bootstrap_evaluated")
            mark_stage("publish_runtime_update")
            LOGGER.info(
                "Strategy spec runtime pass completed",
                extra={
                    "event": "strategy_spec.runtime.pass_completed",
                    "deployment_id": deployment_id,
                    "trigger_count": trigger_count,
                    "total_duration_ms": round(
                        (time_module.perf_counter() - run_started_at) * 1000.0,
                        3,
                    ),
                    "stage_durations_ms": stage_durations_ms,
                },
            )
            return
        for trigger in pending_triggers:
            latest_deployment = await self.repository.get_deployment(deployment_id)
            if latest_deployment is None or str(latest_deployment.get("status") or "") != "running":
                return
            deployment = latest_deployment
            if self._bar_trigger_already_processed(deployment, trigger):
                continue
            # Persist the attempt for diagnostics. Only a successful/processed
            # timestamp is a completion cursor: a bar that failed while a
            # sibling timeframe was warming must be retried after recovery.
            deployment = await self._record_attempted_bar_trigger(deployment, trigger)
            deployment = await self._emit_runtime_signal_flow(
                deployment=deployment,
                bundle=bundle,
                trigger=trigger,
            )
        mark_stage("emit_workflows")
        await self._publish_runtime_update(deployment, reason="workflow_evaluated")
        mark_stage("publish_runtime_update")
        LOGGER.info(
            "Strategy spec runtime pass completed",
            extra={
                "event": "strategy_spec.runtime.pass_completed",
                "deployment_id": deployment_id,
                "trigger_count": trigger_count,
                "total_duration_ms": round(
                    (time_module.perf_counter() - run_started_at) * 1000.0,
                    3,
                ),
                "stage_durations_ms": stage_durations_ms,
            },
        )

    @staticmethod
    def _normalize_side(value: Any) -> str:
        text = str(value or "").strip().lower()
        if text in {"sell", "short"}:
            return "sell"
        return "buy"

    @staticmethod
    def _normalize_order_type(value: Any) -> str:
        text = str(value or "").strip().lower()
        if text in {"limit", "lmt"}:
            return "limit"
        if text in {"stop", "stp"}:
            return "stop"
        if text in {"stop_limit", "stop-limit", "stp lmt"}:
            return "stop_limit"
        return "market"

    @staticmethod
    def _coerce_positive_float(value: Any, default: float) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        return parsed if parsed > 0 else default

    @classmethod
    def _normalize_runtime_override(cls, value: Mapping[str, Any] | None) -> dict[str, Any]:
        raw = dict(value or {})
        normalized: dict[str, Any] = {}
        quantity_value = raw.get("quantity")
        if quantity_value is None:
            quantity_value = raw.get("amount")
        if quantity_value is None:
            quantity_value = raw.get("orderQuantity")
        if quantity_value is None:
            quantity_value = raw.get("defaultQuantity")
        if quantity_value is not None:
            normalized["quantity"] = cls._coerce_positive_float(quantity_value, 1.0)
        cooldown_value = raw.get("cooldownSeconds")
        if cooldown_value is None:
            cooldown_value = raw.get("cooldown_seconds")
        if cooldown_value is None:
            cooldown_value = raw.get("entryCooldownSeconds")
        if cooldown_value is None:
            cooldown_value = raw.get("entry_cooldown_seconds")
        if cooldown_value is not None:
            normalized["cooldownSeconds"] = max(0.0, cls._coerce_positive_float(cooldown_value, _DEFAULT_ENTRY_COOLDOWN_SECONDS))
        if "orderType" in raw:
            normalized["orderType"] = cls._normalize_order_type(raw.get("orderType"))
        for key, item in raw.items():
            if key in {
                "amount",
                "quantity",
                "orderQuantity",
                "defaultQuantity",
                "cooldownSeconds",
                "cooldown_seconds",
                "entryCooldownSeconds",
                "entry_cooldown_seconds",
                "orderType",
            }:
                continue
            normalized[key] = item
        return normalized

    @staticmethod
    def _is_screener_deployment(runtime_override: Mapping[str, Any] | None) -> bool:
        source = dict(runtime_override or {}).get("_screenerSource")
        return (
            isinstance(source, Mapping)
            and str(source.get("source") or "").strip()
            in {"screener", "manual-result-selection"}
        )

    @classmethod
    def _is_manual_screener_deployment(
        cls,
        runtime_override: Mapping[str, Any] | None,
    ) -> bool:
        source = dict(runtime_override or {}).get("_screenerSource")
        return (
            cls._is_screener_deployment(runtime_override)
            and isinstance(source, Mapping)
            and str(source.get("source") or "").strip() == "manual-result-selection"
        )

    @classmethod
    def _validate_manual_screener_trade_parameters(
        cls,
        *,
        symbol: str | None,
        runtime_override: Mapping[str, Any] | None,
    ) -> None:
        raw = dict(runtime_override or {})
        try:
            quantity = float(raw.get("quantity"))
        except (TypeError, ValueError):
            quantity = math.nan
        max_trades_raw = raw.get("maxCompletedTrades")
        if max_trades_raw is None:
            max_trades_raw = raw.get("maxFilledOrders")
        try:
            max_trades = int(max_trades_raw)
            max_trades_exact = float(max_trades_raw) == float(max_trades)
        except (TypeError, ValueError):
            max_trades = 0
            max_trades_exact = False
        if (
            not str(symbol or "").strip()
            or isinstance(raw.get("quantity"), bool)
            or not math.isfinite(quantity)
            or quantity <= 0
            or isinstance(max_trades_raw, bool)
            or not max_trades_exact
            or max_trades < 1
        ):
            raise ValueError("screeners_trade_parameters_invalid")

    @staticmethod
    def _resolve_runtime_v2_order_identity(
        deployment: Mapping[str, Any],
        *,
        strategy_intent_ids: Sequence[str | None],
    ) -> dict[str, str] | None:
        runtime_override = deployment.get("runtime_override")
        shadow_input = (
            runtime_override.get("unifiedRuntimeShadow")
            if isinstance(runtime_override, Mapping)
            else None
        )
        raw_intents = (
            shadow_input.get("orderIntents")
            if isinstance(shadow_input, Mapping)
            else None
        )
        if not isinstance(raw_intents, Sequence) or isinstance(
            raw_intents, (str, bytes, bytearray)
        ):
            return None
        candidates = {
            str(value).strip() for value in strategy_intent_ids if str(value or "").strip()
        }
        matches: list[dict[str, str]] = []
        for raw_intent in raw_intents:
            if not isinstance(raw_intent, Mapping) or raw_intent.get("reduceOnly") is True:
                continue
            strategy_intent_id = str(raw_intent.get("strategyIntentId") or "").strip()
            if strategy_intent_id not in candidates:
                continue
            identity = {
                key: str(raw_intent.get(key) or "").strip()
                for key in (
                    "intentId",
                    "commandId",
                    "clientOrderId",
                    "strategyIntentId",
                )
            }
            if all(identity.values()):
                matches.append(identity)
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _paper_runtime_parity_shadow_enabled(
        deployment: Mapping[str, Any],
    ) -> bool:
        runtime_override = deployment.get("runtime_override")
        shadow_input = (
            runtime_override.get("unifiedRuntimeShadow")
            if isinstance(runtime_override, Mapping)
            else None
        )
        manifest = shadow_input.get("runManifest") if isinstance(shadow_input, Mapping) else None
        plan = (
            shadow_input.get("effectiveRuntimePlan") if isinstance(shadow_input, Mapping) else None
        )
        return (
            isinstance(manifest, Mapping)
            and isinstance(plan, Mapping)
            and str(manifest.get("environment") or "").strip().lower() == "paper"
            and str(plan.get("environment") or "").strip().lower() == "paper"
        )

    async def _record_paper_runtime_parity_cycle(
        self,
        *,
        deployment: Mapping[str, Any],
        workflow_id: str,
        trigger: Mapping[str, Any] | None,
        signals: Sequence[Mapping[str, Any]],
        risk_decisions: Sequence[Mapping[str, Any]],
    ) -> None:
        """Seal one authoritative Paper Workflow cycle for shadow-only parity."""

        if not self._paper_runtime_parity_shadow_enabled(deployment):
            return
        try:
            signal_trace = canonicalize_runtime_signal_trace(signals)
            risk_trace = canonicalize_runtime_risk_decision_trace(risk_decisions)
            run_id = str(deployment.get("run_id") or "").strip()
            cycle_identity = {
                "runId": run_id,
                "workflowId": workflow_id,
                "trigger": self._runtime_trigger_payload(trigger),
            }
            cycle_hash = hashlib.sha256(
                json.dumps(
                    cycle_identity,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            ).hexdigest()
            trace_id = f"paper-runtime-parity:{cycle_hash}"
            if await self.repository.runtime_event_exists(
                trace_type="runtime_parity_cycle",
                trace_id=trace_id,
                event_name="runtime.parity.cycle_completed",
            ):
                return
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=run_id,
                event_scope="runtime",
                event_type="runtime",
                event_name="runtime.parity.cycle_completed",
                trace_type="runtime_parity_cycle",
                trace_id=trace_id,
                severity="info",
                payload={
                    "schemaVersion": "paper-runtime-parity-cycle.v1",
                    "workflowId": workflow_id,
                    "trigger": cycle_identity["trigger"],
                    "signalTrace": signal_trace,
                    "riskDecisionTrace": risk_trace,
                },
            )
        except Exception:
            LOGGER.warning(
                "Paper runtime parity cycle could not be sealed",
                extra={"deployment_id": deployment.get("deployment_id")},
                exc_info=True,
            )

    @staticmethod
    def _normalize_signal_action(value: Any) -> str | None:
        text = str(value or "").strip().upper()
        if text in {"BUY", "SELL"}:
            return text
        return None

    @staticmethod
    def _extract_signal_list(output: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        if not isinstance(output, Mapping):
            return []
        candidates: list[Any] = [output]
        data = output.get("data")
        if isinstance(data, Mapping):
            candidates.append(data)
        signals: list[dict[str, Any]] = []
        for candidate in candidates:
            raw = candidate.get("signals")
            if isinstance(raw, list):
                signals.extend(dict(item) for item in raw if isinstance(item, dict))
            latest_signal = candidate.get("latestSignal")
            if not signals and isinstance(latest_signal, dict):
                signals.append(dict(latest_signal))
        return signals

    @staticmethod
    def _extract_runtime_signal_list(output: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        if not isinstance(output, Mapping):
            return []
        candidates: list[Any] = [output]
        data = output.get("data")
        if isinstance(data, Mapping):
            candidates.append(data)
        signals: list[dict[str, Any]] = []
        saw_runtime_contract = False
        for candidate in candidates:
            if "runtimeSignals" in candidate or "latestSignal" in candidate:
                saw_runtime_contract = True
            raw = candidate.get("runtimeSignals")
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item not in signals:
                        signals.append(dict(item))
            latest_signal = candidate.get("latestSignal")
            if not signals and isinstance(latest_signal, dict):
                signals.append(dict(latest_signal))
        if signals:
            return signals
        if saw_runtime_contract:
            return []
        return StrategySpecService._extract_signal_list(output)

    def _resolve_runtime_quantity(
        self,
        deployment: dict[str, Any],
        signal: Mapping[str, Any] | None = None,
    ) -> float:
        runtime_override = self._normalize_runtime_override(deployment.get("runtime_override"))
        configured_quantity = runtime_override.get("quantity")
        base_quantity = self._coerce_positive_float(configured_quantity, 1.0)
        # Only Screener deployments treat quantity as the user's authoritative
        # order size. Spec Runtime deployments retain their strategy signal sizing.
        if configured_quantity is not None and self._is_screener_deployment(runtime_override):
            return base_quantity
        if signal is None:
            return base_quantity
        effective_quantity = self._coerce_non_negative_float(signal.get("effectiveQuantity"))
        if effective_quantity is not None:
            return min(effective_quantity, base_quantity) if configured_quantity is not None else effective_quantity
        quantity_multiplier = self._coerce_non_negative_float(signal.get("quantityMultiplier"))
        if quantity_multiplier is not None:
            quantity = base_quantity * quantity_multiplier
            return min(quantity, base_quantity) if configured_quantity is not None else quantity
        return base_quantity

    @classmethod
    def _resolve_max_completed_trades(cls, deployment: Mapping[str, Any]) -> int | None:
        runtime_override = cls._normalize_runtime_override(deployment.get("runtime_override"))
        if not cls._is_screener_deployment(runtime_override):
            return None
        raw = runtime_override.get("maxCompletedTrades")
        if raw is None:
            raw = runtime_override.get("max_completed_trades")
        # Backward compatibility for deployments created before the field was
        # renamed to reflect its true round-trip semantics.
        if raw is None:
            raw = runtime_override.get("maxFilledOrders")
        if raw is None:
            raw = runtime_override.get("maxFillOrders")
        if raw is None:
            raw = runtime_override.get("max_filled_orders")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value >= 1 else None

    @staticmethod
    def _coerce_non_negative_float(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed >= 0 else None

    @staticmethod
    def _resolve_entry_cooldown_seconds(deployment: dict[str, Any]) -> float:
        runtime_override = StrategySpecService._normalize_runtime_override(deployment.get("runtime_override"))
        return max(
            0.0,
            StrategySpecService._coerce_positive_float(
                runtime_override.get("cooldownSeconds"),
                _DEFAULT_ENTRY_COOLDOWN_SECONDS,
            ),
        )

    @staticmethod
    def _parse_utc_datetime(value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        normalized = text.replace("Z", "+00:00").replace(" ", "T")
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _resolve_entry_cooldown_block(
        self,
        deployment: dict[str, Any],
        *,
        symbol: str,
        now: datetime,
        cooldown_seconds: float | None = None,
    ) -> tuple[datetime, float] | None:
        runtime_state = dict(deployment.get("runtime_state") or {})
        entry_cooldowns = dict(runtime_state.get("entryCooldowns") or {})
        entry_state = dict(entry_cooldowns.get(symbol) or {})
        until = self._parse_utc_datetime(entry_state.get("until"))
        configured_seconds = (
            cooldown_seconds
            if cooldown_seconds is not None
            else self._coerce_positive_float(entry_state.get("seconds"), 0.0)
        )
        started_at = self._parse_utc_datetime(entry_state.get("startedAt"))
        if started_at is None and until is not None and configured_seconds > 0:
            started_at = until - timedelta(seconds=configured_seconds)
        if started_at is None or configured_seconds <= 0:
            return None
        result = evaluate_runtime_risk_rule(
            {
                "ruleId": "entry_cooldown.runtime_state",
                "type": "cooldown_after_order",
                "params": {"cooldownSeconds": configured_seconds, "sideAware": False},
            },
            scope="order",
            signal={"timestamp": now.isoformat(), "symbol": symbol},
            last_order_by_key={symbol: started_at},
        )
        if not isinstance(result, Mapping) or result.get("decision") != "block":
            return None
        cooldown_until = until or started_at + timedelta(seconds=configured_seconds)
        if cooldown_until <= now:
            return None
        return cooldown_until, max((cooldown_until - now).total_seconds(), 0.0)

    async def _resolve_attributed_exit_cooldown_block(
        self,
        deployment: dict[str, Any],
        *,
        symbol: str,
        now: datetime,
        cooldown_seconds: float,
    ) -> tuple[datetime, float, dict[str, Any]] | None:
        finder = getattr(self.repository, "find_latest_attributed_exit_order_for_spec", None)
        if not callable(finder):
            return None
        order = await finder(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]),
            symbol=symbol,
        )
        if not isinstance(order, dict) or not order:
            return None
        executed_at = self._parse_utc_datetime(
            order.get("executed_at") or order.get("updated_at") or order.get("created_at")
        )
        if executed_at is None:
            return None
        result = evaluate_runtime_risk_rule(
            {
                "ruleId": "entry_cooldown.attributed_exit",
                "type": "cooldown_after_order",
                "params": {"cooldownSeconds": cooldown_seconds, "sideAware": False},
            },
            scope="order",
            signal={"timestamp": now.isoformat(), "symbol": symbol},
            last_order_by_key={symbol: executed_at},
        )
        if not isinstance(result, Mapping) or result.get("decision") != "block":
            return None
        until = executed_at + timedelta(seconds=cooldown_seconds)
        if until <= now:
            return None
        remaining_seconds = max((until - now).total_seconds(), 0.0)
        return (
            until,
            remaining_seconds,
            {
                "reason": "attributed_exit_cooldown_active",
                "symbol": symbol,
                "exitOrderId": order.get("id"),
                "exitExecutedAt": executed_at.isoformat(),
                "positionEffect": order.get("position_effect"),
            },
        )

    async def _record_entry_cooldown_state(
        self,
        deployment: dict[str, Any],
        *,
        symbol: str,
        started_at: datetime,
        cooldown_seconds: float,
    ) -> dict[str, Any]:
        runtime_state = dict(deployment.get("runtime_state") or {})
        entry_cooldowns = dict(runtime_state.get("entryCooldowns") or {})
        cooldown_until = started_at + timedelta(seconds=cooldown_seconds)
        entry_cooldowns[symbol] = {
            "startedAt": started_at.isoformat(),
            "until": cooldown_until.isoformat(),
            "seconds": cooldown_seconds,
        }
        runtime_state["entryCooldowns"] = entry_cooldowns
        runtime_state["lastEntrySubmittedAt"] = started_at.isoformat()
        runtime_state["lastEntrySymbol"] = symbol
        updated = await self.repository.update_deployment_runtime(
            int(deployment["deployment_id"]),
            runtime_state=runtime_state,
        )
        return updated or {**deployment, "runtime_state": runtime_state}

    @staticmethod
    def _resolve_signal_price(
        signal: Mapping[str, Any] | None,
        *keys: str,
    ) -> float | None:
        payload = dict(signal or {})
        for key in keys:
            value = payload.get(key)
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                return parsed
        return None

    @classmethod
    def _resolve_pretrade_risk_distance(
        cls,
        signal: Mapping[str, Any] | None,
        effective_spec: StrategySpecDocument | None,
        atr: float | None,
    ) -> float | None:
        return resolve_pretrade_risk_distance(
            signal,
            effective_spec.exit_engine_spec if effective_spec is not None else None,
            atr,
        )

    @staticmethod
    def _resolve_signal_atr(
        signal: Mapping[str, Any] | None,
        workflow_summary: Mapping[str, Any] | None,
    ) -> float | None:
        candidates: list[Any] = []
        signal_payload = dict(signal or {})
        candidates.extend([signal_payload.get("atr"), signal_payload.get("ATR")])
        summary_payload = dict(workflow_summary or {})
        rule_trace = summary_payload.get("ruleTrace")
        if isinstance(rule_trace, Mapping):
            input_trace = rule_trace.get("inputRuleTrace")
            if isinstance(input_trace, Mapping):
                latest = input_trace.get("latest")
                if isinstance(latest, Mapping):
                    candidates.extend([latest.get("atr"), latest.get("ATR")])
        for value in candidates:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                return parsed
        return None

    @staticmethod
    def _resolve_workflow_primary_atr(
        workflow: StrategyStudioWorkflowDefinition,
        workflow_run: Any,
    ) -> float | None:
        workflow_nodes = list(getattr(workflow, "nodes", []) or [])
        workflow_edges = list(getattr(workflow, "edges", []) or [])
        if not workflow_nodes:
            return None
        nodes_by_id = {node.node_id: node for node in workflow_nodes}
        primary_feature_ids = {
            edge.from_node_id
            for edge in workflow_edges
            if edge.to_input_key == "features"
            and nodes_by_id.get(edge.from_node_id) is not None
            and nodes_by_id[edge.from_node_id].type == "feature.indicator_pack"
        }
        if primary_feature_ids:
            resolved = StrategySpecService._resolve_atr_from_node_runs(
                workflow_run,
                primary_feature_ids,
            )
            if resolved is not None:
                return resolved

        primary_timeframe = _normalize_runtime_timeframe(workflow.execution_profile.timeframe)
        if primary_timeframe is None:
            return None
        primary_source_ids = {
            node.node_id
            for node in workflow_nodes
            if node.type in {"input.market_bars", "source.market_bars"}
            and _normalize_runtime_timeframe(
                dict(node.config or {}).get("timeframe")
                or workflow.execution_profile.timeframe
            )
            == primary_timeframe
        }
        if not primary_source_ids:
            return None
        primary_feature_ids = {
            edge.to_node_id
            for edge in workflow_edges
            if edge.from_node_id in primary_source_ids
            and edge.to_input_key == "bars"
            and nodes_by_id.get(edge.to_node_id) is not None
            and nodes_by_id[edge.to_node_id].type == "feature.indicator_pack"
        }
        if not primary_feature_ids:
            return None
        return StrategySpecService._resolve_atr_from_node_runs(
            workflow_run,
            primary_feature_ids,
        )

    @staticmethod
    def _resolve_workflow_risk_atr(
        workflow: StrategyStudioWorkflowDefinition,
        workflow_run: Any,
        effective_spec: Any,
    ) -> float | None:
        risk_timeframe = StrategySpecService._resolve_exit_engine_risk_atr_timeframe(effective_spec)
        if risk_timeframe is not None:
            return StrategySpecService._resolve_workflow_atr_for_timeframe(
                workflow,
                workflow_run,
                risk_timeframe,
            )
        if StrategySpecService._exit_engine_has_atr_risk_rule(effective_spec):
            return None
        return StrategySpecService._resolve_workflow_primary_atr(workflow, workflow_run)

    @staticmethod
    def _resolve_exit_engine_runtime_timeframe(effective_spec: Any) -> str | None:
        exit_engine_spec = StrategySpecService._mapping_or_attr(effective_spec, "exit_engine_spec", "exitEngineSpec")
        strategy_ee_spec = StrategySpecService._mapping_or_attr(exit_engine_spec, "strategy_ee_spec", "strategyEESpec")
        runtime = StrategySpecService._mapping_or_attr(strategy_ee_spec, "runtime")
        timeframe = StrategySpecService._mapping_or_attr(runtime, "timeframe")
        return _normalize_runtime_timeframe(timeframe)

    @staticmethod
    def _resolve_exit_engine_risk_atr_timeframe(effective_spec: Any) -> str | None:
        runtime_timeframe = StrategySpecService._resolve_exit_engine_runtime_timeframe(effective_spec)
        if runtime_timeframe is not None:
            return runtime_timeframe
        exit_engine_spec = StrategySpecService._mapping_or_attr(effective_spec, "exit_engine_spec", "exitEngineSpec")
        strategy_ee_spec = StrategySpecService._mapping_or_attr(exit_engine_spec, "strategy_ee_spec", "strategyEESpec")
        layers = StrategySpecService._mapping_or_attr(strategy_ee_spec, "layers")
        risk_rules = StrategySpecService._mapping_or_attr(layers, "risk")
        if not isinstance(risk_rules, list):
            return None
        for rule in risk_rules:
            params = StrategySpecService._mapping_or_attr(rule, "params")
            if not isinstance(params, Mapping):
                continue
            if not StrategySpecService._ee_rule_uses_atr(rule, params):
                continue
            timeframe = (
                params.get("timeframe")
                or params.get("atrTimeframe")
                or params.get("atr_timeframe")
                or params.get("bar_timeframe")
                or params.get("barTimeframe")
            )
            normalized = _normalize_runtime_timeframe(timeframe)
            if normalized is not None:
                return normalized
        return None

    @staticmethod
    def _exit_engine_has_atr_risk_rule(effective_spec: Any) -> bool:
        exit_engine_spec = StrategySpecService._mapping_or_attr(effective_spec, "exit_engine_spec", "exitEngineSpec")
        strategy_ee_spec = StrategySpecService._mapping_or_attr(exit_engine_spec, "strategy_ee_spec", "strategyEESpec")
        layers = StrategySpecService._mapping_or_attr(strategy_ee_spec, "layers")
        risk_rules = StrategySpecService._mapping_or_attr(layers, "risk")
        if not isinstance(risk_rules, list):
            return False
        for rule in risk_rules:
            params = StrategySpecService._mapping_or_attr(rule, "params")
            if isinstance(params, Mapping) and StrategySpecService._ee_rule_uses_atr(rule, params):
                return True
        return False

    @staticmethod
    def _ee_rule_uses_atr(rule: Any, params: Mapping[str, Any]) -> bool:
        enabled = StrategySpecService._mapping_or_attr(rule, "enabled")
        if enabled is False:
            return False
        rule_type = str(StrategySpecService._mapping_or_attr(rule, "type") or "")
        mode = str(params.get("mode") or "").strip()
        unit = str(params.get("unit") or "").strip()
        return (
            mode in {"atr", "atr_multiple", "trail_atr", "trailing_atr"}
            or unit == "atr"
            or rule_type in {"atr", "trail_atr", "trailing_atr"}
        )

    @staticmethod
    def _resolve_workflow_atr_for_timeframe(
        workflow: StrategyStudioWorkflowDefinition,
        workflow_run: Any,
        timeframe: str,
    ) -> float | None:
        normalized_timeframe = _normalize_runtime_timeframe(timeframe)
        if normalized_timeframe is None:
            return None
        workflow_nodes = list(getattr(workflow, "nodes", []) or [])
        workflow_edges = list(getattr(workflow, "edges", []) or [])
        nodes_by_id = {node.node_id: node for node in workflow_nodes}
        source_ids = {
            node.node_id
            for node in workflow_nodes
            if node.type in {"input.market_bars", "source.market_bars"}
            and _normalize_runtime_timeframe(
                dict(node.config or {}).get("timeframe")
                or workflow.execution_profile.timeframe
            )
            == normalized_timeframe
        }
        if not source_ids:
            return None
        atr_node_ids = {
            edge.to_node_id
            for edge in workflow_edges
            if edge.from_node_id in source_ids
            and edge.to_input_key == "bars"
            and nodes_by_id.get(edge.to_node_id) is not None
            and nodes_by_id[edge.to_node_id].type
            in {"feature.indicator_pack", "strategy.trend_tracker"}
        }
        if not atr_node_ids:
            return None
        return StrategySpecService._resolve_atr_from_node_runs(workflow_run, atr_node_ids)

    @staticmethod
    def _resolve_atr_from_node_runs(
        workflow_run: Any,
        node_ids: set[str],
    ) -> float | None:
        for node_run in list(getattr(workflow_run, "node_runs", []) or []):
            if getattr(node_run, "node_id", None) not in node_ids:
                continue
            if getattr(node_run, "status", None) != "completed":
                continue
            output = getattr(node_run, "output", None)
            if not isinstance(output, Mapping):
                continue
            parsed = StrategySpecService._resolve_atr_from_output(output)
            if parsed is not None:
                return parsed
        return None

    @staticmethod
    def _resolve_atr_from_output(output: Mapping[str, Any]) -> float | None:
        candidates: list[Mapping[str, Any]] = []
        data = output.get("data")
        latest = data.get("latest") if isinstance(data, Mapping) else None
        if isinstance(latest, Mapping):
            candidates.append(latest)
        output_latest = output.get("latest")
        if isinstance(output_latest, Mapping):
            candidates.append(output_latest)
        trace = output.get("trace")
        trace_latest = trace.get("latest") if isinstance(trace, Mapping) else None
        if isinstance(trace_latest, Mapping):
            candidates.append(trace_latest)
        summary = output.get("summary")
        rule_trace = summary.get("ruleTrace") if isinstance(summary, Mapping) else None
        input_trace = rule_trace.get("inputRuleTrace") if isinstance(rule_trace, Mapping) else None
        summary_latest = input_trace.get("latest") if isinstance(input_trace, Mapping) else None
        if isinstance(summary_latest, Mapping):
            candidates.append(summary_latest)
        for candidate in candidates:
            for key in ("atr", "ATR", "atr_14", "atr14"):
                try:
                    parsed = float(candidate.get(key))
                except (TypeError, ValueError):
                    continue
                if parsed > 0:
                    return parsed
        return None

    @staticmethod
    def _mapping_or_attr(source: Any, *keys: str) -> Any:
        if source is None:
            return None
        for key in keys:
            if isinstance(source, Mapping) and key in source:
                return source.get(key)
            value = getattr(source, key, None)
            if value is not None:
                return value
        return None

    @staticmethod
    def _decision_bar_bindings(bundle, bindings):
        """Context bars warm inputs; only the declared decision clock executes the graph."""
        if not isinstance(getattr(bundle, "normalized_spec", None), StrategySpecDocument):
            return bindings
        primary = _resolve_spec_primary_timeframe(bundle)
        if primary is None:
            return bindings
        return [binding for binding in bindings
                if isinstance(binding, Mapping)
                and _normalize_runtime_timeframe(binding.get("timeframe")) == primary]

    async def _resolve_pending_bar_triggers(
        self,
        *,
        deployment: dict[str, Any],
        bundle: StrategyPackageBundle,
    ) -> list[dict[str, Any]] | None:
        retained = dict(deployment.get("runtime_state") or {}).get("featureCheckpointState") or {}
        if retained.get("phase") == "pending" and isinstance(retained.get("trigger"), Mapping):
            return [dict(retained["trigger"])]
        bindings = list(deployment.get("subscription_bindings") or [])
        if not bindings:
            bindings = self._build_subscription_bindings(bundle, deployment)
        bar_bindings = [
            dict(item)
            for item in bindings
            if str(item.get("stream") or "").strip().lower() == "bars"
        ]
        bar_bindings = self._decision_bar_bindings(bundle, bar_bindings)
        if not bar_bindings:
            return None
        runtime_state = dict(deployment.get("runtime_state") or {})
        processed_timestamps = dict(runtime_state.get("lastProcessedBarTimestamps") or {})
        succeeded_timestamps = dict(runtime_state.get("lastSucceededBarTimestamps") or {})
        bootstrap_evaluated_at = self._parse_utc_datetime(runtime_state.get("bootstrapEvaluatedAt"))
        pending: list[dict[str, Any]] = []
        resolved_latest_bar = False
        for binding in bar_bindings:
            subscription_id = str(binding.get("subscriptionId") or "").strip()
            symbol = str(binding.get("symbol") or "").strip().upper()
            if not subscription_id or not symbol:
                continue
            market_data_subscription_id = (
                self._canonical_market_data_subscription_id(binding) or subscription_id
            )
            processed_at = max(
                (
                    timestamp
                    for timestamp in (
                        self._parse_utc_datetime(processed_timestamps.get(subscription_id)),
                        self._parse_utc_datetime(succeeded_timestamps.get(subscription_id)),
                    )
                    if timestamp is not None
                ),
                default=None,
            )
            closed_bars = await self._load_pending_closed_cached_bars(
                symbol=symbol,
                timeframe=str(binding.get("timeframe") or ""),
                processed_at=processed_at,
            )
            if not closed_bars:
                LOGGER.info(
                    "Skipping strategy spec trigger because no cached latest bar is available yet",
                    extra={
                        "deployment_id": deployment.get("deployment_id"),
                        "subscription_id": subscription_id,
                        "market_data_subscription_id": market_data_subscription_id,
                        "symbol": symbol,
                        "timeframe": binding.get("timeframe"),
                    },
                )
                continue
            resolved_latest_bar = True
            for latest_bar in closed_bars:
                latest_at = self._parse_utc_datetime(latest_bar.get("timestamp"))
                if latest_at is None:
                    continue
                latest_at = (
                    latest_at.replace(tzinfo=timezone.utc)
                    if latest_at.tzinfo is None
                    else latest_at.astimezone(timezone.utc)
                )
                latest_end_at = self._parse_utc_datetime(latest_bar.get("end"))
                if latest_end_at is None:
                    continue
                if processed_at is not None and latest_end_at <= processed_at:
                    continue
                pending.append(
                    {
                        "subscriptionId": subscription_id,
                        "symbol": symbol,
                        "timeframe": binding.get("timeframe"),
                        "timestamp": latest_end_at.isoformat(),
                        "barTimestamp": latest_at.isoformat(),
                        "barStart": latest_bar.get("start"),
                        "barEnd": latest_end_at.isoformat(),
                        "isClosed": latest_bar.get("is_closed"),
                        "barSource": latest_bar.get("source") or latest_bar.get("data_source"),
                    }
                )
        pending.sort(
            key=lambda item: (
                self._parse_utc_datetime(item.get("timestamp"))
                or datetime.min.replace(tzinfo=timezone.utc),
                str(item.get("subscriptionId") or ""),
            )
        )
        if (
            not pending
            and not resolved_latest_bar
            and not processed_timestamps
            and bootstrap_evaluated_at is None
        ):
            return None
        return pending

    async def _load_pending_closed_cached_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        processed_at: datetime | None,
    ) -> list[dict[str, Any]]:
        try:
            bars = await self._history_bar_cache.read_bars(
                symbol=symbol,
                timeframe=timeframe,
                limit=5,
            )
        except (RedisConnectionError, RedisTimeoutError) as exc:
            # Only this pre-evaluation read is safe to retry on a later wakeup.
            # Authentication/authorization subclasses and failures in order or
            # state writes must retain their existing terminal handling.
            if type(exc) not in (RedisConnectionError, RedisTimeoutError):
                raise
            raise _HistoryCacheTransportUnavailable(
                "history_cache_transport_unavailable: " + type(exc).__name__
            ) from exc
        if not bars:
            return []
        now = datetime.now(timezone.utc)
        interval = self._timeframe_interval_delta(timeframe)
        if interval is None:
            return []
        closed: list[dict[str, Any]] = []
        for bar in bars:
            if not isinstance(bar, Mapping):
                continue
            timestamp_at = self._parse_utc_datetime(bar.get("timestamp") or bar.get("time"))
            # Backfilled cache bars may omit the live-only closed marker.
            # The shared boundary resolver rejects explicit open/future bars
            # and can prove closure from the timestamp plus interval.
            end_at = self._closed_workflow_bar_end(
                {**dict(bar), "symbol": bar.get("symbol") or symbol},
                timeframe=timeframe,
                now=now,
                interval=interval,
            )
            if timestamp_at is None or end_at is None:
                continue
            if processed_at is not None and end_at <= processed_at:
                continue
            normalized_bar = dict(bar)
            normalized_bar["end"] = end_at.isoformat()
            normalized_bar["is_closed"] = True
            closed.append(normalized_bar)
        closed.sort(
            key=lambda item: (
                self._parse_utc_datetime(item.get("end"))
                or datetime.min.replace(tzinfo=timezone.utc)
            )
        )
        if closed:
            return [closed[-1]]
        return []

    async def _record_processed_bar_trigger(
        self,
        deployment: dict[str, Any],
        trigger: Mapping[str, Any],
    ) -> dict[str, Any]:
        subscription_id = str(trigger.get("subscriptionId") or "").strip()
        timestamp = str(trigger.get("timestamp") or "").strip()
        if not subscription_id or not timestamp:
            return deployment
        runtime_state = dict(deployment.get("runtime_state") or {})
        processed_timestamps = dict(runtime_state.get("lastProcessedBarTimestamps") or {})
        previous = self._parse_utc_datetime(processed_timestamps.get(subscription_id))
        timestamp_at = self._parse_utc_datetime(timestamp)
        if previous is not None and timestamp_at is not None and previous >= timestamp_at:
            return deployment
        processed_timestamps[subscription_id] = timestamp
        runtime_state["lastProcessedBarTimestamps"] = processed_timestamps
        succeeded_timestamps = dict(runtime_state.get("lastSucceededBarTimestamps") or {})
        succeeded_timestamps[subscription_id] = timestamp
        runtime_state["lastSucceededBarTimestamps"] = succeeded_timestamps
        runtime_state["lastRuntimeSuccessfulAt"] = datetime.now(timezone.utc).isoformat()
        updated = await self.repository.update_deployment_runtime(
            int(deployment["deployment_id"]),
            runtime_state=runtime_state,
        )
        if updated is not None:
            return updated
        deployment["runtime_state"] = runtime_state
        return deployment

    async def _record_attempted_bar_trigger(
        self,
        deployment: dict[str, Any],
        trigger: Mapping[str, Any],
    ) -> dict[str, Any]:
        subscription_id = str(trigger.get("subscriptionId") or "").strip()
        timestamp = str(trigger.get("timestamp") or "").strip()
        if not subscription_id or not timestamp:
            return deployment
        runtime_state = dict(deployment.get("runtime_state") or {})
        attempted_timestamps = dict(runtime_state.get("lastAttemptedBarTimestamps") or {})
        previous = self._parse_utc_datetime(attempted_timestamps.get(subscription_id))
        timestamp_at = self._parse_utc_datetime(timestamp)
        if previous is not None and timestamp_at is not None and previous >= timestamp_at:
            return deployment
        attempted_timestamps[subscription_id] = timestamp
        seen_timestamps = dict(runtime_state.get("lastSeenBarTimestamps") or {})
        seen_timestamps[subscription_id] = timestamp
        runtime_state["lastSeenBarTimestamps"] = seen_timestamps
        runtime_state["lastAttemptedBarTimestamps"] = attempted_timestamps
        updated = await self.repository.update_deployment_runtime(
            int(deployment["deployment_id"]),
            runtime_state=runtime_state,
        )
        if updated is not None:
            return updated
        deployment["runtime_state"] = runtime_state
        return deployment

    async def _record_processed_workflow_bars(
        self,
        deployment: dict[str, Any],
        *,
        workflow: StrategyStudioWorkflowDefinition,
        workflow_inputs: Mapping[str, Any],
        workflow_node_runs: Sequence[Any] | None = None,
    ) -> dict[str, Any]:
        bindings = [
            binding
            for binding in list(deployment.get("subscription_bindings") or [])
            if isinstance(binding, Mapping)
            and str(binding.get("stream") or "").strip().lower() == "bars"
        ]
        if not bindings:
            return deployment
        default_symbol = str(workflow.execution_profile.symbol or "").strip().upper()
        default_timeframe = str(workflow.execution_profile.timeframe or "").strip()
        deployment_symbol = (
            str(deployment.get("symbol_override") or deployment.get("symbol") or "").strip().upper()
        )
        runtime_state = dict(deployment.get("runtime_state") or {})
        processed_timestamps = dict(runtime_state.get("lastProcessedBarTimestamps") or {})
        succeeded_timestamps = dict(runtime_state.get("lastSucceededBarTimestamps") or {})
        node_run_outputs: dict[str, Any] = {}
        for run in workflow_node_runs or []:
            node_id_value = getattr(run, "node_id", None)
            if node_id_value is None and isinstance(run, Mapping):
                node_id_value = run.get("node_id") or run.get("nodeId")
            node_id = str(node_id_value or "").strip()
            if not node_id:
                continue
            output = run.get("output") if isinstance(run, Mapping) else getattr(run, "output", None)
            node_run_outputs[node_id] = output
        updated = False
        for node in list(getattr(workflow, "nodes", []) or []):
            node_type = str(node.type or "").strip().lower()
            if node_type not in {"input.market_bars", "source.market_bars"}:
                continue
            config = dict(node.config or {})
            symbol = (
                str(config.get("symbol") or default_symbol or deployment_symbol).strip().upper()
            )
            timeframe = _normalize_runtime_timeframe(config.get("timeframe") or default_timeframe)
            if not symbol or timeframe is None:
                continue
            latest_end_at = None
            for bars_candidate in (
                workflow_inputs.get(node.node_id),
                node_run_outputs.get(node.node_id),
            ):
                candidate_end_at = self._latest_closed_workflow_bar_end(
                    bars_candidate,
                    timeframe=timeframe,
                )
                if candidate_end_at is not None and (
                    latest_end_at is None or candidate_end_at > latest_end_at
                ):
                    latest_end_at = candidate_end_at
            if latest_end_at is None:
                continue
            for binding in bindings:
                binding_symbol = str(binding.get("symbol") or "").strip().upper()
                binding_timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
                if binding_symbol != symbol or binding_timeframe != timeframe:
                    continue
                subscription_ids = []
                for candidate in (
                    binding.get("subscriptionId"),
                    binding.get("requestedSubscriptionId"),
                    self._canonical_market_data_subscription_id(binding),
                ):
                    text = str(candidate or "").strip()
                    if text and text not in subscription_ids:
                        subscription_ids.append(text)
                if not subscription_ids:
                    continue
                latest_value = latest_end_at.isoformat()
                for subscription_id in subscription_ids:
                    previous = self._parse_utc_datetime(processed_timestamps.get(subscription_id))
                    if previous is not None and previous >= latest_end_at:
                        continue
                    processed_timestamps[subscription_id] = latest_value
                    succeeded_timestamps[subscription_id] = latest_value
                    updated = True
        if not updated:
            return deployment
        runtime_state["lastProcessedBarTimestamps"] = processed_timestamps
        runtime_state["lastSucceededBarTimestamps"] = succeeded_timestamps
        persisted = await self.repository.update_deployment_runtime(
            int(deployment["deployment_id"]),
            runtime_state=runtime_state,
        )
        if persisted is not None:
            return persisted
        deployment["runtime_state"] = runtime_state
        return deployment

    def _latest_closed_workflow_bar_end(
        self,
        bars: Any,
        *,
        timeframe: str,
    ) -> datetime | None:
        if isinstance(bars, Mapping):
            for key in ("bars", "rows", "items"):
                candidate = bars.get(key)
                if isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes)):
                    bars = candidate
                    break
            else:
                data = bars.get("data")
                if isinstance(data, Mapping):
                    for key in ("bars", "rows", "items"):
                        candidate = data.get(key)
                        if isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes)):
                            bars = candidate
                            break
                    else:
                        bars = data
                else:
                    bars = data
        if not isinstance(bars, Sequence) or isinstance(bars, (str, bytes)):
            return None
        interval = self._timeframe_interval_delta(timeframe)
        if interval is None:
            return None
        now = datetime.now(timezone.utc)
        latest_end_at: datetime | None = None
        for bar in bars:
            if not isinstance(bar, Mapping):
                continue
            end_at = self._closed_workflow_bar_end(
                bar,
                timeframe=timeframe,
                now=now,
                interval=interval,
            )
            if end_at is None:
                continue
            if latest_end_at is None or end_at > latest_end_at:
                latest_end_at = end_at
        return latest_end_at

    def _closed_workflow_bar_end(
        self,
        bar: Mapping[str, Any],
        *,
        timeframe: str,
        now: datetime,
        interval: timedelta | None = None,
    ) -> datetime | None:
        resolved_interval = interval or self._timeframe_interval_delta(timeframe)
        if resolved_interval is None:
            return None
        timestamp_at = self._parse_utc_datetime(bar.get("timestamp") or bar.get("time"))
        start_at = self._parse_utc_datetime(bar.get("start"))
        end_at = self._parse_utc_datetime(bar.get("end"))
        normalized_now = (
            now.replace(tzinfo=timezone.utc)
            if now.tzinfo is None
            else now.astimezone(timezone.utc)
        )
        # IB labels CME daily futures bars with the trading date at midnight
        # America/New_York. A generic 24-hour bucket therefore ends seven
        # hours after the actual 17:00 ET session close. Treat that provider
        # timestamp as a calendar label so Strategy Spec can consume the bar
        # as soon as the session has closed. Explicit non-generic boundaries
        # remain authoritative for normalized/query payloads.
        if (
            resolved_interval == timedelta(days=1)
            and timestamp_at is not None
        ):
            session_close = self._cme_daily_provider_bar_close(
                {"symbol": bar.get("symbol"), "timeframe": timeframe},
                timestamp_at,
            )
            has_generic_boundary = (
                (start_at is None or start_at == timestamp_at)
                and (end_at is None or end_at == timestamp_at + resolved_interval)
            )
            has_normalized_session_close = (
                session_close is not None
                and end_at == session_close
                and bar.get("is_closed") is True
            )
            if session_close is not None and (
                has_generic_boundary or has_normalized_session_close
            ):
                return session_close if session_close <= normalized_now else None
        if bar.get("is_closed") is False:
            return None
        boundary_start_at = start_at or timestamp_at
        if boundary_start_at is None:
            return None
        if end_at is None:
            # Workflow/query payloads normally use the bar-open timestamp and
            # do not always carry an explicit end.
            end_at = boundary_start_at + resolved_interval
        elif boundary_start_at + resolved_interval != end_at:
            return None
        if end_at > normalized_now:
            return None
        return end_at

    async def _record_bootstrap_evaluated(
        self,
        deployment: dict[str, Any],
    ) -> dict[str, Any]:
        runtime_state = dict(deployment.get("runtime_state") or {})
        runtime_state["bootstrapEvaluatedAt"] = datetime.now(timezone.utc).isoformat()
        updated = await self.repository.update_deployment_runtime(
            int(deployment["deployment_id"]),
            runtime_state=runtime_state,
        )
        return updated or {**deployment, "runtime_state": runtime_state}

    async def _build_runtime_signal_state(
        self,
        deployment: Mapping[str, Any],
        *,
        limit: int = 500,
    ) -> dict[str, Any]:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return {"signals": []}
        rows = await self.repository.list_runtime_events(
            deployment_id=deployment_id,
            event_type="signal",
            limit=limit,
        )
        signals: list[dict[str, Any]] = []
        for row in reversed(rows):
            if str(row.get("event_name") or "").strip() != "signal.generated":
                continue
            payload = dict(row.get("payload") or {})
            raw_signal = (
                dict(payload.get("rawSignal"))
                if isinstance(payload.get("rawSignal"), Mapping)
                else {}
            )
            side = self._normalize_signal_action(
                raw_signal.get("action") or payload.get("action")
            )
            timestamp = str(
                raw_signal.get("timestamp")
                or raw_signal.get("ts")
                or payload.get("ts")
                or payload.get("timestamp")
                or row.get("occurred_at")
                or ""
            ).strip()
            symbol = str(
                raw_signal.get("symbol")
                or payload.get("symbol")
                or ""
            ).strip().upper()
            if not side or not timestamp:
                continue
            signals.append(
                {
                    "side": side,
                    "timestamp": timestamp,
                    "symbol": symbol,
                    "eventId": row.get("id"),
                    "traceId": row.get("trace_id"),
                }
            )
        return {"signals": signals}

    @staticmethod
    def _deployment_owner_id(deployment_id: int) -> str:
        return f"spec-deployment:{deployment_id}"

    @staticmethod
    def _timeframe_interval_delta(timeframe: str | None) -> timedelta | None:
        if timeframe is None or not str(timeframe).strip():
            return None
        return timedelta(seconds=require_fixed_bar_timeframe_seconds(timeframe))

    @classmethod
    def _is_cme_index_future_binding(cls, binding: Mapping[str, Any]) -> bool:
        symbol = str(binding.get("symbol") or "").strip().upper()
        if symbol.startswith("FUT:"):
            symbol = symbol[4:]
        symbol = re.sub(r"[\s\-_/].*$", "", symbol)
        return bool(
            symbol
            and any(symbol == root or symbol.startswith(root) for root in _CME_INDEX_FUTURE_ROOTS)
        )

    @classmethod
    def _bar_binding_market_window(
        cls,
        binding: Mapping[str, Any],
        *,
        now: datetime,
    ) -> tuple[bool, datetime | None]:
        metadata = binding.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        contract_identity = (
            binding.get("contractIdentity")
            or binding.get("contract_identity")
            or metadata.get("contractIdentity")
            or metadata.get("contract_identity")
        )
        contract_identity = contract_identity if isinstance(contract_identity, Mapping) else {}
        symbol = (
            str(contract_identity.get("symbol") or binding.get("symbol") or "").strip().upper()
            or None
        )
        exchange = (
            str(contract_identity.get("exchange") or binding.get("exchange") or "").strip().upper()
            or None
        )
        sec_type = (
            str(
                contract_identity.get("secType")
                or contract_identity.get("sec_type")
                or contract_identity.get("assetClass")
                or contract_identity.get("asset_class")
                or binding.get("secType")
                or binding.get("sec_type")
                or binding.get("assetClass")
                or binding.get("asset_class")
                or ""
            )
            .strip()
            .upper()
            or None
        )
        if sec_type in {"CRYPTO", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"}:
            return True, None
        if sec_type is None and exchange is None and cls._is_index_future_symbol(symbol):
            sec_type = "FUT"
            exchange = "CME"
        if sec_type is None and exchange is None:
            # An unqualified binding has no authoritative calendar.  Do not
            # silently reinterpret it as a US equity; the adapter-qualified
            # identity will be persisted when qualification/subscription runs.
            return True, None
        raw_bar_use_rth = (
            binding.get("barUseRth")
            if "barUseRth" in binding
            else binding.get("bar_use_rth", metadata.get("barUseRth", metadata.get("bar_use_rth")))
        )
        if isinstance(raw_bar_use_rth, str):
            bar_use_rth = raw_bar_use_rth.strip().lower() in {"1", "true", "yes", "on"}
        elif isinstance(raw_bar_use_rth, bool):
            bar_use_rth = raw_bar_use_rth
        else:
            # Strategy Spec deployments default to ETH.  A binding can opt
            # back into regular-hours-only bars explicitly.
            bar_use_rth = False
        try:
            market_open = is_market_open(
                now,
                symbol=symbol,
                exchange=exchange,
                sec_type=sec_type,
                extended_hours=not bar_use_rth,
            )
        except Exception:
            LOGGER.exception(
                "Failed to evaluate market hours for Strategy Spec bar binding",
                extra={"symbol": symbol, "exchange": exchange, "sec_type": sec_type},
            )
            return True, None
        if market_open:
            return True, None
        try:
            next_open = next_market_open(
                now,
                symbol=symbol,
                exchange=exchange,
                sec_type=sec_type,
                extended_hours=not bar_use_rth,
            )
        except Exception:
            LOGGER.exception(
                "Failed to resolve next market open for Strategy Spec bar binding",
                extra={"symbol": symbol, "exchange": exchange, "sec_type": sec_type},
            )
            return False, None
        return False, next_open.astimezone(timezone.utc)

    @classmethod
    def _binding_with_recovery_calendar(
        cls, binding: Mapping[str, Any], snapshot: Mapping[str, Any] | None, *, owner_id: str,
    ) -> Mapping[str, Any]:
        """Fill missing calendar identity from this binding's qualified bar subscription."""
        if not snapshot or not snapshot.get("enable_bars"):
            return binding
        timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
        if (
            not timeframe
            or snapshot.get("subscription_id") != cls._canonical_market_data_subscription_id(binding)
            or str(snapshot.get("symbol") or "").upper() != str(binding.get("symbol") or "").upper()
            or _normalize_runtime_timeframe(snapshot.get("timeframe")) != timeframe
            or not cls._extract_market_data_subscriber(snapshot, stream="bars", owner_id=owner_id)
        ):
            return binding
        metadata = binding.get("metadata")
        if not isinstance(metadata, Mapping):
            metadata = {}
        identity_fields = ("contractIdentity", "contract_identity", "secType", "sec_type",
                           "assetClass", "asset_class", "exchange")
        if (any(binding.get(field) for field in identity_fields)
                or metadata.get("contractIdentity") or metadata.get("contract_identity")):
            return binding
        return cls._binding_with_market_data_contract_identity(binding, snapshot)

    @staticmethod
    def _binding_with_market_data_contract_identity(
        binding: Mapping[str, Any],
        source: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        enriched = dict(binding)
        if not isinstance(source, Mapping):
            return enriched

        sources: list[Mapping[str, Any]] = [source]
        for key in (
            "symbol_state",
            "symbol_metadata",
            "contractIdentity",
            "contract_identity",
            "contract",
        ):
            nested = source.get(key)
            if isinstance(nested, Mapping):
                sources.append(nested)
        source_metadata = source.get("metadata")
        if isinstance(source_metadata, Mapping):
            sources.append(source_metadata)
            for key in ("contractIdentity", "contract_identity"):
                nested = source_metadata.get(key)
                if isinstance(nested, Mapping):
                    sources.append(nested)

        def _first(*keys: str) -> Any:
            for candidate in sources:
                for key in keys:
                    value = candidate.get(key)
                    if value not in (None, ""):
                        return value
            return None

        identity = {
            "symbol": _first("symbol") or enriched.get("symbol"),
            "secType": _first("secType", "sec_type", "assetClass", "asset_class"),
            "exchange": _first("exchange"),
            "currency": _first("currency"),
            "localSymbol": _first("localSymbol", "local_symbol"),
            "instrumentId": _first("instrumentId", "instrument_id"),
            "contractId": _first("contractId", "contract_id", "conId", "con_id"),
            "adapterId": _first("adapterId", "adapter_id"),
            "assetClass": _first("assetClass", "asset_class", "secType", "sec_type"),
            "marketDataTargetId": _first("marketDataTargetId", "market_data_target_id"),
        }
        identity = {key: value for key, value in identity.items() if value not in (None, "")}
        if not identity:
            return enriched

        for source_key, target_key in (
            ("secType", "secType"),
            ("exchange", "exchange"),
            ("currency", "currency"),
            ("localSymbol", "localSymbol"),
            ("instrumentId", "instrumentId"),
            ("adapterId", "adapterId"),
            ("assetClass", "assetClass"),
            ("marketDataTargetId", "marketDataTargetId"),
        ):
            if source_key in identity:
                enriched[target_key] = identity[source_key]
        enriched["contractIdentity"] = identity
        metadata = dict(enriched.get("metadata") or {})
        metadata["contractIdentity"] = identity
        for key in ("adapterId", "assetClass", "marketDataTargetId"):
            if key in identity:
                metadata[key] = identity[key]
        enriched["metadata"] = metadata
        return enriched

    async def _binding_with_adapter_contract_identity(
        self,
        binding: Mapping[str, Any],
    ) -> dict[str, Any]:
        qualifier = self._broker_contract_qualifier
        expected_native_id = binding.get("expectedNativeInstrumentId")
        if qualifier is None:
            if expected_native_id is not None:
                raise RuntimeError("crypto_market_binding_unavailable: active broker contract qualifier is unavailable")
            return dict(binding)
        request: dict[str, Any] = {"symbol": str(binding.get("symbol") or "").strip().upper()}
        existing_identity = binding.get("contractIdentity")
        if isinstance(existing_identity, Mapping):
            request.update(existing_identity)
        for source_key, target_key in (
            ("secType", "secType"),
            ("sec_type", "secType"),
            ("exchange", "exchange"),
            ("currency", "currency"),
            ("localSymbol", "localSymbol"),
            ("local_symbol", "localSymbol"),
        ):
            value = binding.get(source_key)
            if value not in (None, ""):
                request[target_key] = value
        if not request["symbol"]:
            return dict(binding)
        try:
            qualified = await qualifier(request)
        except Exception as exc:
            if expected_native_id is not None:
                raise RuntimeError("crypto_market_binding_unavailable: active broker could not qualify the signed market") from exc
            LOGGER.warning(
                "Unable to qualify market-data contract for %s: %s",
                request["symbol"],
                exc,
            )
            return dict(binding)
        if expected_native_id is not None and (
            not isinstance(qualified, Mapping)
            or qualified.get("localSymbol") != expected_native_id
            or qualified.get("instrumentId") != (existing_identity or {}).get("instrumentId")
        ):
            raise RuntimeError("crypto_market_binding_unavailable: active broker reports a different native instrument")
        return self._binding_with_market_data_contract_identity(
            binding,
            {"contract": qualified},
        )

    @staticmethod
    def _latest_cme_daily_close_before(now: datetime) -> datetime:
        current = now.astimezone(_TRADING_TIMEZONE)
        candidate_day = current.date()
        candidate_close = datetime.combine(
            candidate_day,
            time(17, 0),
            tzinfo=_TRADING_TIMEZONE,
        )
        if current < candidate_close:
            candidate_day -= timedelta(days=1)
        # IB daily futures bars use US trading dates and omit both weekends
        # and full US market holidays.  Recovery must not wait for or restart
        # subscriptions to obtain a daily bar that will not be published.
        while candidate_day.weekday() >= 5 or is_us_equity_holiday(candidate_day):
            candidate_day -= timedelta(days=1)
        return datetime.combine(
            candidate_day,
            time(17, 0),
            tzinfo=_TRADING_TIMEZONE,
        ).astimezone(timezone.utc)

    @classmethod
    def _cme_daily_provider_bar_close(
        cls,
        binding: Mapping[str, Any],
        timestamp_at: datetime,
    ) -> datetime | None:
        if not cls._is_cme_index_future_binding(binding):
            return None
        trading_timestamp = timestamp_at.astimezone(_TRADING_TIMEZONE)
        if (
            trading_timestamp.hour != 0
            or trading_timestamp.minute != 0
            or trading_timestamp.second != 0
            or trading_timestamp.microsecond != 0
        ):
            return None
        return datetime.combine(
            trading_timestamp.date(),
            time(17, 0),
            tzinfo=_TRADING_TIMEZONE,
        ).astimezone(timezone.utc)

    @classmethod
    def _bar_binding_update_due(
        cls,
        binding: Mapping[str, Any],
        *,
        reference_at: datetime | None,
        now: datetime,
    ) -> bool:
        market_open, _next_open = cls._bar_binding_market_window(binding, now=now)
        if not market_open:
            return False
        if reference_at is None:
            return True
        interval = cls._timeframe_interval_delta(
            str(binding.get("timeframe") or "").strip()
        )
        if interval is None:
            return True
        if interval >= timedelta(days=1) and cls._is_cme_index_future_binding(binding):
            reference_at = cls._cme_daily_provider_bar_close(binding, reference_at) or reference_at
            return reference_at < cls._latest_cme_daily_close_before(now)
        if interval >= timedelta(days=1) and reference_at + interval > now:
            return False
        return now - reference_at >= interval

    def _runtime_projection_is_stale(self, deployment: Mapping[str, Any]) -> bool:
        if str(deployment.get("status") or "") != "running":
            return False
        if not str(deployment.get("run_id") or "").strip():
            return True
        bindings = list(deployment.get("subscription_bindings") or [])
        runtime_state = dict(deployment.get("runtime_state") or {})
        if not bindings or not runtime_state:
            return True
        expected_binding_count = len(bindings)
        current_binding_count = runtime_state.get("subscriptionBindingCount")
        if current_binding_count is None or int(current_binding_count) != expected_binding_count:
            return True
        last_heartbeat_at = self._parse_datetime(deployment.get("last_heartbeat_at"))
        if last_heartbeat_at is None:
            return True
        refresh_after_seconds = max(
            self._runtime_heartbeat_interval_seconds,
            float(_RUNTIME_HEARTBEAT_BUCKET_SECONDS),
        )
        return (datetime.now(timezone.utc) - last_heartbeat_at).total_seconds() >= refresh_after_seconds

    async def _load_cached_history_snapshot(
        self,
        binding: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        symbol = str(binding.get("symbol") or "").strip().upper()
        timeframe = str(binding.get("timeframe") or "").strip()
        if not symbol or not timeframe:
            return None
        try:
            summary = await asyncio.wait_for(
                self._history_bar_cache.read_summary(
                    symbol=symbol,
                    timeframe=timeframe,
                ),
                timeout=_MARKET_DATA_HISTORY_CACHE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            LOGGER.warning(
                "Timed out reading Redis historical bars for %s %s after %.2fs",
                symbol,
                timeframe,
                _MARKET_DATA_HISTORY_CACHE_TIMEOUT_SECONDS,
            )
            return None
        except Exception:
            LOGGER.exception(
                "Failed to read Redis historical bars for %s %s",
                symbol,
                timeframe,
            )
            return None
        return summary

    @staticmethod
    def _history_item_timestamp(item: Any) -> str | None:
        if isinstance(item, Mapping):
            timestamp = item.get("end") or item.get("timestamp") or item.get("time")
        else:
            timestamp = getattr(item, "end", None) or getattr(item, "timestamp", None)
        if isinstance(timestamp, datetime):
            return timestamp.isoformat()
        text = str(timestamp or "").strip()
        return text or None

    async def _load_cached_history_snapshots(
        self,
        deployment: Mapping[str, Any],
        *,
        snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        bindings = [
            binding
            for binding in list(deployment.get("subscription_bindings") or [])
            if isinstance(binding, Mapping)
            and str(binding.get("stream") or "").strip().lower() == "bars"
        ]
        if not bindings:
            return {}
        results = await asyncio.gather(
            *[self._load_cached_history_snapshot(binding) for binding in bindings],
            return_exceptions=True,
        )
        snapshots: dict[str, dict[str, Any]] = {}
        for binding, result in zip(bindings, results):
            subscription_id = self._canonical_market_data_subscription_id(binding)
            if not subscription_id or not isinstance(result, Mapping):
                continue
            snapshots[subscription_id] = dict(result)
        return snapshots

    def _subscription_snapshot_has_live_bar_push(
        self,
        binding: Mapping[str, Any],
        *,
        snapshots: Mapping[str, Mapping[str, Any]] | None,
        owner_id: str,
    ) -> bool:
        if not snapshots:
            return False
        subscription_id = self._canonical_market_data_subscription_id(binding)
        if not subscription_id:
            return False
        snapshot = self._market_data_snapshot_for_binding(
            binding,
            snapshots=snapshots,
        )
        subscriber = self._extract_market_data_subscriber(
            snapshot,
            stream="bars",
            owner_id=owner_id,
        )
        if not isinstance(subscriber, Mapping):
            return False
        return self._parse_datetime(subscriber.get("pushed_at")) is not None

    @staticmethod
    def _canonical_market_data_subscription_id(binding: Mapping[str, Any]) -> str | None:
        subscription_id = str(binding.get("subscriptionId") or "").strip()
        stream = str(binding.get("stream") or "").strip().lower()
        symbol = str(binding.get("symbol") or "").strip().upper()
        if not symbol:
            return subscription_id or None
        if stream != "bars":
            return symbol
        timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
        if not timeframe:
            return subscription_id or None
        return f"{symbol}|bar_{timeframe}"

    @classmethod
    def _candidate_market_data_subscription_ids(
        cls,
        binding: Mapping[str, Any],
    ) -> list[str]:
        candidates: list[str] = []

        def _add(value: Any) -> None:
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)

        _add(binding.get("subscriptionId"))
        _add(binding.get("requestedSubscriptionId"))
        _add(cls._canonical_market_data_subscription_id(binding))

        stream = str(binding.get("stream") or "").strip().lower()
        symbol = str(binding.get("symbol") or "").strip().upper()
        timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
        if not symbol:
            return candidates
        if stream == "bars":
            _add(build_subscription_item_id("bars", symbol, timeframe or None))
            if timeframe:
                _add(f"{symbol}|bar_{timeframe}")
            _add(symbol)
        elif stream:
            stream_key = "latest_price" if stream == "ticker" else stream
            _add(build_subscription_item_id(stream_key, symbol))
            _add(symbol)
        return candidates

    @classmethod
    def _market_data_snapshot_for_binding(
        cls,
        binding: Mapping[str, Any],
        *,
        snapshots: Mapping[str, Mapping[str, Any]],
    ) -> Mapping[str, Any] | None:
        candidate_id_list = cls._candidate_market_data_subscription_ids(binding)
        candidate_ids = set(candidate_id_list)
        symbol = str(binding.get("symbol") or "").strip().upper()
        stream = str(binding.get("stream") or "").strip().lower()
        timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
        broad_symbol_fallback = bool(
            symbol and (stream != "bars" or (timeframe and timeframe != "1m"))
        )
        exact_candidate_ids = candidate_ids - {symbol} if broad_symbol_fallback else candidate_ids
        for subscription_id in candidate_id_list:
            if broad_symbol_fallback and subscription_id == symbol:
                continue
            snapshot = snapshots.get(subscription_id)
            if isinstance(snapshot, Mapping):
                return snapshot

        if not symbol or not stream:
            return None

        for snapshot in snapshots.values():
            if not isinstance(snapshot, Mapping):
                continue
            snapshot_ids = {
                str(
                    snapshot.get(key)
                    or ""
                ).strip()
                for key in (
                    "subscription_id",
                    "subscriptionId",
                    "downstream_subscription_id",
                    "downstreamSubscriptionId",
                    "request_id",
                    "requestId",
                )
            }
            if exact_candidate_ids & {value for value in snapshot_ids if value}:
                return snapshot
            snapshot_symbol = str(snapshot.get("symbol") or "").strip().upper()
            if snapshot_symbol != symbol:
                continue
            if stream != "bars":
                if bool(snapshot.get(f"enable_{stream}")) or bool(snapshot.get(f"{stream}_subscribers")):
                    return snapshot
                continue
            snapshot_timeframe = (
                _normalize_runtime_timeframe(snapshot.get("timeframe"))
            )
            if not snapshot_timeframe:
                request_id = str(snapshot.get("request_id") or "").strip()
                if request_id.lower().startswith("bar_"):
                    snapshot_timeframe = _normalize_runtime_timeframe(request_id)
            if not snapshot_timeframe:
                for subscriber in list(snapshot.get("bar_subscribers") or []):
                    if not isinstance(subscriber, Mapping):
                        continue
                    snapshot_timeframe = _normalize_runtime_timeframe(subscriber.get("timeframe"))
                    if snapshot_timeframe == timeframe:
                        break
            if timeframe and snapshot_timeframe and snapshot_timeframe != timeframe:
                continue
            if timeframe and not snapshot_timeframe:
                continue
            if bool(snapshot.get("enable_bars")) or bool(snapshot.get("bar_subscribers")):
                return snapshot
        return None

    async def _persist_subscription_binding_updates(
        self,
        deployment: dict[str, Any],
        subscription_bindings: list[dict[str, Any]],
        *,
        id_aliases: Mapping[str, str] | None = None,
        persist_subscription_bindings: bool | None = None,
    ) -> dict[str, Any]:
        runtime_state = dict(deployment.get("runtime_state") or {})
        runtime_state["subscriptionBindingCount"] = len(subscription_bindings)
        runtime_state["subscriptionIds"] = [
            str(item.get("subscriptionId") or "").strip()
            for item in subscription_bindings
            if str(item.get("subscriptionId") or "").strip()
        ]
        normalized_aliases = {
            str(source or "").strip(): str(target or "").strip()
            for source, target in dict(id_aliases or {}).items()
            if str(source or "").strip() and str(target or "").strip()
        }
        if normalized_aliases:
            for state_key in (
                "lastSeenBarTimestamps",
                "lastAttemptedBarTimestamps",
                "lastSucceededBarTimestamps",
                "lastProcessedBarTimestamps",
            ):
                timestamps = runtime_state.get(state_key)
                if not isinstance(timestamps, Mapping):
                    continue
                remapped_timestamps: dict[str, Any] = {}
                for key, value in timestamps.items():
                    source_key = str(key or "").strip()
                    if not source_key:
                        continue
                    remapped_timestamps[normalized_aliases.get(source_key, source_key)] = value
                runtime_state[state_key] = remapped_timestamps
        existing_bindings = [
            dict(item)
            for item in list(deployment.get("subscription_bindings") or [])
            if isinstance(item, Mapping)
        ]
        should_persist_bindings = (
            not existing_bindings
            if persist_subscription_bindings is None
            else bool(persist_subscription_bindings)
        )
        effective_bindings = existing_bindings or subscription_bindings
        updated = await self.repository.update_deployment_runtime(
            int(deployment["deployment_id"]),
            runtime_state=runtime_state,
            subscription_bindings=effective_bindings if should_persist_bindings else None,
        )
        return updated or {
            **deployment,
            "runtime_state": runtime_state,
            "subscription_bindings": effective_bindings,
        }

    async def _start_market_data_subscriptions(
        self,
        *,
        deployment: dict[str, Any],
        subscription_bindings: list[dict[str, Any]],
        bindings_to_start: list[dict[str, Any]] | None = None,
        raise_on_failure: bool = False,
        collect_history_snapshot: bool = True,
        force_restart: bool = False,
    ) -> dict[str, Any]:
        if self._market_data_client is None:
            return deployment
        deployment_id = int(deployment["deployment_id"])
        package_id = int(deployment["package_id"])
        version_id = int(deployment["version_id"])
        run_id = str(deployment.get("run_id") or "")
        owner_id = self._deployment_owner_id(deployment_id)
        started_any = False
        event_occurred_at = datetime.now(timezone.utc).isoformat()
        normalized_bindings = [dict(item) for item in subscription_bindings]
        start_bindings = [dict(item) for item in (bindings_to_start or subscription_bindings)]
        updated_ids: dict[str, str] = {}
        failures: list[str] = []
        for binding in start_bindings:
            stream = str(binding.get("stream") or "").strip().lower()
            symbol = str(binding.get("symbol") or "").strip().upper()
            requested_subscription_id = str(binding.get("subscriptionId") or "").strip()
            if not stream or not symbol or not requested_subscription_id:
                continue
            canonical_stream = "latest_price" if stream == "ticker" else stream
            binding = await self._binding_with_adapter_contract_identity(binding)
            subscription_id = (
                self._canonical_market_data_subscription_id(binding) or requested_subscription_id
            )
            now = datetime.now(timezone.utc)
            market_open, next_open = self._bar_binding_market_window(binding, now=now)
            if canonical_stream in {"latest_price", "dom"} and not market_open:
                await self.repository.record_event(
                    package_id=package_id,
                    version_id=version_id,
                    deployment_id=deployment_id,
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="subscription",
                    event_name="subscription.skipped",
                    trace_type="subscription_start",
                    trace_id=f"{deployment_id}:{requested_subscription_id}:{run_id or 'runtime'}:market_closed",
                    severity="info",
                    payload={
                        "subscriptionId": requested_subscription_id,
                        "symbol": symbol,
                        "stream": canonical_stream,
                        "timeframe": binding.get("timeframe"),
                        "reason": "market_closed",
                        "nextOpenAt": next_open.isoformat(),
                    },
                    occurred_at=event_occurred_at,
                )
                continue
            try:
                request = MarketDataSubscriptionStartRequest(
                    subscription_id=subscription_id,
                    owner_id=owner_id,
                    source=_MARKET_DATA_SUBSCRIPTION_SOURCE,
                    symbol=symbol,
                    sec_type=str(binding.get("secType") or binding.get("sec_type") or "").strip()
                    or None,
                    exchange=str(binding.get("exchange") or "").strip() or None,
                    currency=str(binding.get("currency") or "").strip() or None,
                    local_symbol=str(
                        binding.get("localSymbol") or binding.get("local_symbol") or ""
                    ).strip()
                    or None,
                    contract=(
                        dict(binding.get("contractIdentity"))
                        if isinstance(binding.get("contractIdentity"), Mapping)
                        else None
                    ),
                    enable_dom=canonical_stream == "dom",
                    enable_ticker=False,
                    enable_latest_price=canonical_stream == "latest_price",
                    enable_bars=canonical_stream == "bars",
                    bar_size=str(binding.get("timeframe") or "").strip() or None,
                    bar_timeframe=str(binding.get("timeframe") or "").strip() or None,
                    bar_duration=str(binding.get("historyLookback") or "").strip() or None,
                    bar_use_rth=False,
                    metadata={
                        "deploymentId": deployment_id,
                        "packageId": package_id,
                        "versionId": version_id,
                        "stream": canonical_stream,
                        "timeframe": binding.get("timeframe"),
                    },
                    force_restart=force_restart,
                )
                response = await self._market_data_client.start_subscription(request)
                started_any = True
                if hasattr(response, "model_dump"):
                    response_payload = response.model_dump(mode="python", exclude_none=True)
                elif isinstance(response, Mapping):
                    response_payload = dict(response)
                else:
                    response_payload = {
                        key: value for key, value in vars(response).items() if value is not None
                    }
                binding = self._binding_with_market_data_contract_identity(
                    binding,
                    response_payload,
                )
                resolved_subscription_id = (
                    str(response.subscription_id or "").strip() or subscription_id
                )
                if resolved_subscription_id != requested_subscription_id:
                    binding["requestedSubscriptionId"] = requested_subscription_id
                    binding["subscriptionId"] = resolved_subscription_id
                    updated_ids[requested_subscription_id] = resolved_subscription_id
                    updated_ids[subscription_id] = resolved_subscription_id
                    for normalized in normalized_bindings:
                        if (
                            str(normalized.get("subscriptionId") or "").strip()
                            == requested_subscription_id
                        ):
                            normalized["requestedSubscriptionId"] = requested_subscription_id
                            normalized["subscriptionId"] = resolved_subscription_id
                for normalized_index, normalized in enumerate(normalized_bindings):
                    normalized_id = str(normalized.get("subscriptionId") or "").strip()
                    normalized_requested_id = str(
                        normalized.get("requestedSubscriptionId") or ""
                    ).strip()
                    if (
                        requested_subscription_id
                        in {
                            normalized_id,
                            normalized_requested_id,
                        }
                        or resolved_subscription_id == normalized_id
                    ):
                        normalized_bindings[normalized_index] = {
                            **normalized,
                            **binding,
                            "subscriptionId": resolved_subscription_id,
                        }
                response_status = str(response.status or "").strip().lower()
                await self.repository.record_event(
                    package_id=package_id,
                    version_id=version_id,
                    deployment_id=deployment_id,
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="subscription",
                    event_name=(
                        "subscription.active"
                        if response_status == "attached"
                        else "subscription.started"
                    ),
                    trace_type="subscription_start",
                    trace_id=f"{deployment_id}:{resolved_subscription_id}:{run_id or 'runtime'}",
                    severity="info",
                    payload={
                        "subscriptionId": resolved_subscription_id,
                        "requestedSubscriptionId": requested_subscription_id,
                        "symbol": symbol,
                        "stream": canonical_stream,
                        "timeframe": binding.get("timeframe"),
                        "status": response.status,
                        "subscribers": [item.model_dump(mode="json") for item in response.subscribers],
                        "barSubscribers": [item.model_dump(mode="json") for item in response.bar_subscribers],
                        "tickerSubscribers": [item.model_dump(mode="json") for item in response.ticker_subscribers],
                        "latestPriceSubscribers": [
                            item.model_dump(mode="json")
                            for item in response.latest_price_subscribers
                        ],
                        "domSubscribers": [item.model_dump(mode="json") for item in response.dom_subscribers],
                    },
                    occurred_at=event_occurred_at,
                )
                if canonical_stream == "bars" and collect_history_snapshot:
                    historical_bars = list(response.historical_bars or [])
                    requested_lookback = str(binding.get("historyLookback") or "").strip() or None
                    first_bar_at = None
                    last_bar_at = None
                    if historical_bars:
                        first_bar_at = historical_bars[0].get("timestamp")
                        last_bar_at = historical_bars[-1].get("timestamp")
                    else:
                        cached_history = await self._load_cached_history_snapshot(binding)
                        if cached_history is not None and int(cached_history.get("count") or 0) > 0:
                            historical_bars = [{}] * int(cached_history.get("count") or 0)
                            first_bar_at = cached_history.get("firstBarAt")
                            last_bar_at = cached_history.get("lastBarAt")
                    await self.repository.record_event(
                        package_id=package_id,
                        version_id=version_id,
                        deployment_id=deployment_id,
                        run_id=run_id,
                        event_scope="runtime",
                        event_type="subscription",
                        event_name=(
                            "historical.bars.loaded"
                            if historical_bars
                            else "historical.bars.unavailable"
                        ),
                        trace_type="subscription_history",
                        trace_id=(
                            f"{deployment_id}:{resolved_subscription_id}:{run_id or 'runtime'}:history"
                        ),
                        severity="info" if historical_bars else "warning",
                        payload={
                            "subscriptionId": resolved_subscription_id,
                            "requestedSubscriptionId": requested_subscription_id,
                            "symbol": symbol,
                            "stream": canonical_stream,
                            "timeframe": binding.get("timeframe"),
                            "historyLookback": requested_lookback,
                            "historicalBarCount": len(historical_bars),
                            "firstBarAt": first_bar_at,
                            "lastBarAt": last_bar_at,
                        },
                        occurred_at=event_occurred_at,
                    )
            except Exception as exc:
                failures.append(f"{requested_subscription_id}: {exc}")
                await self.repository.record_event(
                    package_id=package_id,
                    version_id=version_id,
                    deployment_id=deployment_id,
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="subscription",
                    event_name="subscription.start_failed",
                    trace_type="subscription_start",
                    trace_id=(
                        f"{deployment_id}:{requested_subscription_id}:{run_id or 'runtime'}:failed"
                    ),
                    severity="error",
                    payload={
                        "subscriptionId": requested_subscription_id,
                        "symbol": symbol,
                        "stream": canonical_stream,
                        "timeframe": binding.get("timeframe"),
                        "recoveryStatus": _SUBSCRIPTION_RECOVERY_START_FAILED,
                        "message": str(exc),
                    },
                    occurred_at=event_occurred_at,
                )
        updated_deployment = deployment
        if started_any or updated_ids:
            should_persist_bindings = not list(deployment.get("subscription_bindings") or [])
            runtime_state = dict(deployment.get("runtime_state") or {})
            ensured_at = datetime.now(timezone.utc).isoformat()
            runtime_state["subscriptionsStartedAt"] = ensured_at
            runtime_state["subscriptionsEnsuredAt"] = ensured_at
            runtime_state["subscriptionOwnerId"] = owner_id
            runtime_state["subscriptionSource"] = _MARKET_DATA_SUBSCRIPTION_SOURCE
            updated_deployment = {
                **deployment,
                "runtime_state": runtime_state,
                "subscription_bindings": normalized_bindings,
            }
            updated_deployment = await self._persist_subscription_binding_updates(
                updated_deployment,
                normalized_bindings,
                id_aliases=updated_ids,
                persist_subscription_bindings=should_persist_bindings,
            )
        if failures and raise_on_failure:
            raise MarketDataServiceUnavailable(
                "Failed to start Strategy Spec market-data subscriptions: "
                + "; ".join(failures)
            )
        return updated_deployment

    async def _ensure_market_data_subscriptions(
        self,
        deployment: dict[str, Any],
        *,
        raise_on_failure: bool = False,
        collect_history_snapshot: bool = True,
        force: bool = False,
        wait_for_history_warm: bool = False,
        target_subscription_ids: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        deployment_id = int(deployment.get("deployment_id") or 0)
        subscription_bindings = list(deployment.get("subscription_bindings") or [])
        had_subscription_bindings = bool(subscription_bindings)
        if not subscription_bindings:
            subscription_bindings = self._build_subscription_bindings(bundle, deployment)
        target_ids = {
            str(subscription_id).strip()
            for subscription_id in (target_subscription_ids or [])
            if str(subscription_id).strip()
        }
        target_bindings = [
            binding
            for binding in subscription_bindings
            if not target_ids
            or bool(
                target_ids
                & set(self._candidate_market_data_subscription_ids(binding))
            )
        ]
        runtime_state = dict(deployment.get("runtime_state") or {})
        last_ensured_at = self._parse_datetime(runtime_state.get("subscriptionsEnsuredAt"))
        if (
            had_subscription_bindings
            and
            not force
            and
            not raise_on_failure
            and last_ensured_at is not None
            and (
                datetime.now(timezone.utc) - last_ensured_at
            ).total_seconds() < _MARKET_DATA_SUBSCRIPTION_REENSURE_INTERVAL_SECONDS
        ):
            return deployment
        snapshots = await self._load_market_data_subscription_snapshots_for_bindings(
            subscription_bindings,
            owner_id=self._deployment_owner_id(deployment_id),
            cache_ttl_seconds=None if force else 60.0,
        )
        if snapshots is None:
            if force:
                return await self._start_market_data_subscriptions(
                    deployment=deployment,
                    subscription_bindings=subscription_bindings,
                    bindings_to_start=target_bindings,
                    raise_on_failure=raise_on_failure,
                    collect_history_snapshot=collect_history_snapshot,
                    force_restart=True,
                )
            if raise_on_failure:
                raise MarketDataServiceUnavailable(
                    "Unable to verify Strategy Spec market-data subscriptions"
                )
            return deployment
        enriched_bindings = [
            self._binding_with_market_data_contract_identity(
                binding,
                self._market_data_snapshot_for_binding(binding, snapshots=snapshots),
            )
            for binding in subscription_bindings
        ]
        if enriched_bindings != subscription_bindings:
            deployment = await self._persist_subscription_binding_updates(
                deployment,
                enriched_bindings,
                persist_subscription_bindings=True,
            )
            subscription_bindings = enriched_bindings
        history_snapshots = (
            await self._load_cached_history_snapshots(
                deployment,
                snapshots=snapshots,
            )
            if force
            else None
        )
        bindings_to_start = (
            self._recoverable_market_data_subscription_bindings(
                deployment,
                subscription_bindings=target_bindings,
                snapshots=snapshots,
                history_snapshots=history_snapshots,
            )
            if force
            else self._missing_market_data_subscription_bindings(
                deployment,
                subscription_bindings=target_bindings,
                snapshots=snapshots,
            )
        )
        if not bindings_to_start:
            return await self._mark_market_data_subscriptions_ensured(
                deployment,
                subscription_bindings=subscription_bindings,
            )
        await self._sync_history_cache_targets(
            deployment,
            bundle,
            wait_for_warm=wait_for_history_warm,
        )
        return await self._start_market_data_subscriptions(
            deployment=deployment,
            subscription_bindings=subscription_bindings,
            bindings_to_start=bindings_to_start,
            raise_on_failure=raise_on_failure,
            collect_history_snapshot=collect_history_snapshot,
            force_restart=force,
        )

    async def _stop_market_data_subscriptions(
        self,
        *,
        deployment: dict[str, Any],
        subscription_bindings: list[dict[str, Any]],
    ) -> None:
        if self._market_data_client is None:
            return
        deployment_id = int(deployment["deployment_id"])
        package_id = int(deployment["package_id"])
        version_id = int(deployment["version_id"])
        run_id = str(deployment.get("run_id") or "")
        owner_id = self._deployment_owner_id(deployment_id)
        for binding in subscription_bindings:
            stream = str(binding.get("stream") or "").strip().lower()
            symbol = str(binding.get("symbol") or "").strip().upper()
            requested_subscription_id = str(binding.get("subscriptionId") or "").strip()
            if not stream or not symbol or not requested_subscription_id:
                continue
            canonical_stream = "latest_price" if stream == "ticker" else stream
            subscription_id = (
                self._canonical_market_data_subscription_id(binding) or requested_subscription_id
            )
            request = MarketDataSubscriptionStopRequest(
                subscription_id=subscription_id,
                owner_id=owner_id,
                source=_MARKET_DATA_SUBSCRIPTION_SOURCE,
                symbol=symbol,
                bar_timeframe=str(binding.get("timeframe") or "").strip() or None,
                enable_dom=False if canonical_stream == "dom" else None,
                enable_ticker=False if stream == "ticker" else None,
                enable_latest_price=False if canonical_stream == "latest_price" else None,
                enable_bars=False if canonical_stream == "bars" else None,
            )
            await self._market_data_client.stop_subscription(request)
            await self.repository.record_event(
                package_id=package_id,
                version_id=version_id,
                deployment_id=deployment_id,
                run_id=run_id,
                event_scope="runtime",
                event_type="subscription",
                event_name="subscription.stopped",
                trace_type="subscription_stop",
                trace_id=f"{deployment_id}:{subscription_id}:{run_id or 'runtime'}",
                severity="info",
                payload={
                    "subscriptionId": subscription_id,
                    "requestedSubscriptionId": requested_subscription_id,
                    "symbol": symbol,
                    "stream": stream,
                    "timeframe": binding.get("timeframe"),
                },
            )

    async def _record_workflow_runtime_events(
        self,
        *,
        deployment: dict[str, Any],
        workflow: StrategyStudioWorkflowDefinition | None = None,
        workflow_events: list[dict[str, Any]],
        run_id: str,
        trigger: Mapping[str, Any] | None = None,
        workflow_node_runs: Sequence[Any] | None = None,
    ) -> None:
        package_id = int(deployment["package_id"])
        version_id = int(deployment["version_id"])
        deployment_id = int(deployment["deployment_id"])
        trigger_payload = self._runtime_trigger_payload(trigger)
        runtime_override = deployment.get("runtime_override")
        shadow_input = (
            runtime_override.get("unifiedRuntimeShadow")
            if isinstance(runtime_override, Mapping)
            else None
        )
        manifest_payload = (
            shadow_input.get("runManifest")
            if isinstance(shadow_input, Mapping)
            else None
        )
        plan_payload = (
            shadow_input.get("effectiveRuntimePlan")
            if isinstance(shadow_input, Mapping)
            else None
        )
        paper_feature_shadow_enabled = (
            isinstance(manifest_payload, Mapping)
            and isinstance(plan_payload, Mapping)
            and str(manifest_payload.get("environment") or "").strip().lower() == "paper"
            and str(plan_payload.get("environment") or "").strip().lower() == "paper"
        )
        expected_feature_nodes = {
            (
                str(item.get("nodeId") or "").strip(),
                str(item.get("nodeType") or "").strip().lower(),
            )
            for item in (
                shadow_input.get("expectedFeatureNodes", [])
                if paper_feature_shadow_enabled and isinstance(shadow_input, Mapping)
                else []
            )
            if isinstance(item, Mapping)
            and str(item.get("nodeId") or "").strip()
            and str(item.get("nodeType") or "").strip().lower().startswith("feature.")
        }
        nodes_by_id = (
            {
            str(getattr(node, "node_id", "") or ""): node
            for node in list(getattr(workflow, "nodes", []) or [])
            if str(getattr(node, "node_id", "") or "").strip()
            }
            if workflow is not None
            else {}
        )
        node_run_outputs: dict[str, Any] = {}
        for run in workflow_node_runs or []:
            node_id_value = getattr(run, "node_id", None)
            if node_id_value is None and isinstance(run, Mapping):
                node_id_value = run.get("node_id") or run.get("nodeId")
            node_id_key = str(node_id_value or "").strip()
            if not node_id_key:
                continue
            node_run_outputs[node_id_key] = (
                run.get("output") if isinstance(run, Mapping) else getattr(run, "output", None)
            )
        for index, event in enumerate(workflow_events):
            kind = str(event.get("kind") or "").strip().lower()
            node_type = str(event.get("nodeType") or "").strip().lower()
            node_id = str(event.get("nodeId") or "").strip() or None
            timestamp = str(event.get("timestamp") or "").strip() or None
            trace_token = self._workflow_event_trace_token(timestamp, index=index)
            metrics = dict(event.get("metrics") or {})
            explain = dict(metrics.get("explain") or {})
            summary = dict(explain.get("summary") or {})
            decision = dict(explain.get("decision") or {})
            is_expected_feature = (str(node_id or ""), node_type) in expected_feature_nodes
            if (
                node_type in {"source.market_bars", "input.market_bars"}
                and kind == "node_completed"
            ):
                latest_bar_end_at = None
                latest_bar_timeframe = None
                node = nodes_by_id.get(str(node_id or ""))
                if node is not None:
                    config = dict(getattr(node, "config", None) or {})
                    latest_bar_timeframe = _normalize_runtime_timeframe(
                        config.get("timeframe")
                        or getattr(getattr(workflow, "execution_profile", None), "timeframe", None)
                    )
                    if latest_bar_timeframe is not None:
                        latest_bar_end_at = self._latest_closed_workflow_bar_end(
                            node_run_outputs.get(str(node_id or "")),
                            timeframe=latest_bar_timeframe,
                        )
                await self.repository.record_event(
                    package_id=package_id,
                    version_id=version_id,
                    deployment_id=deployment_id,
                    run_id=run_id,
                    node_id=node_id,
                    event_scope="runtime",
                    event_type="subscription",
                    event_name="historical.bars.loaded",
                    trace_type="workflow_node",
                    trace_id=f"{run_id}:{node_id or 'market_bars'}:{trace_token}:loaded",
                    severity="info",
                    payload={
                        "nodeId": node_id,
                        "nodeType": node_type,
                        "timestamp": timestamp,
                        "trigger": trigger_payload,
                        "metrics": metrics,
                        "summary": summary,
                        "latestBarEndAt": (
                            latest_bar_end_at.isoformat()
                            if latest_bar_end_at is not None
                            else None
                        ),
                        "latestBarTimeframe": latest_bar_timeframe,
                    },
                )
            elif kind == "node_completed" and (
                node_type.startswith("decision.")
                or node_type.startswith("execution.")
                or is_expected_feature
                or bool(summary)
                or bool(decision)
            ):
                payload: dict[str, Any] = {
                    "nodeId": node_id,
                    "nodeType": node_type,
                    "timestamp": timestamp,
                    "trigger": trigger_payload,
                    "summary": summary,
                    "latestSignalAction": explain.get("latestSignalAction"),
                }
                if decision:
                    payload["decision"] = decision
                stats = explain.get("stats")
                if isinstance(stats, Mapping):
                    payload["stats"] = dict(stats)
                meta = explain.get("meta")
                if isinstance(meta, Mapping):
                    payload["meta"] = dict(meta)
                trace = explain.get("trace")
                if isinstance(trace, Mapping):
                    payload["trace"] = dict(trace)
                guardrails = explain.get("guardrails")
                if isinstance(guardrails, Mapping):
                    payload["guardrails"] = dict(guardrails)
                if is_expected_feature:
                    feature_output = node_run_outputs.get(str(node_id or ""))
                    if feature_output is not None:
                        try:
                            payload["featureTrace"] = canonicalize_runtime_feature_trace(
                                [
                                    {
                                        "nodeId": node_id,
                                        "nodeType": node_type,
                                        "output": feature_output,
                                    }
                                ]
                            )[0]
                        except Exception:
                            LOGGER.warning(
                                "Paper feature shadow output could not be canonicalized",
                                extra={
                                    "deployment_id": deployment_id,
                                    "run_id": run_id,
                                    "node_id": node_id,
                                },
                                exc_info=True,
                            )
                await self.repository.record_event(
                    package_id=package_id,
                    version_id=version_id,
                    deployment_id=deployment_id,
                    run_id=run_id,
                    node_id=node_id,
                    event_scope="runtime",
                    event_type="signal" if node_type == "execution.trade_signal_batch" else "runtime",
                    event_name="workflow.node_completed",
                    trace_type="workflow_node",
                    trace_id=f"{run_id}:{node_id or 'node'}:{trace_token}:completed",
                    severity="info",
                    payload=payload,
                )
                if node_type.startswith("risk."):
                    await self.repository.record_event(
                        package_id=package_id,
                        version_id=version_id,
                        deployment_id=deployment_id,
                        run_id=run_id,
                        node_id=node_id,
                        event_scope="runtime",
                        event_type="risk",
                        event_name="workflow.risk_node_evaluated",
                        trace_type="workflow_risk_node",
                        trace_id=f"{run_id}:{node_id or 'risk_node'}:{trace_token}:evaluated",
                        severity="info",
                        payload=payload,
                    )
            elif kind == "node_failed" and node_type in {
                "source.market_bars",
                "input.market_bars",
                "source.realtime_subscription",
            }:
                await self.repository.record_event(
                    package_id=package_id,
                    version_id=version_id,
                    deployment_id=deployment_id,
                    run_id=run_id,
                    node_id=node_id,
                    event_scope="runtime",
                    event_type="runtime",
                    event_name="workflow.node_failed",
                    trace_type="workflow_node",
                    trace_id=f"{run_id}:{node_id or 'node'}:{trace_token}:failed",
                    severity="error",
                    payload={
                        "nodeId": node_id,
                        "nodeType": node_type,
                        "timestamp": timestamp,
                        "trigger": trigger_payload,
                        "error": event.get("error"),
                    },
                )
        await self._publish_runtime_update_for_event_logs(
            deployment_id,
            reason="runtime_events_recorded",
        )

    @staticmethod
    def _workflow_event_trace_token(timestamp: str | None, *, index: int) -> str:
        parsed = StrategySpecService._parse_datetime(timestamp) or datetime.now(timezone.utc)
        stamp = parsed.strftime("%Y%m%dT%H%M%S%fZ")
        return f"{stamp}:{index}:{uuid.uuid4().hex[:8]}"

    async def _build_workflow_runtime_inputs(
        self,
        *,
        workflow: StrategyStudioWorkflowDefinition,
        deployment: Mapping[str, Any],
        end_at: datetime | None = None,
        trigger_timeframe: str | None = None,
        history_coverage_only: bool = False,
    ) -> dict[str, Any]:
        workflow_inputs: dict[str, Any] = {}
        default_symbol = str(workflow.execution_profile.symbol or "").strip().upper() or None
        default_timeframe = str(workflow.execution_profile.timeframe or "").strip() or None
        normalized_trigger_timeframe = _normalize_runtime_timeframe(trigger_timeframe)
        end = end_at or datetime.now(timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        else:
            end = end.astimezone(timezone.utc)
        tasks: list[tuple[str, int, HistoryRequirement, asyncio.Task[Any]]] = []
        for node in list(getattr(workflow, "nodes", []) or []):
            node_type = str(node.type or "").strip().lower()
            if node_type not in {"input.market_bars", "source.market_bars"}:
                continue
            config = dict(node.config or {})
            symbol = str(config.get("symbol") or default_symbol or "").strip().upper()
            timeframe = str(config.get("timeframe") or default_timeframe or "").strip()
            if not symbol or not timeframe:
                continue
            try:
                configured_lookback = int(config.get("lookbackBars") or 500)
            except (TypeError, ValueError):
                configured_lookback = 500
            required_history = self._workflow_required_history_for_node(
                workflow,
                node.node_id,
            )
            lookback_bars = max(configured_lookback, required_history.bar_warmup, 50)
            interval = self._timeframe_interval_delta(timeframe)
            if interval is None:
                continue
            start = end - self._history_window_delta_for_bars(
                lookback_bars=lookback_bars,
                interval=interval,
            )
            if required_history.has_calendar_windows:
                start = min(
                    start,
                    HistoryCoveragePlanner.conservative_start(
                        end,
                        required_history,
                        bar_interval_seconds=max(int(interval.total_seconds()), 1),
                    ),
                )
            task = asyncio.create_task(
                asyncio.wait_for(
                    self._history_bar_cache.read_bars(
                        symbol=symbol,
                        timeframe=timeframe,
                        start=start,
                        # IB daily bars can carry a provider timestamp later
                        # than their explicit close boundary. Read the cache
                        # tail first, then filter by the actual bar close.
                        limit=None if required_history.has_calendar_windows else lookback_bars + 2,
                    ),
                    timeout=_WORKFLOW_NODE_HISTORY_CACHE_TIMEOUT_SECONDS,
                )
            )
            tasks.append((node.node_id, lookback_bars, required_history, task))
        for node_id, lookback_bars, required_history, task in tasks:
            try:
                response = await task
            except asyncio.TimeoutError:
                LOGGER.warning(
                    "Timed out loading workflow cache bars for deployment %s node %s after %.2fs",
                    deployment.get("deployment_id"),
                    node_id,
                    _WORKFLOW_NODE_HISTORY_CACHE_TIMEOUT_SECONDS,
                )
                continue
            except Exception:
                LOGGER.exception(
                    "Failed reading Redis workflow cache bars for deployment %s node %s",
                    deployment.get("deployment_id"),
                    node_id,
                )
                continue
            bars = list(response or [])
            if not bars:
                continue
            node = next(
                (
                    candidate
                    for candidate in list(getattr(workflow, "nodes", []) or [])
                    if getattr(candidate, "node_id", None) == node_id
                ),
                None,
            )
            config = dict(getattr(node, "config", None) or {}) if node is not None else {}
            symbol = str(config.get("symbol") or default_symbol or "").strip().upper()
            timeframe = str(config.get("timeframe") or default_timeframe or "").strip()
            if timeframe:
                closed_bars: list[dict[str, Any]] = []
                for bar in bars:
                    if not isinstance(bar, Mapping):
                        continue
                    bar_with_identity = {
                        **dict(bar),
                        "symbol": bar.get("symbol") or symbol,
                    }
                    closed_at = self._closed_workflow_bar_end(
                        bar_with_identity,
                        timeframe=timeframe,
                        now=end,
                    )
                    if closed_at is None:
                        continue
                    normalized_bar = bar_with_identity
                    normalized_bar["end"] = closed_at.isoformat()
                    normalized_bar["is_closed"] = True
                    closed_bars.append(normalized_bar)
                bars = closed_bars
                if not bars:
                    continue
                # Live admission is scoped to this latest causal row. Calendar
                # features outside their configured session are inactive; their
                # unchanged history obligation is checked again on every tick.
                coverage_planner = HistoryCoveragePlanner()
                evaluate_coverage = getattr(coverage_planner, "evaluate_live", None)
                if not callable(evaluate_coverage):
                    # A separately mounted SDK may lag the runtime deployment.
                    # Retain strict admission until the coordinated SDK update;
                    # never turn a missing capability into a ready result.
                    evaluate_coverage = coverage_planner.evaluate
                    if not getattr(self, "_live_history_sdk_warning_emitted", False):
                        LOGGER.warning(
                            "Shared SDK lacks live history admission; using strict coverage. "
                            "Update the mounted ati-shared-sdk with the runtime to enable "
                            "inactive-session admission."
                        )
                        self._live_history_sdk_warning_emitted = True
                coverage = evaluate_coverage(
                    tuple(bars),
                    required_history,
                )
                # lookbackBars is a requested buffer. Compiler warmup and
                # calendar coverage determine whether these bars are usable.
                if not coverage.ready:
                    LOGGER.warning(
                        "Strategy Spec Redis history cache is not ready",
                        extra={
                            "deployment_id": deployment.get("deployment_id"),
                            "node_id": node_id,
                            "timeframe": timeframe,
                            "available_bars": len(bars),
                            "required_bars": lookback_bars,
                            "coverage": coverage.as_dict(),
                        },
                    )
                    continue
                latest_end_at = self._latest_closed_workflow_bar_end(
                    bars,
                    timeframe=_normalize_runtime_timeframe(timeframe) or timeframe,
                )
                if latest_end_at is None:
                    LOGGER.warning(
                        "Skipping cached workflow bars without a closed latest bar",
                        extra={
                            "deployment_id": deployment.get("deployment_id"),
                            "node_id": node_id,
                            "timeframe": timeframe,
                        },
                    )
                    continue
                normalized_timeframe = _normalize_runtime_timeframe(timeframe)
                # A multi-timeframe workflow is evaluated on the bar that woke it.
                # Higher-timeframe inputs intentionally retain their most recent
                # *closed* bar until their own next bar closes.  Requiring every
                # input to be fresh on a 5m wake-up incorrectly blocks the whole
                # strategy over weekends and between higher-timeframe closes.
                require_fresh_bar = (
                    normalized_trigger_timeframe is None
                    or normalized_timeframe == normalized_trigger_timeframe
                )
                if not history_coverage_only and require_fresh_bar and self._bar_binding_update_due(
                    {
                        "symbol": config.get("symbol")
                        or getattr(getattr(workflow, "execution_profile", None), "symbol", None),
                        "timeframe": timeframe,
                    },
                    reference_at=latest_end_at,
                    now=end,
                ):
                    LOGGER.warning(
                        "Skipping stale cached workflow bars for Strategy Spec runtime",
                        extra={
                            "deployment_id": deployment.get("deployment_id"),
                            "node_id": node_id,
                            "timeframe": timeframe,
                            "latest_bar_end_at": latest_end_at.isoformat(),
                            "evaluation_end_at": end.isoformat(),
                        },
                    )
                    continue
            workflow_inputs[node_id] = (
                bars if required_history.has_calendar_windows else bars[-lookback_bars:]
            )
        position_nodes = [
            node
            for node in list(getattr(workflow, "nodes", []) or [])
            if str(node.type or "").strip().lower()
            in {"source.position_context", "source.account_positions"}
        ]
        if position_nodes and not history_coverage_only:
            groups = await self.repository.list_position_groups(
                deployment_id=int(deployment["deployment_id"]),
                limit=50,
            )
            positions: list[dict[str, Any]] = []
            for group in groups:
                if str(group.get("status") or "").strip().lower() != "open":
                    continue
                quantity = self._coerce_float(group.get("net_quantity")) or 0.0
                if abs(quantity) <= 1e-9:
                    continue
                metadata = (
                    dict(group.get("metadata"))
                    if isinstance(group.get("metadata"), Mapping)
                    else {}
                )
                side = str(metadata.get("entrySide") or "").strip().lower()
                if side not in {"long", "short"}:
                    side = "long" if quantity > 0 else "short"
                positions.append(
                    {
                        "symbol": str(group.get("symbol") or "").strip().upper(),
                        "isFlat": False,
                        "side": side,
                        "quantity": abs(quantity),
                        "entryTime": group.get("opened_at"),
                        "ownerRouteKey": metadata.get("ownerRouteKey"),
                        "entryRouteEpisodeId": metadata.get("entryRouteEpisodeId"),
                        "entryProducerNodeId": metadata.get("entryProducerNodeId"),
                        "positionGroupId": group.get("position_group_id"),
                    }
                )
            position_context = next(
                (
                    item
                    for item in positions
                    if not default_symbol or item.get("symbol") == default_symbol
                ),
                {
                    "symbol": default_symbol,
                    "isFlat": True,
                    "quantity": 0.0,
                    "ownerRouteKey": None,
                    "entryRouteEpisodeId": None,
                    "entryProducerNodeId": None,
                },
            )
            workflow_inputs["positions"] = positions
            workflow_inputs["positionContext"] = position_context
            for node in position_nodes:
                node_type = str(node.type or "").strip().lower()
                workflow_inputs[node.node_id] = (
                    positions if node_type == "source.account_positions" else position_context
                )
        return workflow_inputs

    def _workflow_market_input_issues(
        self,
        *,
        workflow: StrategyStudioWorkflowDefinition,
        workflow_inputs: Mapping[str, Any],
        deployment: Mapping[str, Any],
        evaluation_at: datetime | None,
        trigger_timeframe: str | None = None,
    ) -> list[dict[str, Any]]:
        default_symbol = str(workflow.execution_profile.symbol or "").strip().upper()
        default_timeframe = str(workflow.execution_profile.timeframe or "").strip()
        deployment_symbol = (
            str(deployment.get("symbol_override") or deployment.get("symbol") or "").strip().upper()
        )
        now = evaluation_at or datetime.now(timezone.utc)
        normalized_trigger_timeframe = _normalize_runtime_timeframe(trigger_timeframe)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)
        issues: list[dict[str, Any]] = []
        for node in list(getattr(workflow, "nodes", []) or []):
            node_type = str(node.type or "").strip().lower()
            if node_type not in {"input.market_bars", "source.market_bars"}:
                continue
            config = dict(node.config or {})
            symbol = (
                str(config.get("symbol") or default_symbol or deployment_symbol).strip().upper()
            )
            timeframe = _normalize_runtime_timeframe(config.get("timeframe") or default_timeframe)
            if not symbol or timeframe is None:
                continue
            latest_end_at = self._latest_closed_workflow_bar_end(
                workflow_inputs.get(node.node_id),
                timeframe=timeframe,
            )
            subscription_id = self._subscription_id_for_symbol_timeframe(
                deployment,
                symbol=symbol,
                timeframe=timeframe,
            )
            if latest_end_at is None:
                issues.append(
                    {
                        "nodeId": node.node_id,
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "subscriptionId": subscription_id,
                        "reason": "missing_required_market_bars",
                    }
                )
                continue
            binding = {
                "symbol": symbol,
                "timeframe": timeframe,
            }
            if subscription_id:
                binding["subscriptionId"] = subscription_id
            if (
                normalized_trigger_timeframe is None
                or timeframe == normalized_trigger_timeframe
            ) and self._bar_binding_update_due(
                binding,
                reference_at=latest_end_at,
                now=now,
            ):
                issues.append(
                    {
                        "nodeId": node.node_id,
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "subscriptionId": subscription_id,
                        "latestBarEndAt": latest_end_at.isoformat(),
                        "evaluationAt": now.isoformat(),
                        "reason": "stale_required_market_bars",
                    }
                )
        return issues

    @staticmethod
    def _subscription_id_for_symbol_timeframe(
        deployment: Mapping[str, Any],
        *,
        symbol: str,
        timeframe: str,
    ) -> str | None:
        target_symbol = symbol.strip().upper()
        target_timeframe = _normalize_runtime_timeframe(timeframe)
        for binding in list(deployment.get("subscription_bindings") or []):
            if not isinstance(binding, Mapping):
                continue
            if str(binding.get("stream") or "").strip().lower() != "bars":
                continue
            binding_symbol = str(binding.get("symbol") or "").strip().upper()
            binding_timeframe = _normalize_runtime_timeframe(binding.get("timeframe"))
            if binding_symbol != target_symbol or binding_timeframe != target_timeframe:
                continue
            subscription_id = str(
                binding.get("subscriptionId")
                or binding.get("requestedSubscriptionId")
                or ""
            ).strip()
            return subscription_id or None
        return None

    @staticmethod
    def _history_window_delta_for_bars(
        *,
        lookback_bars: int,
        interval: timedelta,
    ) -> timedelta:
        interval_seconds = max(int(interval.total_seconds()), 1)
        base_seconds = max(lookback_bars, 1) * interval_seconds
        if interval_seconds < 3600:
            multiplier = 4
            minimum_seconds = 4 * 86400
        elif interval_seconds < 86400:
            multiplier = 3
            minimum_seconds = 14 * 86400
        else:
            multiplier = 2
            minimum_seconds = 120 * 86400
        return timedelta(seconds=max(base_seconds * multiplier, minimum_seconds))

    @staticmethod
    def _require_trading_execution_capabilities(value: Any, *, storing_package: bool = False) -> None:
        # Schema support is not a durable fill/checkpoint adapter. This must
        # also guard already-stored packages and direct service invocations.
        if has_execution_feedback(value):
            raise ValueError(
                "execution_feedback_trading_unsupported: source.execution_feedback "
                "requires a durable applied-fill adapter; native stateful research only"
            )
        spec = getattr(value, "normalized_spec", value)
        if (not storing_package and isinstance(spec, StrategySpecDocument) and spec.crypto_market is not None
                and not spec.stage_graph_spec.output_node_id):
            raise ValueError("crypto_strategy_requires_an_executable_signal_graph")

    def _build_workflow_definition(
        self,
        bundle: StrategyPackageBundle,
        deployment: dict[str, Any],
    ) -> StrategyStudioWorkflowDefinition:
        self._require_trading_execution_capabilities(bundle)
        normalized_spec = bundle.normalized_spec
        resolved_symbol = self._resolve_deployment_symbol(bundle, deployment.get("symbol_override"))
        targets = [
            StrategyStudioSubscriptionTarget(
                subscriptionId=build_subscription_item_id(item.stream, resolved_symbol or item.symbol, item.timeframe),
                symbol=resolved_symbol or item.symbol,
                stream=item.stream,
                timeframe=_normalize_runtime_timeframe(item.timeframe) if item.stream == "bars" else item.timeframe,
                historyLookback=item.history_lookback,
                realtimeRequired=item.realtime_required,
                metadata=dict(item.metadata or {}),
            )
            for item in bundle.normalized_spec.data_subscription_spec.subscriptions
        ]
        primary_timeframe = _resolve_spec_primary_timeframe(bundle)
        primary_bar = next((item for item in targets if item.stream == "bars" and item.timeframe == primary_timeframe), None)
        output_type = "trade_signal_batch"
        if bundle.normalized_spec.stage_graph_spec.output_node_id:
            output_node = next(
                (
                    node
                    for node in bundle.normalized_spec.stage_graph_spec.nodes
                    if node.node_id == bundle.normalized_spec.stage_graph_spec.output_node_id
                ),
                None,
            )
            if output_node is not None:
                output_type = output_node.output_object_type or output_type
        metadata = normalized_spec.metadata
        risk_spec = normalized_spec.risk_management_spec.model_dump(
            by_alias=True,
            exclude_none=True,
            mode="json",
        )
        exit_engine_spec = (
            normalized_spec.exit_engine_spec.model_dump(
                by_alias=True,
                exclude_none=True,
                mode="json",
            )
            if normalized_spec.exit_engine_spec is not None
            else {}
        )
        return StrategyStudioWorkflowDefinition(
            workflowId=metadata.workflow_id,
            name=metadata.name,
            description=f"StrategySpec runtime for {metadata.name}",
            status="active",
            executionProfile=StrategyStudioWorkflowExecutionProfile(
                mode="live",
                symbol=resolved_symbol or (primary_bar.symbol if primary_bar is not None else None),
                timeframe=primary_bar.timeframe if primary_bar is not None else None,
                duration=primary_bar.history_lookback if primary_bar is not None else None,
                # Do not pass detail subscriptions through the legacy profile
                # validator: it mutates an execution_profile-marked target.
                subscriptionTargets=[],
            ),
            dataSubscriptionSpec={
                "subscriptions": [target.model_dump(by_alias=True, mode="json") for target in targets],
            },
            outputContract=StrategyStudioWorkflowOutputContract(
                type=output_type,
                publishable=True,
            ),
            universeSpec={
                "symbols": [resolved_symbol] if resolved_symbol else [],
                "primaryTimeframe": primary_bar.timeframe if primary_bar is not None else None,
            },
            runtimeSpecs={
                "riskSpec": risk_spec,
                "eeSpec": exit_engine_spec,
            },
            runtimeSemanticsSpec=normalized_spec.runtime_semantics_spec,
            runtimeBindings=normalized_spec.execution_wiring_spec.model_dump(
                by_alias=True,
                exclude_none=True,
                mode="json",
            ),
            nodes=[
                StrategyStudioWorkflowNode(
                    nodeId=node.node_id,
                    type=node.type,
                    title=node.title,
                    enabled=node.enabled,
                    config={
                        **dict(node.config or {}),
                        **(
                            {"symbol": resolved_symbol}
                            if resolved_symbol and "symbol" in dict(node.config or {})
                            else {}
                        ),
                    },
                )
                for node in normalized_spec.stage_graph_spec.nodes
            ],
            edges=[
                StrategyStudioWorkflowEdge(
                    fromNodeId=edge.from_node_id,
                    toNodeId=edge.to_node_id,
                    toInputKey=edge.to_input_key,
                    toInputAlias=edge.to_input_alias,
                    fromPath=edge.from_path,
                )
                for edge in normalized_spec.stage_graph_spec.edges
            ],
            outputNodeId=normalized_spec.stage_graph_spec.output_node_id,
            metadata={
                "specHash": normalized_spec.spec_hash or bundle.release_metadata.spec_hash,
                **({"cryptoMarket": normalized_spec.crypto_market.model_dump(by_alias=True, mode="json", exclude_none=True)}
                   if normalized_spec.crypto_market is not None else {}),
            },
        )

    def _validate_deployment_workflow(
        self,
        bundle: StrategyPackageBundle,
        deployment: Mapping[str, Any],
    ) -> dict[str, Any]:
        effective_spec = (
            self._effective_spec_for_deployment(bundle, deployment)
            if self._has_strategy_spec_document(bundle)
            else None
        )
        effective_bundle = (
            bundle.model_copy(update={"normalized_spec": effective_spec})
            if effective_spec is not None and hasattr(bundle, "model_copy")
            else bundle
        )
        workflow = self._build_workflow_definition(effective_bundle, dict(deployment))
        issues = StrategyStudioWorkflowEngine().validate(workflow)
        errors = [issue for issue in issues if issue.severity == "error"]
        if errors:
            details = "; ".join(
                " ".join(
                    part
                    for part in (
                        f"[{issue.code}]" if issue.code else "",
                        f"{issue.path}:" if issue.path else "",
                        issue.message,
                    )
                    if part
                )
                for issue in errors
            )
            raise ValueError(f"deployment_workflow_invalid: {details}")
        return {
            "ok": True,
            "issues": [issue.model_dump(by_alias=True, mode="json") for issue in issues],
        }

    def _agent_signal_nodes(
        self,
        bundle: StrategyPackageBundle,
        deployment: Mapping[str, Any] | None = None,
    ) -> list[StrategyStudioWorkflowNode]:
        if getattr(bundle.normalized_spec, 'screener_strategy_spec', None) is not None:
            # A native dynamic rule program is not a fixed-subscription Agent graph.
            return []
        workflow = self._build_workflow_definition(bundle, dict(deployment or {}))
        return [node for node in workflow.nodes if node.type == "decision.agent_signal"]

    async def _require_agent_provider_ready(
        self,
        bundle: StrategyPackageBundle,
        deployment: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        nodes = self._agent_signal_nodes(bundle, deployment)
        if not nodes:
            return None
        provider = self._agent_provider_status_provider
        if provider is None:
            raise RuntimeError("agent_llm_provider_unavailable")
        status_payload = await provider()
        status = dict(status_payload) if isinstance(status_payload, Mapping) else {}
        if status.get("configured") is not True or status.get("enabled") is not True:
            raise ValueError("agent_llm_provider_not_configured")
        return {
            "configured": True,
            "providerType": status.get("providerType"),
            "name": status.get("name"),
            "model": status.get("model"),
            "agentNodeCount": len(nodes),
        }

    @staticmethod
    def _runtime_trigger_payload(trigger: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if trigger is None:
            return None
        keys = (
            "subscriptionId",
            "symbol",
            "timeframe",
            "timestamp",
            "barTimestamp",
            "barStart",
            "barEnd",
            "isClosed",
            "barSource",
        )
        payload = {key: trigger.get(key) for key in keys if key in trigger}
        return payload or None

    def _resolve_signal_node_id(self, bundle: StrategyPackageBundle) -> str:
        stage_runtime = StageGraphRuntime(bundle.normalized_spec.stage_graph_spec)
        plans = stage_runtime.iter_dispatchable_nodes(StageGraphExecutionContext(mode="realtime"))
        signal_plan = next(
            (
                plan
                for plan in plans
                if plan.output_object_type in {"TradeSignal", "OrderIntent"}
                or "signal" in plan.type.lower()
                or "intent" in plan.type.lower()
            ),
            plans[0] if plans else None,
        )
        return signal_plan.node_id if signal_plan is not None else "spec-runtime"

    async def _ensure_position_group(
        self,
        deployment: dict[str, Any],
        *,
        symbol: str,
        signal_node_id: str,
        contract_identity: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        identity_token = self._contract_identity_token(contract_identity) or symbol
        deployment_id = int(deployment["deployment_id"])
        version_id = int(deployment["version_id"])
        screener_deployment = self._is_screener_deployment(
            self._normalize_runtime_override(deployment.get("runtime_override"))
        )
        if screener_deployment:
            active_group_method = getattr(
                self.repository,
                "get_active_position_group_for_deployment_symbol",
                None,
            )
            if callable(active_group_method):
                active = await active_group_method(
                    deployment_id=deployment_id,
                    symbol=symbol,
                )
                if active is not None:
                    if int(active["version_id"]) != version_id:
                        raise RuntimeError("strategy_deployment_position_version_conflict")
                    return active
        base_group_key = f"spec:{deployment_id}:{identity_token}"
        group_key = base_group_key
        existing = await self.repository.get_position_group_by_key(group_key)
        if existing is not None and int(existing["version_id"]) != version_id:
            if str(existing.get("status") or "").lower() == "pending" or existing.get("net_quantity"):
                raise RuntimeError("strategy_deployment_position_version_conflict")
            # A flat handoff keeps the previous version's group and history.
            identity = f"{deployment_id}:{version_id}:{identity_token}"
            base_group_key = f"spec-v:{hashlib.sha256(identity.encode()).hexdigest()[:32]}"
            group_key = base_group_key
            existing = await self.repository.get_position_group_by_key(group_key)
        if existing is not None:
            if int(existing["version_id"]) != version_id:
                raise RuntimeError("strategy_deployment_position_version_conflict")
            if (
                not screener_deployment
                or str(existing.get("status") or "open").lower() != "closed"
            ):
                return existing
            group_key = f"{base_group_key}:trade:{uuid.uuid4().hex[:12]}"
        return await self.repository.create_position_group(
            group_key=group_key,
            package_id=int(deployment["package_id"]),
            version_id=version_id,
            deployment_id=deployment_id,
            symbol=symbol,
            metadata={
                "signalNodeId": signal_node_id,
                "source": "strategy_spec_runtime",
                **dict(contract_identity or {}),
            },
        )

    @staticmethod
    def _contract_identity_token(identity: Mapping[str, Any] | None) -> str | None:
        if not isinstance(identity, Mapping):
            return None
        symbol = str(identity.get("symbol") or "").strip().upper()
        sec_type = str(identity.get("sec_type") or identity.get("secType") or "").strip().upper()
        contract_id = identity.get("contract_id") or identity.get("contractId")
        if contract_id is not None:
            try:
                normalized_contract_id = int(contract_id)
            except (TypeError, ValueError):
                normalized_contract_id = 0
            if normalized_contract_id > 0:
                return f"conid:{normalized_contract_id}"
        local_symbol = (
            str(identity.get("local_symbol") or identity.get("localSymbol") or "").strip().upper()
        )
        if local_symbol:
            if sec_type == "FUT" and not StrategySpecService._is_explicit_future_local_symbol(
                local_symbol,
                symbol=symbol,
            ):
                return None
            return f"local:{local_symbol}"
        last_trade_date = str(
            identity.get("last_trade_date") or identity.get("lastTradeDate") or ""
        ).strip()
        if last_trade_date:
            symbol = str(identity.get("symbol") or "").strip().upper()
            return f"expiry:{symbol}:{last_trade_date}"
        return None

    @staticmethod
    def _is_index_future_symbol(symbol: str | None) -> bool:
        token = str(symbol or "").strip().upper()
        roots = ("MES", "MNQ", "ES", "NQ", "YM", "MYM", "RTY", "M2K")
        return any(token == root or token.startswith(root) for root in roots)

    @staticmethod
    def _is_explicit_future_local_symbol(local_symbol: str | None, *, symbol: str | None = None) -> bool:
        token = re.sub(r"\s+", "", str(local_symbol or "").strip().upper())
        if not token:
            return False
        symbol_token = re.sub(r"\s+", "", str(symbol or "").strip().upper())
        if symbol_token and token == symbol_token:
            return False
        return re.fullmatch(r"[A-Z]{1,3}[FGHJKMNQUVXZ]\d{1,4}", token) is not None

    def _resolve_runtime_contract_identity(
        self,
        *,
        symbol: str,
        signal: Mapping[str, Any],
        trigger: Mapping[str, Any] | None,
        workflow_summary: Mapping[str, Any] | None,
        workflow_trace: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        sources: list[Mapping[str, Any]] = []

        def add_source(value: Any) -> None:
            if isinstance(value, Mapping):
                sources.append(value)
                metadata = value.get("metadata")
                if isinstance(metadata, Mapping):
                    sources.append(metadata)
                payload = value.get("payload")
                if isinstance(payload, Mapping):
                    sources.append(payload)

        add_source(signal)
        add_source(trigger)
        add_source(workflow_summary)
        add_source(workflow_trace)
        local_symbol: str | None = None
        last_trade_date: str | None = None
        sec_type: str | None = None
        exchange: str | None = None
        currency: str | None = None
        contract_id: int | None = None
        for source in sources:
            if local_symbol is None:
                local_symbol = self._string_or_none(
                    source.get("local_symbol")
                    or source.get("localSymbol")
                    or source.get("ib_local_symbol")
                    or source.get("ibLocalSymbol")
                )
            if contract_id is None:
                contract_id = self._coerce_int(
                    source.get("contract_id")
                    or source.get("contractId")
                    or source.get("con_id")
                    or source.get("conId")
                    or source.get("ib_contract_id")
                    or source.get("ibContractId")
                )
            if last_trade_date is None:
                last_trade_date = self._string_or_none(
                    source.get("last_trade_date")
                    or source.get("lastTradeDate")
                    or source.get("lastTradeDateOrContractMonth")
                    or source.get("expiry")
                    or source.get("expiration")
                )
            if sec_type is None:
                sec_type = self._string_or_none(source.get("sec_type") or source.get("secType"))
            if exchange is None:
                exchange = self._string_or_none(source.get("exchange"))
            if currency is None:
                currency = self._string_or_none(source.get("currency"))
        if sec_type is not None:
            sec_type = sec_type.strip().upper()
        if sec_type is None and self._is_index_future_symbol(symbol):
            sec_type = "FUT"
        if sec_type == "FUT":
            exchange = exchange or "CME"
            currency = currency or "USD"
        return {
            "symbol": symbol,
            "sec_type": sec_type,
            "secType": sec_type,
            "exchange": exchange,
            "currency": currency,
            "local_symbol": local_symbol,
            "localSymbol": local_symbol,
            "contract_id": contract_id,
            "contractId": contract_id,
            "last_trade_date": last_trade_date,
            "lastTradeDate": last_trade_date,
        }

    async def _resolve_strategy_runtime_contract_identity(
        self,
        *,
        symbol: str,
    ) -> dict[str, Any]:
        identity: dict[str, Any] = {
            "symbol": symbol,
            "sec_type": "FUT" if self._is_index_future_symbol(symbol) else None,
            "secType": "FUT" if self._is_index_future_symbol(symbol) else None,
            "exchange": "CME" if self._is_index_future_symbol(symbol) else None,
            "currency": "USD" if self._is_index_future_symbol(symbol) else None,
            "local_symbol": None,
            "localSymbol": None,
            "contract_id": None,
            "contractId": None,
            "last_trade_date": None,
            "lastTradeDate": None,
        }
        cached = self._runtime_contract_identity_cache.get(symbol)
        now_mono = time_module.monotonic()
        if cached is not None:
            expires_at, cached_identity = cached
            if expires_at > now_mono:
                return dict(cached_identity)
            self._runtime_contract_identity_cache.pop(symbol, None)
        if self._broker_contract_qualifier is not None:
            try:
                qualified = await self._broker_contract_qualifier({"symbol": symbol})
            except Exception as exc:
                LOGGER.warning(
                    "Unable to qualify Strategy Spec runtime contract for %s: %s",
                    symbol,
                    exc,
                )
            else:
                self._populate_runtime_contract_identity(identity, [qualified])
                if self._contract_identity_token(identity) is not None:
                    self._runtime_contract_identity_cache[symbol] = (
                        now_mono + self._runtime_contract_identity_ttl_seconds,
                        dict(identity),
                    )
                    return identity
        spec_identity = self._resolve_spec_contract_identity_from_symbol(symbol)
        self._populate_runtime_contract_identity(identity, [spec_identity])
        if self._contract_identity_token(identity) is not None:
            self._runtime_contract_identity_cache[symbol] = (
                now_mono + self._runtime_contract_identity_ttl_seconds,
                dict(identity),
            )
            return identity
        market_data_client = await self._ensure_market_data_client()
        if market_data_client is None:
            self._populate_runtime_contract_identity(
                identity,
                [self._build_runtime_contract_identity_from_contract_factory(symbol)],
            )
            if self._contract_identity_token(identity) is not None:
                self._runtime_contract_identity_cache[symbol] = (
                    now_mono + self._runtime_contract_identity_ttl_seconds,
                    dict(identity),
                )
            return identity
        list_subscriptions = getattr(market_data_client, "list_subscriptions", None)
        if callable(list_subscriptions):
            try:
                subscription_configs = await list_subscriptions(
                    include_historical=False,
                    symbols=[symbol],
                    cache_ttl_seconds=2.0,
                )
            except Exception as exc:
                LOGGER.warning(
                    "Unable to inspect Strategy Spec runtime contract subscription identity for %s: %s",
                    symbol,
                    exc,
                )
            else:
                subscription_sources: list[Mapping[str, Any]] = []
                for config in subscription_configs or []:
                    if hasattr(config, "model_dump"):
                        payload = config.model_dump(mode="python", exclude_none=True)
                    elif isinstance(config, Mapping):
                        payload = dict(config)
                    else:
                        payload = {}
                    config_symbol = self._string_or_none(payload.get("symbol"))
                    if config_symbol is not None and config_symbol.strip().upper() != symbol:
                        continue
                    subscription_sources.append(payload)
                    for key in (
                        "metadata",
                        "symbol_state",
                        "symbol_metadata",
                        "contract",
                        "contractIdentity",
                    ):
                        nested = payload.get(key)
                        if isinstance(nested, Mapping):
                            subscription_sources.append(nested)
                self._populate_runtime_contract_identity(identity, subscription_sources)
                if self._contract_identity_token(identity) is not None:
                    self._runtime_contract_identity_cache[symbol] = (
                        now_mono + self._runtime_contract_identity_ttl_seconds,
                        dict(identity),
                    )
                    return identity
        try:
            latest_price = await market_data_client.fetch_latest_price(symbol)
        except Exception as exc:
            LOGGER.warning(
                "Unable to prepare Strategy Spec runtime contract identity for %s: %s",
                symbol,
                exc,
            )
            self._populate_runtime_contract_identity(
                identity,
                [self._build_runtime_contract_identity_from_contract_factory(symbol)],
            )
            if self._contract_identity_token(identity) is not None:
                self._runtime_contract_identity_cache[symbol] = (
                    now_mono + self._runtime_contract_identity_ttl_seconds,
                    dict(identity),
                )
            return identity
        if hasattr(latest_price, "model_dump"):
            payload = latest_price.model_dump(mode="python")
        elif isinstance(latest_price, Mapping):
            payload = dict(latest_price)
        else:
            payload = {}
        metadata = payload.get("metadata")
        sources: list[Mapping[str, Any]] = [payload]
        if isinstance(metadata, Mapping):
            sources.append(metadata)
            latest_metadata = metadata.get("latest_price")
            if isinstance(latest_metadata, Mapping):
                source_metadata = latest_metadata.get("metadata")
                if isinstance(source_metadata, Mapping):
                    sources.append(source_metadata)
        self._populate_runtime_contract_identity(identity, sources)
        if self._contract_identity_token(identity) is None:
            self._populate_runtime_contract_identity(
                identity,
                [self._build_runtime_contract_identity_from_contract_factory(symbol)],
            )
        if self._contract_identity_token(identity) is not None:
            self._runtime_contract_identity_cache[symbol] = (
                now_mono + self._runtime_contract_identity_ttl_seconds,
                dict(identity),
            )
        return identity

    def _build_runtime_contract_identity_from_contract_factory(self, symbol: str) -> dict[str, Any]:
        identity: dict[str, Any] = {"symbol": symbol}
        if not self._is_index_future_symbol(symbol):
            return identity
        try:
            result = self._contract_factory.build(
                ContractParams(
                    symbol=symbol,
                    sec_type="FUT",
                    exchange="CME",
                    currency="USD",
                    metadata={"reference_date": datetime.now(timezone.utc)},
                )
            )
        except Exception as exc:
            LOGGER.warning(
                "Unable to build Strategy Spec runtime futures contract identity for %s: %s",
                symbol,
                exc,
            )
            return identity
        contract = result.contract
        last_trade_date = self._string_or_none(
            getattr(contract, "lastTradeDateOrContractMonth", None)
        )
        local_symbol = self._string_or_none(
            result.local_symbol or getattr(contract, "localSymbol", None)
        )
        if local_symbol is not None and not self._is_explicit_future_local_symbol(
            local_symbol,
            symbol=symbol,
        ):
            local_symbol = None
        contract_id = self._coerce_int(getattr(contract, "conId", None))
        if contract_id is not None and contract_id <= 0:
            contract_id = None
        identity.update(
            {
                "sec_type": "FUT",
                "secType": "FUT",
                "exchange": result.exchange or "CME",
                "currency": result.currency or "USD",
                "local_symbol": local_symbol,
                "localSymbol": local_symbol,
                "contract_id": contract_id,
                "contractId": contract_id,
                "last_trade_date": last_trade_date,
                "lastTradeDate": last_trade_date,
            }
        )
        return identity

    def _resolve_spec_contract_identity_from_symbol(self, symbol: str) -> dict[str, Any]:
        identity: dict[str, Any] = {"symbol": symbol}
        if not self._is_index_future_symbol(symbol):
            return identity
        identity.update(
            {
                "sec_type": "FUT",
                "secType": "FUT",
                "exchange": "CME",
                "currency": "USD",
                "local_symbol": None,
                "localSymbol": None,
                "contract_id": None,
                "contractId": None,
                "last_trade_date": None,
                "lastTradeDate": None,
            }
        )
        return identity

    def _populate_runtime_contract_identity(
        self,
        identity: dict[str, Any],
        sources: Iterable[Mapping[str, Any]],
    ) -> None:
        source_list = list(sources)
        seen_source_ids = {id(source) for source in source_list}
        for source in source_list:
            for nested_key in (
                "latest_price",
                "metadata",
                "contract",
                "contractIdentity",
                "symbol_state",
                "symbol_metadata",
            ):
                nested = source.get(nested_key)
                if isinstance(nested, Mapping) and id(nested) not in seen_source_ids:
                    source_list.append(nested)
                    seen_source_ids.add(id(nested))
            for nested_key in ("attachments", "subscribers", "references"):
                nested_items = source.get(nested_key)
                if not isinstance(nested_items, Iterable) or isinstance(
                    nested_items, (str, bytes, Mapping)
                ):
                    continue
                for item in nested_items:
                    if not isinstance(item, Mapping) or id(item) in seen_source_ids:
                        continue
                    source_list.append(item)
                    seen_source_ids.add(id(item))
        for source in source_list:
            if identity.get("local_symbol") is None and identity.get("localSymbol") is None:
                local_symbol = self._string_or_none(
                    source.get("local_symbol")
                    or source.get("localSymbol")
                    or source.get("ib_local_symbol")
                    or source.get("ibLocalSymbol")
                )
                if local_symbol is not None:
                    sec_type = self._string_or_none(
                        identity.get("sec_type")
                        or identity.get("secType")
                        or source.get("sec_type")
                        or source.get("secType")
                    )
                    symbol = self._string_or_none(identity.get("symbol") or source.get("symbol"))
                    if (
                        sec_type is not None
                        and sec_type.strip().upper() == "FUT"
                        and not self._is_explicit_future_local_symbol(
                            local_symbol,
                            symbol=symbol,
                        )
                    ):
                        continue
                    identity["local_symbol"] = local_symbol
                    identity["localSymbol"] = local_symbol
            if identity.get("contract_id") is None and identity.get("contractId") is None:
                contract_id = self._coerce_int(
                    source.get("contract_id")
                    or source.get("contractId")
                    or source.get("con_id")
                    or source.get("conId")
                    or source.get("ib_contract_id")
                    or source.get("ibContractId")
                )
                if contract_id is not None:
                    identity["contract_id"] = contract_id
                    identity["contractId"] = contract_id
            if identity.get("last_trade_date") is None and identity.get("lastTradeDate") is None:
                last_trade_date = self._string_or_none(
                    source.get("last_trade_date")
                    or source.get("lastTradeDate")
                    or source.get("lastTradeDateOrContractMonth")
                    or source.get("expiry")
                    or source.get("expiration")
                )
                if last_trade_date is not None:
                    identity["last_trade_date"] = last_trade_date
                    identity["lastTradeDate"] = last_trade_date
            if identity.get("exchange") is None:
                exchange = self._string_or_none(source.get("exchange"))
                if exchange is not None:
                    identity["exchange"] = exchange
            if identity.get("currency") is None:
                currency = self._string_or_none(source.get("currency"))
                if currency is not None:
                    identity["currency"] = currency
            if identity.get("sec_type") is None and identity.get("secType") is None:
                sec_type = self._string_or_none(source.get("sec_type") or source.get("secType"))
                if sec_type is not None:
                    identity["sec_type"] = sec_type.strip().upper()
                    identity["secType"] = sec_type.strip().upper()

    @staticmethod
    def _resolve_daily_trade_limit_rule(effective_spec: Any) -> dict[str, Any] | None:
        risk_spec = getattr(effective_spec, "risk_management_spec", None)
        rules = getattr(risk_spec, "rules", None)
        if not isinstance(rules, Mapping):
            return None
        pre_entry_rules = rules.get("preEntry") or rules.get("pre_entry") or []
        if not isinstance(pre_entry_rules, Iterable) or isinstance(pre_entry_rules, (str, bytes, Mapping)):
            return None
        for rule in pre_entry_rules:
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            rule_type = str(
                rule.get("type")
                or rule.get("ruleType")
                or ""
            ).strip()
            if rule_type != "daily_trade_limit":
                continue
            params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
            try:
                max_trades = int(float(params.get("maxTradesPerDay") or params.get("max_trades_per_day") or 0))
            except (TypeError, ValueError):
                max_trades = 0
            if max_trades <= 0:
                continue
            rule_id = str(rule.get("ruleId") or rule.get("rule_id") or "").strip()
            if not rule_id:
                continue
            return {
                "ruleId": rule_id,
                "type": "daily_trade_limit",
                "scope": "preEntry",
                "params": dict(params),
                "maxTradesPerDay": max_trades,
            }
        return None

    @staticmethod
    def _trading_day_window_utc(now: datetime | None = None) -> tuple[datetime, datetime, str]:
        current_utc = now or datetime.now(timezone.utc)
        if current_utc.tzinfo is None:
            current_utc = current_utc.replace(tzinfo=timezone.utc)
        trading_now = current_utc.astimezone(_TRADING_TIMEZONE)
        trading_start = datetime.combine(
            trading_now.date(),
            datetime.min.time(),
            tzinfo=_TRADING_TIMEZONE,
        )
        next_trading_start = trading_start + timedelta(days=1)
        return (
            trading_start.astimezone(timezone.utc),
            next_trading_start.astimezone(timezone.utc),
            trading_now.date().isoformat(),
        )

    @staticmethod
    def _format_db_utc(value: datetime) -> str:
        current = value
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")

    async def _evaluate_daily_trade_limit(
        self,
        *,
        deployment: dict[str, Any],
        effective_spec: Any,
    ) -> dict[str, Any] | None:
        rule = self._resolve_daily_trade_limit_rule(effective_spec)
        if rule is None:
            return None
        day_start_utc, next_day_start_utc, trading_date = self._trading_day_window_utc()
        count_method = getattr(self.repository, "count_entry_orders_for_spec", None)
        if not callable(count_method):
            raise RuntimeError("daily trade limit cannot be evaluated: repository count is unavailable")
        current_count = await count_method(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]),
            start_time=self._format_db_utc(day_start_utc),
            end_time=self._format_db_utc(next_day_start_utc - timedelta(microseconds=1)),
            filled_only=True,
        )
        shared_result = evaluate_runtime_risk_rule(
            rule,
            scope="preEntry",
            signal={"timestamp": f"{trading_date}T00:00:00+00:00"},
            trade_count_by_day={trading_date: int(current_count)},
        )
        if shared_result is None:
            return None
        metrics = (
            shared_result.get("metrics")
            if isinstance(shared_result.get("metrics"), Mapping)
            else {}
        )
        max_trades = int(metrics.get("maxTradesPerDay") or rule["maxTradesPerDay"])
        return {
            **rule,
            "currentTrades": current_count,
            "currentTradesForDay": metrics.get("currentTradesForDay", current_count),
            "tradingDate": trading_date,
            "dayStartUtc": day_start_utc.isoformat(),
            "dayEndUtc": next_day_start_utc.isoformat(),
            "blocked": shared_result.get("decision") == "block",
            "reason": shared_result.get("reason"),
            "ruleResult": shared_result,
            "maxTradesPerDay": max_trades,
        }

    async def _evaluate_max_completed_trades(
        self,
        *,
        deployment: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        max_completed_trades = self._resolve_max_completed_trades(deployment)
        if max_completed_trades is None:
            return None
        count_method = getattr(self.repository, "count_completed_trades_for_spec", None)
        if not callable(count_method):
            raise RuntimeError(
                "max completed trades cannot be evaluated: repository count is unavailable"
            )
        current_count = await count_method(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]),
        )
        current_completed_trades = int(current_count or 0)
        return {
            "ruleId": "max_completed_trades",
            "currentCompletedTrades": current_completed_trades,
            "maxCompletedTrades": max_completed_trades,
            "blocked": current_completed_trades >= max_completed_trades,
            "reason": (
                "maximum completed trades reached: "
                f"{current_completed_trades} >= {max_completed_trades}"
                if current_completed_trades >= max_completed_trades
                else None
            ),
        }

    async def _stop_deployment_if_completed_trade_limit_reached(
        self,
        deployment: Mapping[str, Any],
        *,
        evaluation: Mapping[str, Any] | None = None,
    ) -> bool:
        if not self._is_screener_deployment(
            self._normalize_runtime_override(deployment.get("runtime_override"))
        ):
            return False
        async with self._completed_trade_limit_lock:
            deployment_id = int(deployment.get("deployment_id") or 0)
            current = await self.repository.get_deployment(deployment_id)
            if current is None or str(current.get("status") or "").lower() != "running":
                return False
            result = (
                dict(evaluation)
                if isinstance(evaluation, Mapping)
                else await self._evaluate_max_completed_trades(deployment=current)
            )
            if not result or result.get("blocked") is not True:
                return False
            await self.repository.record_event(
                package_id=int(current["package_id"]),
                version_id=int(current["version_id"]),
                deployment_id=deployment_id,
                run_id=current.get("run_id"),
                event_scope="runtime",
                event_type="deployment",
                event_name="strategy_spec.deployment.completed_trade_limit_reached",
                trace_type="deployment",
                trace_id=f"deployment:{deployment_id}:completed-trade-limit",
                severity="info",
                payload={
                    "deploymentId": deployment_id,
                    "currentCompletedTrades": result.get("currentCompletedTrades"),
                    "maxCompletedTrades": result.get("maxCompletedTrades"),
                },
            )
            await self.stop_deployment(deployment_id)
            return True

    @classmethod
    def _runtime_uses_ml_authority(
        cls, deployment: Mapping[str, Any], effective_spec: Any,
    ) -> bool:
        override = cls._normalize_runtime_override(deployment.get("runtime_override"))
        extensions = cls._mapping_or_attr(effective_spec, "extensions")
        return (
            str(deployment.get("package_type") or "").strip().upper() == "ML_STRATEGY_PACKAGE"
            or "mlRuntime" in override
            or isinstance(extensions, Mapping) and "mlRuntime" in extensions
        )

    @classmethod
    def _runtime_reverse_signal_enabled(cls, effective_spec: Any) -> bool:
        """Gate on the executable effective EE, never a template or rule ID."""
        ee = cls._mapping_or_attr(effective_spec, "exit_engine_spec", "exitEngineSpec")
        if cls._mapping_or_attr(ee, "enabled") is not True:
            return False
        strategy_ee = cls._mapping_or_attr(ee, "strategy_ee_spec", "strategyEESpec")
        layers = cls._mapping_or_attr(strategy_ee, "layers")
        for rule in cls._mapping_or_attr(layers, "state") or []:
            if cls._mapping_or_attr(rule, "enabled") is not True:
                continue
            params = cls._mapping_or_attr(rule, "params")
            if resolve_ee_rule_semantic(
                cls._mapping_or_attr(rule, "type"),
                params if isinstance(params, Mapping) else None,
            ) == "reverse_signal.reduce_then_close":
                return True
        return False

    @classmethod
    def _runtime_exit_observation_diagnostic(
        cls, *, deployment: Mapping[str, Any], effective_spec: Any,
        ml_runtime_spec: Any,
    ) -> dict[str, Any]:
        """Describe the effective routing gate without granting exit authority.

        Only policy identity and enablement are exposed. Targets, parameters,
        positions and account data are deliberately excluded.
        """
        ee = cls._mapping_or_attr(effective_spec, "exit_engine_spec", "exitEngineSpec")
        strategy_ee = cls._mapping_or_attr(ee, "strategy_ee_spec", "strategyEESpec")
        layers = cls._mapping_or_attr(strategy_ee, "layers")
        reverse_rules = []
        for rule in cls._mapping_or_attr(layers, "state") or []:
            params = cls._mapping_or_attr(rule, "params")
            semantic = resolve_ee_rule_semantic(
                cls._mapping_or_attr(rule, "type"),
                params if isinstance(params, Mapping) else None,
            )
            if semantic == "reverse_signal.reduce_then_close":
                reverse_rules.append({
                    "ruleId": cls._mapping_or_attr(rule, "rule_id", "ruleId"),
                    "semantic": semantic,
                    "enabled": cls._mapping_or_attr(rule, "enabled") is True,
                })
        ml_authority = ml_runtime_spec is not None or cls._runtime_uses_ml_authority(
            deployment, effective_spec,
        )
        if ml_authority:
            reason = "exit_signal_observation_ml_authority"
        elif ee is None:
            reason = "exit_signal_observation_exit_engine_missing"
        elif cls._mapping_or_attr(ee, "enabled") is not True:
            reason = "exit_signal_observation_exit_engine_disabled"
        elif strategy_ee is None:
            reason = "exit_signal_observation_strategy_exit_policy_missing"
        elif not reverse_rules:
            reason = "exit_signal_observation_reverse_signal_rule_missing"
        elif not any(rule["enabled"] for rule in reverse_rules):
            reason = "exit_signal_observation_reverse_signal_rule_disabled"
        else:
            # Enabled Risk routing normally consumes every exit, even a reject.
            # Do not invent a policy-disabled explanation if one reaches here.
            reason = "exit_signal_observation_not_consumed_by_risk_route"
        effective_hash = None
        if isinstance(effective_spec, StrategySpecDocument):
            try:
                effective_hash = compute_strategy_spec_hash(effective_spec)
            except Exception:
                # Observability must not interrupt otherwise valid signal flow.
                # No raw exception text or policy contents enter the log.
                pass
        return {
            "observationReason": reason,
            "exitPolicy": {
                "diagnosticOnly": True,
                "deploymentId": deployment.get("deployment_id"),
                "specVersionId": deployment.get("version_id"),
                "workflowId": cls._mapping_or_attr(
                    cls._mapping_or_attr(effective_spec, "metadata"), "workflow_id", "workflowId",
                ),
                "effectiveSpecHash": effective_hash,
                "effectiveSpecHashStatus": "AVAILABLE" if effective_hash else "UNAVAILABLE",
                "eeSpecId": cls._mapping_or_attr(ee, "ee_spec_id", "eeSpecId"),
                "schemaVersion": cls._mapping_or_attr(ee, "schema_version", "schemaVersion"),
                "templateId": cls._mapping_or_attr(strategy_ee, "template_id", "templateId"),
                "enabled": cls._mapping_or_attr(ee, "enabled"),
                "reverseSignalEnabled": cls._runtime_reverse_signal_enabled(effective_spec),
                "mlAuthority": ml_authority,
                "reverseSignalRules": reverse_rules,
            },
        }

    @classmethod
    def _runtime_signal_market_bar(
        cls, *, symbol: str, trigger: Mapping[str, Any], workflow: Any,
        workflow_inputs: Mapping[str, Any] | None,
        source_timeframe: str | None = None,
    ) -> dict[str, Any] | None:
        """Select an actual closed source row, never a signal price or later quote."""
        if trigger.get("isClosed") is not True or workflow is None or not workflow_inputs:
            return None
        timeframe = _normalize_runtime_timeframe(source_timeframe or trigger.get("timeframe"))
        end_at = cls._parse_utc_datetime(trigger.get("timestamp"))
        if not timeframe or end_at is None:
            return None
        profile = getattr(workflow, "execution_profile", None)
        matches: list[dict[str, Any]] = []
        for node in list(getattr(workflow, "nodes", []) or []):
            if str(node.type or "").strip().lower() not in {"source.market_bars", "input.market_bars"}:
                continue
            config = dict(node.config or {})
            node_symbol = str(config.get("symbol") or getattr(profile, "symbol", None) or "").strip().upper()
            node_timeframe = _normalize_runtime_timeframe(config.get("timeframe") or getattr(profile, "timeframe", None))
            if node_symbol != symbol or node_timeframe != timeframe:
                continue
            rows = workflow_inputs.get(node.node_id)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, Mapping) or row.get("is_closed") is not True:
                    continue
                if str(row.get("symbol") or node_symbol).strip().upper() != symbol:
                    continue
                if _normalize_runtime_timeframe(row.get("timeframe") or node_timeframe) != timeframe:
                    continue
                row_end = cls._parse_utc_datetime(row.get("end"))
                row_start = cls._parse_utc_datetime(row.get("start") or row.get("timestamp"))
                if row_end != end_at or row_start is None:
                    continue
                candidate = {
                    "symbol": symbol, "timeframe": timeframe,
                    "start": row_start.isoformat(), "end": row_end.isoformat(), "is_closed": True,
                    **{key: row.get(key) for key in ("open", "high", "low", "close")},
                    **{key: row[key] for key in ("volume", "averageVolume") if key in row},
                }
                if candidate not in matches:
                    matches.append(candidate)
        # Conflicting provider rows cannot establish one authoritative close.
        return matches[0] if len(matches) == 1 else None

    @classmethod
    def _runtime_signal_confirmed_bars(
        cls, *, symbol: str, trigger: Mapping[str, Any], workflow: Any,
        workflow_inputs: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """Carry source evidence for simultaneous closes, not cached stale frames."""
        if workflow is None or not workflow_inputs or trigger.get("isClosed") is not True:
            return []
        profile = getattr(workflow, "execution_profile", None)
        source_timeframes: set[str] = set()
        for node in list(getattr(workflow, "nodes", []) or []):
            if str(node.type or "").strip().lower() not in {"source.market_bars", "input.market_bars"}:
                continue
            config = dict(node.config or {})
            node_symbol = str(config.get("symbol") or getattr(profile, "symbol", None) or "").strip().upper()
            timeframe = _normalize_runtime_timeframe(config.get("timeframe") or getattr(profile, "timeframe", None))
            if node_symbol == symbol and timeframe:
                source_timeframes.add(timeframe)
        confirmed: list[dict[str, Any]] = []
        for timeframe in sorted(source_timeframes):
            bar = cls._runtime_signal_market_bar(
                symbol=symbol, trigger=trigger, workflow=workflow, workflow_inputs=workflow_inputs,
                source_timeframe=timeframe,
            )
            if bar is not None:
                confirmed.append(bar)
        return confirmed

    async def _route_runtime_signals_to_risk(
        self,
        *,
        signals: list[dict[str, Any]],
        deployment: Mapping[str, Any],
        effective_spec: Any,
        ml_runtime_spec: Any,
        runtime_symbol: str,
        signal_node_id: str,
        trigger: Mapping[str, Any] | None,
        workflow_summary: Mapping[str, Any] | None,
        workflow_trace: Mapping[str, Any] | None,
        workflow: Any = None,
        workflow_inputs: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Let Risk consume complete contract batches before any entry is attempted.

        This transport owns neither positions nor EE decisions. Only an explicit,
        unambiguous allow_entry receipt may rejoin the existing entry pipeline.
        """
        if (
            ml_runtime_spec is not None
            or self._runtime_uses_ml_authority(deployment, effective_spec)
            or not self._runtime_reverse_signal_enabled(effective_spec)
            or not signals
        ):
            return signals

        scope = {
            "workflowId": effective_spec.metadata.workflow_id,
            "strategyId": str(deployment.get("package_key") or ""),
            # Registration hashes the effective document, including overlays.
            "specHash": compute_strategy_spec_hash(effective_spec),
            "deploymentId": int(deployment.get("deployment_id") or 0),
        }
        trigger = trigger or {}
        batches: dict[tuple[str, str | None], dict[str, Any]] = {}
        indexed_signals: list[tuple[str, dict[str, Any]]] = []

        def digest(value: Any) -> str:
            return hashlib.sha256(json.dumps(
                value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()

        for signal in signals:
            symbol = str(signal.get("symbol") or runtime_symbol or "").strip().upper()
            identity = self._resolve_runtime_contract_identity(
                symbol=symbol, signal=signal, trigger=trigger,
                workflow_summary=workflow_summary, workflow_trace=workflow_trace,
            )
            contract_token = self._contract_identity_token(identity)
            key = (symbol, contract_token)
            batch = batches.setdefault(key, {
                **scope,
                "symbol": symbol,
                "contractId": self._coerce_int(identity.get("contract_id")),
                "localSymbol": self._string_or_none(identity.get("local_symbol")),
                "marketTimestamp": trigger.get("timestamp"),
                "marketTimeframe": _normalize_runtime_timeframe(trigger.get("timeframe")),
                "marketBar": self._runtime_signal_market_bar(
                    symbol=symbol, trigger=trigger, workflow=workflow, workflow_inputs=workflow_inputs,
                ),
                "confirmedBars": self._runtime_signal_confirmed_bars(
                    symbol=symbol, trigger=trigger, workflow=workflow, workflow_inputs=workflow_inputs,
                ),
                **{key: trigger[source] for key, source in (
                    ("marketBarTimestamp", "barTimestamp"),
                    ("marketBarStart", "barStart"),
                    ("marketBarEnd", "barEnd"),
                ) if trigger.get(source) is not None},
                # A timeframe alone is not evidence of a completed bar.
                "isBarClose": trigger.get("isClosed") is True,
                "signals": {},
            })
            wire_signal = {
                "action": str(signal.get("action") or "").strip().upper(),
                "routeKey": signal.get("routeKey"),
                "routeEpisodeId": signal.get("routeEpisodeId"),
                "producerNodeId": signal.get("producerNodeId"),
                "timestamp": signal.get("timestamp"),
            }
            signal_id = "strategy-signal-" + digest({
                **scope, "symbol": symbol, "contract": contract_token, **wire_signal,
            })
            if signal_id in batch["signals"]:
                continue
            batch["signals"][signal_id] = {"signalId": signal_id, **wire_signal}
            indexed_signals.append((signal_id, signal))

        allowed: set[str] = set()
        original_signals = dict(indexed_signals)
        evaluate = getattr(self._risk_client, "evaluate_strategy_signals", None)
        for batch in batches.values():
            wire_signals = batch.pop("signals")
            request = {**batch, "signals": [wire_signals[key] for key in sorted(wire_signals)]}
            request_id = "strategy-signal-batch-" + digest(request)
            request["requestId"] = request_id
            events: list[Any] = []
            results: dict[str, Mapping[str, Any]] = {}
            failure: str | None = None
            error_detail: str | None = None
            if not callable(evaluate):
                failure = "strategy_signal_evaluation_unavailable"
            else:
                try:
                    response = await evaluate(request)
                except Exception as exc:
                    failure = "strategy_signal_evaluation_unavailable"
                    error_detail = str(exc)
                else:
                    rows = response.get("results") if isinstance(response, Mapping) else None
                    raw_events = response.get("events", []) if isinstance(response, Mapping) else None
                    if not isinstance(rows, list) or not isinstance(raw_events, list):
                        failure = "strategy_signal_response_invalid"
                    else:
                        events = raw_events
                        for row in rows:
                            result_id = row.get("signalId") if isinstance(row, Mapping) else None
                            if (
                                not isinstance(result_id, str)
                                or result_id not in wire_signals
                                or result_id in results
                                or not isinstance(row.get("disposition"), str)
                                or row.get("disposition") not in {"allow_entry", "consumed", "rejected"}
                            ):
                                failure = "strategy_signal_response_invalid"
                                break
                            results[result_id] = row
                        if set(results) != set(wire_signals):
                            failure = "strategy_signal_response_invalid"

            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=str(deployment.get("run_id") or ""),
                event_scope="runtime", event_type="risk", event_name="risk.exit_evaluated",
                trace_type="risk", trace_id=request_id, node_id=signal_node_id,
                severity="error" if failure else "info",
                payload={
                    **request, "results": list(results.values()), "events": events,
                    "reason": failure, "error": error_detail, "authority": "RISK_EXIT_ENGINE",
                },
            )
            for result_id, wire_signal in wire_signals.items():
                row = results.get(result_id) or {}
                disposition = "rejected" if failure else row.get("disposition")
                original_signal = original_signals[result_id]
                is_entry = (
                    wire_signal["action"] in {"BUY", "SELL"}
                    and str(original_signal.get("intentType") or "ENTRY").strip().upper() == "ENTRY"
                    and str(original_signal.get("positionEffect") or "OPEN").strip().upper()
                    in {"OPEN", "INCREASE"}
                )
                if disposition == "allow_entry" and is_entry:
                    allowed.add(result_id)
                    continue
                reason = failure or row.get("reason") or "strategy_signal_not_allowed_as_entry"
                if disposition == "allow_entry":
                    disposition = "rejected"
                    reason = "strategy_signal_not_allowed_as_entry"
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=str(deployment.get("run_id") or ""),
                    event_scope="runtime", event_type="signal", event_name="signal.ignored",
                    trace_type="signal", trace_id=f"{request_id}:{result_id}",
                    node_id=wire_signal.get("producerNodeId") or signal_node_id,
                    severity="info" if disposition == "consumed" else "warning",
                    payload={
                        **wire_signal, "symbol": batch["symbol"], "requestId": request_id,
                        "disposition": disposition, "reason": reason, "orderSubmitted": False,
                        "authority": "RISK_EXIT_ENGINE", "trigger": self._runtime_trigger_payload(trigger),
                    },
                )
        return [signal for signal_id, signal in indexed_signals if signal_id in allowed]

    async def _emit_runtime_signal_flow(
        self,
        *,
        deployment: dict[str, Any],
        bundle: StrategyPackageBundle,
        trigger: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        flow_started_at = time_module.perf_counter()
        last_mark = flow_started_at
        stage_durations_ms: dict[str, float] = {}

        def mark_stage(name: str) -> None:
            nonlocal last_mark
            now = time_module.perf_counter()
            stage_durations_ms[name] = round((now - last_mark) * 1000.0, 3)
            last_mark = now

        def log_flow(status: str, *, signal_count: int | None = None) -> None:
            LOGGER.info(
                "Strategy spec workflow flow completed",
                extra={
                    "event": "strategy_spec.runtime.workflow_flow_completed",
                    "deployment_id": int(deployment["deployment_id"]),
                    "run_id": run_id,
                    "status": status,
                    "trigger_timestamp": trigger.get("timestamp") if trigger is not None else None,
                    "trigger_timeframe": trigger.get("timeframe") if trigger is not None else None,
                    "signal_count": signal_count,
                    "total_duration_ms": round(
                        (time_module.perf_counter() - flow_started_at) * 1000.0,
                        3,
                    ),
                    "stage_durations_ms": stage_durations_ms,
                },
            )

        run_id = str(deployment.get("run_id") or "")
        effective_spec = (
            self._effective_spec_for_deployment(bundle, deployment)
            if self._has_strategy_spec_document(bundle)
            else None
        )
        effective_bundle = (
            bundle.model_copy(update={"normalized_spec": effective_spec})
            if effective_spec is not None and hasattr(bundle, "model_copy")
            else bundle
        )
        workflow = self._build_workflow_definition(effective_bundle, deployment)
        crypto_market = getattr(effective_spec, "crypto_market", None)
        bundle_manifest = getattr(bundle, "manifest", None)
        ml_runtime_spec = (
            self._require_verified_ml_runtime_spec(bundle)
            if str(getattr(bundle_manifest, "package_type", "") or "")
            .strip()
            .upper()
            == "ML_STRATEGY_PACKAGE"
            else None
        )
        workflow_events: list[dict[str, Any]] = []
        workflow_engine = StrategyStudioWorkflowEngine(
            market_data_client=self._market_data_client,
            event_emitter=lambda event: workflow_events.append(dict(event)),
        )
        variables: dict[str, Any] = {}
        if workflow.execution_profile.symbol:
            variables["symbol"] = workflow.execution_profile.symbol
        deployment_symbol = self._string_or_none(
            deployment.get("symbol_override") or deployment.get("symbol")
        )
        if not str(variables.get("symbol") or "").strip() and deployment_symbol is not None:
            variables["symbol"] = deployment_symbol
        variables["runtimeMode"] = "realtime"
        variables["__runtimeSignalState__"] = await self._build_runtime_signal_state(deployment)
        mark_stage("prepare_workflow")
        trigger_timeframe = (
            str(trigger.get("timeframe") or "").strip() if trigger is not None else ""
        )
        if trigger_timeframe:
            variables["timeframe"] = trigger_timeframe
            variables["triggerTimeframe"] = trigger_timeframe
        elif workflow.execution_profile.timeframe:
            variables["timeframe"] = workflow.execution_profile.timeframe
        trigger_timestamp = (
            str(trigger.get("timestamp") or "").strip() if trigger is not None else ""
        )
        if trigger_timestamp:
            variables["eventTimestamp"] = trigger_timestamp
        runtime_symbol = str(variables.get("symbol") or "").strip().upper()
        prepared_contract_identity: dict[str, Any] | None = None
        if runtime_symbol:
            runtime_contract_identity = await self._resolve_strategy_runtime_contract_identity(
                symbol=runtime_symbol
            )
            if self._contract_identity_token(runtime_contract_identity) is not None:
                prepared_contract_identity = dict(runtime_contract_identity)
            if self._is_index_future_symbol(runtime_symbol):
                token = self._contract_identity_token(runtime_contract_identity)
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="runtime",
                    event_name="runtime.contract_identity_prepared",
                    trace_type="runtime",
                    trace_id=f"contract-identity:{deployment['deployment_id']}:{runtime_symbol}",
                    severity="info" if token is not None else "warning",
                    payload={
                        "symbol": runtime_symbol,
                        "hasMarketDataClient": self._market_data_client is not None,
                        "hasEventPublisher": self._event_publisher is not None,
                        "hasContractToken": token is not None,
                        "contractIdentity": runtime_contract_identity,
                    },
                )
            if self._contract_identity_token(runtime_contract_identity) is not None:
                variables["contractIdentity"] = runtime_contract_identity
                variables["contract"] = runtime_contract_identity
        mark_stage("prepare_contract")
        from .feature_checkpoint_state import FeatureEvaluation, owns_checkpoint
        saved_feature = (deployment.get("runtime_state") or {}).get("featureCheckpointState") or {}
        restoring_feature = owns_checkpoint(workflow) and saved_feature.get("phase") == "pending"
        if restoring_feature:
            # Already accepted computation context, not a new market-data decision.
            # Current dispatch/risk guards below still run; do not require old bars
            # to remain in today's rolling cache or recompute the stored result.
            workflow_inputs = FeatureEvaluation(workflow, deployment, {}, variables, trigger).restored_inputs()
        else:
            workflow_inputs = await self._build_workflow_runtime_inputs(
                workflow=workflow,
                deployment=deployment,
                end_at=self._parse_utc_datetime(trigger_timestamp) if trigger_timestamp else None,
                trigger_timeframe=trigger_timeframe or None,
            )
        mark_stage("build_inputs")
        from .volume_profile_inputs import inspect_inputs, inspect_failed_inputs
        alignment_wait = None if restoring_feature else inspect_inputs(workflow, workflow_inputs)
        if alignment_wait is not None:
            deployment = await self._record_volume_profile_input_wait(deployment, alignment_wait, trigger)
            log_flow("inputs_waiting", signal_count=0)
            return deployment
        input_issues = [] if restoring_feature else self._workflow_market_input_issues(
            workflow=workflow,
            workflow_inputs=workflow_inputs,
            deployment=deployment,
            evaluation_at=(
                self._parse_utc_datetime(trigger_timestamp)
                if trigger_timestamp
                else datetime.now(timezone.utc)
            ),
            trigger_timeframe=trigger_timeframe or None,
        )
        if input_issues:
            self._queue_market_data_subscription_recovery(
                deployment,
                force_existing=False,
                subscription_ids=[
                    str(issue.get("subscriptionId") or "").strip()
                    for issue in input_issues
                    if str(issue.get("subscriptionId") or "").strip()
                ],
            )
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=run_id,
                event_scope="runtime",
                event_type="deployment",
                event_name="workflow.input_blocked",
                trace_type="workflow",
                trace_id=f"workflow:{deployment['deployment_id']}:{uuid.uuid4().hex[:12]}:input_blocked",
                severity="warning",
                payload={
                    "deploymentId": int(deployment["deployment_id"]),
                    "workflowId": workflow.workflow_id,
                    "trigger": self._runtime_trigger_payload(trigger),
                    "issues": input_issues,
                    "reason": "required_market_data_unavailable",
                },
            )
            mark_stage("record_input_blocked")
            log_flow("input_blocked", signal_count=0)
            return deployment
        ml_signal_score_decision: dict[str, Any] | None = None
        ml_signal_score_node_id: str | None = None
        ml_signal_score_trace_id: str | None = None
        ml_target_position_decision: dict[str, Any] | None = None
        ml_target_position_node_id: str | None = None
        ml_target_position_trace_id: str | None = None
        if (
            ml_runtime_spec is not None
            and ml_runtime_spec.decision_contract == "SIGNAL_SCORE"
        ):
            ml_signal_score_node_id = self._require_ml_signal_score_node_id(workflow)
            ml_signal_score_decision = await self._evaluate_ml_shadow_decision(
                ml_runtime=ml_runtime_spec,
                workflow=workflow,
                workflow_inputs=workflow_inputs,
                trigger=trigger,
                signal=None,
                deployment_id=int(deployment["deployment_id"]),
            )
            release = ml_runtime_spec.release_manifest
            if release is None:
                raise RuntimeError("ml_strategy_release_manifest_missing")
            decision_stamp = hashlib.sha1(
                json.dumps(
                    {
                        "deploymentId": int(deployment["deployment_id"]),
                        "nodeId": ml_signal_score_node_id,
                        "packageHash": release.strategy_package_hash,
                        "trigger": self._runtime_trigger_payload(trigger),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                ).encode("utf-8")
            ).hexdigest()[:12]
            ml_signal_score_trace_id = (
                f"ml-score-{deployment['deployment_id']}-"
                f"{ml_signal_score_node_id}-{decision_stamp}"
            )
            variables["__mlSignalScoreDecision__"] = ml_signal_score_decision
            if ml_runtime_spec.runtime_manifest.contract_version == "ml-decision.v2":
                variables["__mlSignalPolicy__"] = ml_runtime_spec.decision_policy.payload
                variables["__mlSignalConsumedAt__"] = ml_signal_score_decision["consumedAt"]
        elif (
            ml_runtime_spec is not None
            and ml_runtime_spec.decision_contract == "TARGET_POSITION"
        ):
            ml_target_position_node_id = self._require_ml_target_position_node_id(
                workflow
            )
            ml_target_position_decision = await self._evaluate_ml_shadow_decision(
                ml_runtime=ml_runtime_spec,
                workflow=workflow,
                workflow_inputs=workflow_inputs,
                trigger=trigger,
                signal=None,
                deployment_id=int(deployment["deployment_id"]),
            )
            release = ml_runtime_spec.release_manifest
            if release is None:
                raise RuntimeError("ml_strategy_release_manifest_missing")
            decision_stamp = hashlib.sha1(
                json.dumps(
                    {
                        "deploymentId": int(deployment["deployment_id"]),
                        "nodeId": ml_target_position_node_id,
                        "packageHash": release.strategy_package_hash,
                        "trigger": self._runtime_trigger_payload(trigger),
                        "targetPosition": ml_target_position_decision.get(
                            "targetPosition"
                        ),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                ).encode("utf-8")
            ).hexdigest()[:12]
            ml_target_position_trace_id = (
                f"ml-target-{deployment['deployment_id']}-"
                f"{ml_target_position_node_id}-{decision_stamp}"
            )
            variables["__mlTargetPositionDecision__"] = ml_target_position_decision
        from .runtime_compute import run_prepared_workflow
        compute_lock = getattr(self, "_workflow_compute_lock", None)
        if compute_lock is None:
            compute_lock = self._workflow_compute_lock = asyncio.Lock()
        from .feature_checkpoint_state import FeatureEvaluation, owns_checkpoint, save_snapshot
        feature_evaluation = None
        if owns_checkpoint(workflow):
            feature_evaluation = FeatureEvaluation(workflow, deployment, workflow_inputs, variables, trigger)
        workflow_run = feature_evaluation.restored_result() if feature_evaluation is not None else None
        if workflow_run is None:
            workflow_run = await run_prepared_workflow(
                workflow_engine, workflow, inputs=workflow_inputs,
                variables=feature_evaluation.variables(variables) if feature_evaluation is not None else variables,
                lock=compute_lock,
                computation_replay_states=(feature_evaluation.states['computations'] if feature_evaluation is not None else None),
                trusted_internal_replay=feature_evaluation is not None,
            )
            if feature_evaluation is not None and workflow_run.status == "completed":
                snapshot = feature_evaluation.proposal(workflow_run)
                deployment = await save_snapshot(self.repository, deployment, snapshot, feature_evaluation.revision)
                feature_evaluation.pending = snapshot
                feature_evaluation.revision = snapshot['revision']

        mark_stage("engine_run")
        if workflow_run.status != "completed":
            alignment_wait = inspect_failed_inputs(workflow, workflow_inputs, getattr(workflow_run, "node_runs", None))
            if alignment_wait is not None:
                deployment = await self._record_volume_profile_input_wait(deployment, alignment_wait, trigger)
                log_flow("inputs_waiting", signal_count=0)
                return deployment
        await self._record_workflow_runtime_events(
            deployment=deployment,
            workflow=workflow,
            workflow_events=workflow_events,
            run_id=run_id,
            trigger=trigger,
            workflow_node_runs=getattr(workflow_run, "node_runs", None),
        )
        mark_stage("record_workflow_events")
        evaluation_payload = {
            "deploymentId": int(deployment["deployment_id"]),
            "workflowId": workflow.workflow_id,
            "status": workflow_run.status,
            "trigger": self._runtime_trigger_payload(trigger),
            "signalCount": len(self._extract_runtime_signal_list(workflow_run.output if isinstance(workflow_run.output, Mapping) else None)),
            "error": workflow_run.error,
        }
        validation_issues = getattr(workflow_run, "validation_issues", None)
        if validation_issues is None:
            validation_issues = getattr(workflow_run, "validationIssues", None)
        normalized_validation_issues: list[dict[str, Any]] = []
        validation_details = ""
        if validation_issues:
            normalized_validation_issues = [
                (
                    item.model_dump(by_alias=True)
                    if hasattr(item, "model_dump")
                    else dict(item)
                    if isinstance(item, Mapping)
                    else {
                        "severity": getattr(item, "severity", None),
                        "path": getattr(item, "path", None),
                        "message": getattr(item, "message", None),
                    }
                )
                for item in validation_issues
            ]
            evaluation_payload["validationIssues"] = normalized_validation_issues
            validation_details = "; ".join(
                f"{str(item.get('path') or 'workflow')}: {str(item.get('message') or 'validation error')}"
                for item in normalized_validation_issues
                if isinstance(item, Mapping)
            )
            if validation_details:
                evaluation_payload["validationSummary"] = validation_details
                LOGGER.warning(
                    "Strategy Spec workflow validation failed: %s",
                    validation_details,
                    extra={
                        "event": "strategy_spec.runtime.workflow_validation_failed",
                        "deployment_id": int(deployment["deployment_id"]),
                        "workflow_id": workflow.workflow_id,
                        "run_id": run_id,
                        "validation_issues": normalized_validation_issues,
                    },
                )
        blocking_validation_issues = [
            item
            for item in normalized_validation_issues
            if str(item.get("severity") or "error").strip().lower() == "error"
        ]
        if blocking_validation_issues and workflow_run.status != "completed":
            blocking_validation_details = "; ".join(
                f"{str(item.get('path') or 'workflow')}: {str(item.get('message') or 'validation error')}"
                for item in blocking_validation_issues
            )
            deployment, should_alert = await self._set_runtime_blocking_error(
                deployment,
                code=_WORKFLOW_VALIDATION_ERROR_CODE,
                detail=blocking_validation_details or validation_details or "Workflow validation failed.",
                issues=blocking_validation_issues,
                workflow_id=str(workflow.workflow_id),
            )
            blocking_error = dict(
                (deployment.get("runtime_state") or {}).get(_RUNTIME_BLOCKING_ERROR_STATE_KEY)
                or {}
            )
            if should_alert and await self._publish_runtime_blocking_error_alert(
                deployment=deployment,
                error=blocking_error,
            ):
                deployment = await self._mark_runtime_blocking_error_alerted(deployment)
        else:
            deployment = await self._clear_runtime_blocking_error(deployment)
        await self.repository.record_event(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]),
            run_id=run_id,
            event_scope="runtime",
            event_type="deployment",
            event_name="workflow.evaluated",
            trace_type="workflow",
            trace_id=f"workflow:{deployment['deployment_id']}:{uuid.uuid4().hex[:12]}",
            severity="info" if workflow_run.status == "completed" else "error",
            payload=evaluation_payload,
        )
        mark_stage("record_evaluation_event")
        async def finish_completed_flow():
            nonlocal deployment
            if feature_evaluation is not None:
                snapshot = dict(feature_evaluation.pending)
                snapshot.update(phase="done", revision=feature_evaluation.revision + 1)
                snapshot.pop("result", None)
                snapshot.pop("inputs", None)
                deployment = await save_snapshot(self.repository, deployment, snapshot,
                    feature_evaluation.revision, complete=True)
            elif trigger is not None:
                deployment = await self._record_processed_bar_trigger(deployment, trigger)
            deployment = await self._clear_volume_profile_input_wait(deployment)
            deployment = await self._record_processed_workflow_bars(
                deployment, workflow=workflow, workflow_inputs=workflow_inputs,
                workflow_node_runs=getattr(workflow_run, "node_runs", None),
            )

        submission_unknown = False
        if workflow_run.status != "completed" or not isinstance(workflow_run.output, Mapping):
            if workflow_run.status == "completed":
                # A completed workflow without an output has no dispatch effects
                # to reconcile, but must still clear waits and commit its cursor.
                await finish_completed_flow()
            log_flow(str(workflow_run.status or "unknown"))
            return deployment
        workflow_summary = (
            dict(workflow_run.output.get("summary"))
            if isinstance(workflow_run.output.get("summary"), Mapping)
            else None
        )
        workflow_trace = (
            dict(workflow_run.output.get("trace"))
            if isinstance(workflow_run.output.get("trace"), Mapping)
            else None
        )
        signals = self._extract_runtime_signal_list(workflow_run.output)
        if (
            ml_runtime_spec is not None
            and ml_runtime_spec.decision_contract == "TARGET_POSITION"
        ):
            signals = []
            if (
                ml_runtime_spec.package_stage == "PAPER_CANDIDATE"
                and ml_target_position_decision is not None
                and ml_runtime_spec.paper_thresholds is not None
            ):
                target = int(ml_target_position_decision["targetPosition"])
                groups = await self.repository.list_position_groups(
                    deployment_id=int(deployment["deployment_id"]), limit=50
                )
                current = 0
                current_quantity = 0.0
                for group in groups:
                    if str(group.get("status") or "").strip().lower() != "open":
                        continue
                    quantity = abs(self._coerce_float(group.get("net_quantity")) or 0.0)
                    if quantity <= 1e-9:
                        continue
                    metadata = (
                        dict(group.get("metadata") or {})
                        if isinstance(group.get("metadata"), Mapping)
                        else {}
                    )
                    current = -1 if str(metadata.get("entrySide") or "").lower() == "short" else 1
                    current_quantity = quantity
                    break
                if current != target:
                    is_exit = current != 0
                    side = (
                        "BUY" if current < 0 else "SELL"
                        if is_exit
                        else "BUY" if target > 0 else "SELL"
                    )
                    quantity = (
                        current_quantity
                        if is_exit
                        else float(ml_runtime_spec.paper_thresholds.maximum_abs_position)
                    )
                    signals = [
                        {
                            "symbol": runtime_symbol,
                            "action": side,
                            "quantity": quantity,
                            "timestamp": (
                                ml_target_position_decision.get("evaluatedAt")
                                or datetime.now(timezone.utc).isoformat()
                            ),
                            "reason": "ml_target_position_transition",
                            "intentType": "EXIT" if is_exit else "ENTRY",
                            "positionEffect": "CLOSE" if is_exit else "OPEN",
                            "targetPosition": target,
                            "currentPosition": current,
                            "mlDecisionTraceId": ml_target_position_trace_id,
                        }
                    ]
        parity_signals = [dict(signal) for signal in signals]
        parity_risk_decisions: list[dict[str, Any]] = []
        mark_stage("extract_signals")
        if (
            ml_signal_score_decision is not None
            and ml_signal_score_node_id is not None
            and ml_signal_score_trace_id is not None
            and not await self.repository.runtime_event_exists(
                trace_type="ml_decision",
                trace_id=f"ml-decision:{ml_signal_score_trace_id}",
                event_name="ml.shadow_decision.recorded",
            )
        ):
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=run_id,
                event_scope="runtime",
                event_type="ml_decision",
                event_name="ml.shadow_decision.recorded",
                trace_type="ml_decision",
                trace_id=f"ml-decision:{ml_signal_score_trace_id}",
                node_id=ml_signal_score_node_id,
                correlation_id=ml_signal_score_trace_id,
                severity="info",
                payload={
                    **ml_signal_score_decision,
                    "signalId": ml_signal_score_trace_id,
                    "authority": "OBSERVE_ONLY",
                    "orderSubmitted": False,
                },
            )
        if (
            ml_target_position_decision is not None
            and ml_target_position_node_id is not None
            and ml_target_position_trace_id is not None
            and not await self.repository.runtime_event_exists(
                trace_type="ml_decision",
                trace_id=f"ml-decision:{ml_target_position_trace_id}",
                event_name=(
                    "ml.paper_decision.recorded"
                    if ml_runtime_spec is not None
                    and ml_runtime_spec.package_stage == "PAPER_CANDIDATE"
                    else "ml.shadow_decision.recorded"
                ),
            )
        ):
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=run_id,
                event_scope="runtime",
                event_type="ml_decision",
                event_name=(
                    "ml.paper_decision.recorded"
                    if ml_runtime_spec is not None
                    and ml_runtime_spec.package_stage == "PAPER_CANDIDATE"
                    else "ml.shadow_decision.recorded"
                ),
                trace_type="ml_decision",
                trace_id=f"ml-decision:{ml_target_position_trace_id}",
                node_id=ml_target_position_node_id,
                correlation_id=ml_target_position_trace_id,
                severity="info",
                payload={
                    **ml_target_position_decision,
                    "proposalId": ml_target_position_trace_id,
                    "authority": (
                        "RISK_EXIT_ENGINE_ORDER"
                        if ml_runtime_spec is not None
                        and ml_runtime_spec.package_stage == "PAPER_CANDIDATE"
                        else "OBSERVE_ONLY"
                    ),
                    "orderRequested": bool(signals),
                },
            )
        if prepared_contract_identity is not None:
            for signal in signals:
                current_identity = self._resolve_runtime_contract_identity(
                    symbol=str(signal.get("symbol") or runtime_symbol),
                    signal=signal,
                    trigger=trigger,
                    workflow_summary=workflow_summary,
                    workflow_trace=workflow_trace,
                )
                if self._contract_identity_token(current_identity) is None:
                    signal.update(prepared_contract_identity)
        if not signals:
            not_generated_payload: dict[str, Any] = {
                "deploymentId": int(deployment["deployment_id"]),
                "workflowId": workflow.workflow_id,
                "trigger": self._runtime_trigger_payload(trigger),
                "summary": workflow_summary,
            }
            if workflow_trace is not None:
                not_generated_payload["trace"] = workflow_trace
            if isinstance(workflow_summary, Mapping) and isinstance(
                workflow_summary.get("ruleTrace"), Mapping
            ):
                not_generated_payload["ruleTrace"] = dict(workflow_summary["ruleTrace"])
            if isinstance(workflow_summary, Mapping) and isinstance(
                workflow_summary.get("preEntryRisk"), Mapping
            ):
                not_generated_payload["preEntryRisk"] = dict(workflow_summary["preEntryRisk"])
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=run_id,
                event_scope="runtime",
                event_type="signal",
                event_name="signal.not_generated",
                trace_type="signal",
                trace_id=f"signal:none:{deployment['deployment_id']}:{uuid.uuid4().hex[:12]}",
                severity="info",
                payload=not_generated_payload,
            )
            await self._record_paper_runtime_parity_cycle(
                deployment=deployment,
                workflow_id=workflow.workflow_id,
                trigger=trigger,
                signals=parity_signals,
                risk_decisions=parity_risk_decisions,
            )
            mark_stage("record_signal_not_generated")
            await finish_completed_flow()
            log_flow("completed", signal_count=0)
            return deployment

        risk_workflow_atr = self._resolve_workflow_risk_atr(
            workflow,
            workflow_run,
            effective_spec,
        )
        signal_node_id = ml_target_position_node_id or self._resolve_signal_node_id(effective_bundle)
        risk_rule_id = (
            next(
                (rule.rule_id for rule in effective_spec.risk_management_spec.strategy_rules),
            None,
            )
            if effective_spec is not None
            else None
        )
        signals = await self._route_runtime_signals_to_risk(
            signals=signals,
            deployment=deployment,
            effective_spec=effective_spec,
            ml_runtime_spec=ml_runtime_spec,
            runtime_symbol=runtime_symbol,
            signal_node_id=signal_node_id,
            trigger=trigger,
            workflow_summary=workflow_summary,
            workflow_trace=workflow_trace,
            workflow=workflow,
            workflow_inputs=workflow_inputs,
        )
        mark_stage("route_strategy_signals_to_risk")
        for signal in signals:
            side = self._normalize_signal_action(signal.get("action"))
            symbol = (
                str(
                signal.get("symbol")
                    or self._resolve_deployment_symbol(
                        effective_bundle, deployment.get("symbol_override")
                    )
                or ""
                )
                .strip()
                .upper()
            )
            if not side or not symbol:
                # Workflow exit actions are valid observations, but cannot be
                # submitted through the BUY/SELL entry-order path. Keep the
                # rejection visible instead of silently losing the signal.
                signal_stamp = hashlib.sha1(
                    json.dumps(signal, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()[:12]
                trace_id = f"signal:ignored:{deployment['deployment_id']}:{signal_stamp}"
                if not await self.repository.runtime_event_exists(
                    trace_type="signal", trace_id=trace_id, event_name="signal.ignored"
                ):
                    await self.repository.record_event(
                        package_id=int(deployment["package_id"]),
                        version_id=int(deployment["version_id"]),
                        deployment_id=int(deployment["deployment_id"]),
                        run_id=run_id,
                        event_scope="runtime",
                        event_type="signal",
                        event_name="signal.ignored",
                        trace_type="signal",
                        trace_id=trace_id,
                        node_id=signal_node_id,
                        severity=(
                            "info" if symbol and str(signal.get("action") or "").upper()
                            in {"EXIT_LONG", "EXIT_SHORT"} else "warning"
                        ),
                        payload={
                            "action": signal.get("action"),
                            "symbol": symbol,
                            "timestamp": signal.get("timestamp"),
                            "reason": (
                                "missing_symbol" if not symbol
                                else "action_not_supported_by_entry_order_path"
                            ),
                            "orderSubmitted": False,
                            **(self._runtime_exit_observation_diagnostic(
                                deployment=deployment, effective_spec=effective_spec,
                                ml_runtime_spec=ml_runtime_spec,
                            ) if symbol and str(signal.get("action") or "").upper()
                               in {"EXIT_LONG", "EXIT_SHORT"} else {}),
                            "rawSignal": dict(signal),
                            "trigger": self._runtime_trigger_payload(trigger),
                        },
                    )
                continue
            contract_identity = self._resolve_runtime_contract_identity(
                symbol=symbol,
                signal=signal,
                trigger=trigger,
                workflow_summary=workflow_summary,
                workflow_trace=workflow_trace,
            )
            # A signed PAPER_CANDIDATE with a TARGET_POSITION contract is the
            # one ML contract that is allowed to continue through the normal
            # Strategy Runtime authority path below. Other ML contracts remain
            # observation-only and are handled inside this block.
            ml_target_position_paper = (
                ml_runtime_spec is not None
                and ml_runtime_spec.decision_contract == "TARGET_POSITION"
                and ml_runtime_spec.package_stage == "PAPER_CANDIDATE"
            )
            if ml_runtime_spec is not None and not ml_target_position_paper:
                if ml_runtime_spec.decision_contract == "SIGNAL_SCORE":
                    if (
                        ml_signal_score_node_id is None
                        or ml_signal_score_trace_id is None
                    ):
                        raise RuntimeError("ml_signal_score_decision_receipt_missing")
                    if await self.repository.runtime_event_exists(
                        trace_type="signal",
                        trace_id=ml_signal_score_trace_id,
                        event_name="signal.generated",
                    ):
                        continue
                    await self.repository.record_event(
                        package_id=int(deployment["package_id"]),
                        version_id=int(deployment["version_id"]),
                        deployment_id=int(deployment["deployment_id"]),
                        run_id=run_id,
                        event_scope="runtime",
                        event_type="signal",
                        event_name="signal.generated",
                        trace_type="signal",
                        trace_id=ml_signal_score_trace_id,
                        node_id=ml_signal_score_node_id,
                        severity="info",
                        payload={
                            "signalId": ml_signal_score_trace_id,
                            "symbol": symbol,
                            "action": side.lower(),
                            "timestamp": signal.get("timestamp"),
                            "rawSignal": dict(signal),
                            "summary": workflow_summary,
                            "observationOnly": True,
                        },
                    )
                    # Direct Signal Score is also SHADOW-only in this phase.
                    # Its standard signal is observable but has no trade authority.
                    continue
                if ml_runtime_spec.decision_contract != "CANDIDATE_FILTER":
                    raise RuntimeError(
                        f"ml_local_runtime_not_implemented_for:{ml_runtime_spec.decision_contract}"
                    )
                signal_stamp = hashlib.sha1(
                    json.dumps(
                        {
                            "symbol": symbol,
                            "side": side,
                            "timestamp": signal.get("timestamp"),
                            "reason": signal.get("reason"),
                            "price": signal.get("entryPrice") or signal.get("price"),
                            "contract": self._contract_identity_token(contract_identity),
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                        default=str,
                    ).encode("utf-8")
                ).hexdigest()[:12]
                signal_id = (
                    f"signal-{deployment['deployment_id']}-{signal_node_id}-{signal_stamp}"
                )
                if await self.repository.runtime_event_exists(
                    trace_type="ml_decision",
                    trace_id=f"ml-decision:{signal_id}",
                    event_name="ml.shadow_decision.recorded",
                ):
                    continue
                decision = await self._evaluate_ml_shadow_decision(
                    ml_runtime=ml_runtime_spec,
                    workflow=workflow,
                    workflow_inputs=workflow_inputs,
                    trigger=trigger,
                    signal=signal,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="signal",
                    event_name="signal.generated",
                    trace_type="signal",
                    trace_id=signal_id,
                    node_id=signal_node_id,
                    severity="info",
                    payload={
                        "signalId": signal_id,
                        "symbol": symbol,
                        "action": side.lower(),
                        "timestamp": signal.get("timestamp"),
                        "rawSignal": dict(signal),
                        "summary": workflow_summary,
                        "observationOnly": True,
                    },
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="ml_decision",
                    event_name="ml.shadow_decision.recorded",
                    trace_type="ml_decision",
                    trace_id=f"ml-decision:{signal_id}",
                    node_id=signal_node_id,
                    correlation_id=signal_id,
                    severity="info",
                    payload={
                        **decision,
                        "signalId": signal_id,
                        "symbol": symbol,
                        "action": side.lower(),
                        "authority": "OBSERVE_ONLY",
                        "orderSubmitted": False,
                    },
                )
                # SHADOW is observation-only. It intentionally stops before
                # position-group creation, Risk/EE, and Order submission.
                continue
            quantity = float(crypto_market.fixed_quantity) if crypto_market is not None else self._resolve_runtime_quantity(deployment, signal)
            order_type = self._normalize_order_type(
                dict(deployment.get("runtime_override") or {}).get("orderType")
            )
            cooldown_seconds = self._resolve_entry_cooldown_seconds(deployment)
            limit_price = self._resolve_signal_price(
                signal,
                "limitPrice",
                "entryPrice",
                "price",
            )
            stop_price = self._resolve_signal_price(
                signal,
                "stopPrice",
                "price",
                "entryPrice",
            )
            position_group = await self._ensure_position_group(
                deployment,
                symbol=symbol,
                signal_node_id=signal_node_id,
                contract_identity=contract_identity,
            )
            signal_intent_type = str(signal.get("intentType") or "ENTRY").strip().upper()
            signal_position_effect = str(
                signal.get("positionEffect") or (
                    "CLOSE" if signal_intent_type == "EXIT" else "OPEN"
                )
            ).strip().upper()
            crypto_order = None
            if crypto_market is not None:
                if trigger is None or trigger.get("isClosed") is not True:
                    continue
                if symbol != crypto_market.execution_symbol or order_type not in {"market", "limit"}:
                    raise ValueError("crypto_strategy_signal_product_or_order_type_mismatch")
                if signal_position_effect not in {"OPEN", "CLOSE", "REDUCE"}:
                    raise ValueError("crypto_strategy_signal_position_effect_unsupported")
                closing = signal_position_effect in {"CLOSE", "REDUCE"}
                if not closing and crypto_market.quantity_unit == "BASE" and side != "BUY":
                    continue
                exact_price = canonical_decimal_string(str(limit_price)) if order_type == "limit" and limit_price is not None else None
                crypto_order = {
                    "instrumentId": crypto_market.instrument.instrument_id,
                    "assetClass": crypto_market.instrument.asset_class,
                    "quantityUnit": crypto_market.quantity_unit,
                    "quantityDecimal": crypto_market.fixed_quantity,
                    "limitPriceDecimal": exact_price,
                    "positionEffect": "CLOSE" if closing else "OPEN",
                    "market": crypto_market,
                }
                if closing and signal.get("exactQuantity") is not None:
                    crypto_order["quantityDecimal"] = crypto_market.validate_quantity(signal["exactQuantity"])
                    quantity = float(crypto_order["quantityDecimal"])
            signal_stamp = hashlib.sha1(
                json.dumps(
                    {
                        "symbol": symbol,
                        "side": side,
                        "timestamp": signal.get("timestamp"),
                        "reason": signal.get("reason"),
                        "price": signal.get("entryPrice") or signal.get("price"),
                        "contract": self._contract_identity_token(contract_identity),
                        **({"specHash": effective_spec.spec_hash, "bucket": trigger.get("barStart"),
                            "instrumentId": crypto_market.instrument.instrument_id, "effect": signal_position_effect}
                           if crypto_market is not None else {}),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                ).encode("utf-8")
            ).hexdigest()[:12]
            signal_id = f"signal-{deployment['deployment_id']}-{signal_node_id}-{signal_stamp}"
            intent_id = f"intent-{deployment['deployment_id']}-{signal_node_id}-{signal_stamp}"
            correlation_id = (
                f"spec-corr-{deployment['deployment_id']}-{signal_node_id}-{signal_stamp}"
            )
            runtime_v2_identity = self._resolve_runtime_v2_order_identity(
                deployment,
                strategy_intent_ids=(
                    self._string_or_none(signal.get("strategyIntentId")),
                    signal_id,
                    intent_id,
                ),
            )
            from .signal_recovery import classify_generated_signal
            receipts = {}
            recovery = await classify_generated_signal(
                self.repository, self._orders_client, signal_id=signal_id, intent_id=intent_id, receipts=receipts,
            )
            if recovery == "terminal":
                continue
            if recovery == "recorded":
                from .signal_recovery import reconcile_recorded_signal
                recovered = await reconcile_recorded_signal(self, receipts['order'],
                    deployment=deployment, group=position_group, signal=signal,
                    intent_id=intent_id, signal_id=signal_id, signal_node_id=signal_node_id,
                    side=side, cooldown_seconds=cooldown_seconds)
                if recovered is None:
                    raise RuntimeError("workflow_signal_submission_unknown: local effects receipt incomplete")
                deployment = recovered
                continue
            if recovery == "unknown":
                raise RuntimeError("workflow_signal_submission_unknown:" + intent_id)
            if recovery == "retry_before_submit":
                current = await self.repository.get_deployment(int(deployment["deployment_id"]))
                if (not current or current.get("status") != "running"
                        or current.get("run_id") != deployment.get("run_id")
                        or current.get("version_id") != deployment.get("version_id")):
                    raise RuntimeError("workflow_signal_recovery_deployment_changed")
                deployment = current
            sec_type = (crypto_market.instrument.asset_class if crypto_market is not None else
                        str(contract_identity.get("sec_type") or "").strip().upper())
            cooldown_block = (
                self._resolve_entry_cooldown_block(
                    deployment,
                    symbol=symbol,
                    now=datetime.now(timezone.utc),
                    cooldown_seconds=cooldown_seconds,
                )
                if cooldown_seconds > 0 and signal_intent_type != "EXIT"
                else None
            )
            exit_cooldown_block = (
                await self._resolve_attributed_exit_cooldown_block(
                    deployment,
                    symbol=symbol,
                    now=datetime.now(timezone.utc),
                    cooldown_seconds=cooldown_seconds,
                )
                if cooldown_seconds > 0 and signal_intent_type != "EXIT"
                else None
            )
            cooldown_detail: dict[str, Any] = {"reason": "cooldown_active"}
            if exit_cooldown_block is not None:
                exit_until, exit_remaining, exit_detail = exit_cooldown_block
                if cooldown_block is None or exit_until > cooldown_block[0]:
                    cooldown_block = (exit_until, exit_remaining)
                    cooldown_detail = exit_detail
            if cooldown_block is not None:
                cooldown_until, remaining_seconds = cooldown_block
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="cooldown",
                    trace_id=f"cooldown:{deployment['deployment_id']}:{symbol}",
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    severity="info",
                    payload={
                        **cooldown_detail,
                        "symbol": symbol,
                        "cooldownSeconds": cooldown_seconds,
                        "cooldownUntil": cooldown_until.isoformat(),
                        "remainingSeconds": remaining_seconds,
                    },
                )
                continue
            signal_payload = TradeSignal(
                signalId=signal_id,
                symbol=symbol,
                action=side.lower(),
                confidence=self._coerce_positive_float(signal.get("confidence"), 0.5),
                timeframe=workflow.execution_profile.timeframe,
                ts=str(signal.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                reason=str(signal.get("reason") or "strategy_spec_workflow_signal"),
                features={
                    "deploymentId": int(deployment["deployment_id"]),
                    "contractIdentity": contract_identity,
                },
                trace={
                    "strategyId": str(deployment["package_key"]),
                    "correlationId": correlation_id,
                    "runId": run_id,
                    "nodeId": signal_node_id,
                },
                metadata={"packageId": int(deployment["package_id"]), **contract_identity},
            ).model_dump(by_alias=True, mode="json")
            signal_payload["summary"] = workflow_summary
            if workflow_trace is not None:
                signal_payload["workflowTrace"] = workflow_trace
            signal_payload["rawSignal"] = dict(signal)
            if recovery == "new":
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="signal",
                    event_name="signal.generated",
                    trace_type="signal",
                    trace_id=signal_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="info",
                    payload=signal_payload,
                )
            package_name = (
                str(
                deployment.get("package_name")
                or deployment.get("name")
                or deployment.get("package_key")
                or ""
                ).strip()
                or None
            )
            package_display_name = (
                f"{package_name} v2"
                if package_name and not package_name.endswith(" v2")
                else package_name
            )
            risk_payload: dict[str, Any] = {
                "deploymentId": int(deployment["deployment_id"]),
                "timestamp": signal_payload["ts"],
                "symbol": symbol,
                "side": side.lower(),
                "quantity": quantity,
                "ruleId": risk_rule_id,
                "workflowId": (
                    effective_spec.metadata.workflow_id
                    if effective_spec is not None
                    else workflow.workflow_id
                ),
                "strategyId": str(deployment["package_key"]),
                "specHash": effective_spec.spec_hash if effective_spec is not None else None,
                "entryPrice": limit_price,
                "stopPrice": self._resolve_signal_price(signal, "stopPrice", "stopLoss"),
                "riskDistance": self._resolve_pretrade_risk_distance(
                    signal,
                    effective_spec,
                    risk_workflow_atr,
                ),
                "referenceLevels": (
                    dict(signal.get("referenceLevels"))
                    if isinstance(signal.get("referenceLevels"), Mapping)
                    else None
                ),
                "metadata": (
                    dict(signal.get("metadata"))
                    if isinstance(signal.get("metadata"), Mapping)
                    else None
                ),
                "atr": risk_workflow_atr,
                "contractIdentity": contract_identity,
            }
            if quantity <= 0:
                zero_quantity_risk_payload = {
                    **risk_payload,
                    "riskDecision": "SKIP",
                    "reason": "effective quantity is zero",
                }
                parity_risk_decisions.append(zero_quantity_risk_payload)
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.checked",
                    trace_type="risk",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="info",
                    payload=zero_quantity_risk_payload,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="info",
                    payload={
                        "reason": "effective quantity is zero",
                        "quantity": quantity,
                    },
                )
                continue
            configured_daily_trade_rule = (
                self._resolve_daily_trade_limit_rule(effective_spec)
                if signal_intent_type != "EXIT"
                else None
            )
            try:
                daily_trade_limit = (
                    await self._evaluate_daily_trade_limit(
                        deployment=deployment,
                        effective_spec=effective_spec,
                    )
                    if signal_intent_type != "EXIT"
                    else None
                )
            except Exception as exc:
                daily_limit_error_payload = {
                    **risk_payload,
                    "riskDecision": "ERROR",
                    "ruleId": (
                        configured_daily_trade_rule.get("ruleId")
                        if configured_daily_trade_rule
                        else None
                    ),
                    "reason": str(exc),
                }
                parity_risk_decisions.append(daily_limit_error_payload)
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.check_failed",
                    trace_type="risk",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload=daily_limit_error_payload,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload={"reason": f"daily trade limit evaluation failed: {exc}"},
                )
                continue
            if isinstance(daily_trade_limit, Mapping) and daily_trade_limit.get("blocked") is True:
                blocked_reason = str(daily_trade_limit.get("reason") or "daily trade limit reached")
                event_payload = {
                    **risk_payload,
                    "riskDecision": "BLOCK",
                    "reason": blocked_reason,
                    "ruleId": daily_trade_limit.get("ruleId"),
                    "events": [
                        {
                            "id": daily_trade_limit.get("ruleId"),
                            "message": blocked_reason,
                            "level": "critical",
                            "metrics": {
                                "currentTrades": daily_trade_limit.get("currentTrades"),
                                "maxTradesPerDay": daily_trade_limit.get("maxTradesPerDay"),
                                "tradingDate": daily_trade_limit.get("tradingDate"),
                                "timezone": "America/New_York",
                                "dayStartUtc": daily_trade_limit.get("dayStartUtc"),
                                "dayEndUtc": daily_trade_limit.get("dayEndUtc"),
                                "workflowId": (
                                    effective_spec.metadata.workflow_id
                                    if effective_spec is not None
                                    else workflow.workflow_id
                                ),
                                "strategyId": str(deployment["package_key"]),
                                "specHash": effective_spec.spec_hash if effective_spec is not None else None,
                                "decisionTraceId": correlation_id,
                            },
                        }
                    ],
                }
                parity_risk_decisions.append(event_payload)
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.checked",
                    trace_type="risk",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="warning",
                    payload=event_payload,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_blocked",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="warning",
                    payload={
                        "reason": blocked_reason,
                        "events": event_payload["events"],
                    },
                )
                continue
            try:
                max_completed_trades = (
                    await self._evaluate_max_completed_trades(deployment=deployment)
                    if signal_intent_type != "EXIT"
                    else None
                )
            except Exception as exc:
                max_completed_trades_error_payload = {
                    **risk_payload,
                    "riskDecision": "ERROR",
                    "ruleId": "max_completed_trades",
                    "reason": str(exc),
                }
                parity_risk_decisions.append(max_completed_trades_error_payload)
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.check_failed",
                    trace_type="risk",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload=max_completed_trades_error_payload,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload={"reason": f"max completed trades evaluation failed: {exc}"},
                )
                continue
            if (
                isinstance(max_completed_trades, Mapping)
                and max_completed_trades.get("blocked") is True
            ):
                blocked_reason = str(
                    max_completed_trades.get("reason")
                    or "maximum completed trades reached"
                )
                max_completed_trades_payload = {
                    **risk_payload,
                    "riskDecision": "BLOCK",
                    "ruleId": max_completed_trades.get("ruleId"),
                    "reason": blocked_reason,
                    "currentCompletedTrades": max_completed_trades.get(
                        "currentCompletedTrades"
                    ),
                    "maxCompletedTrades": max_completed_trades.get(
                        "maxCompletedTrades"
                    ),
                    "events": [
                        {
                            "id": max_completed_trades.get("ruleId"),
                            "message": blocked_reason,
                            "level": "critical",
                            "metrics": {
                                "currentCompletedTrades": max_completed_trades.get(
                                    "currentCompletedTrades"
                                ),
                                "maxCompletedTrades": max_completed_trades.get(
                                    "maxCompletedTrades"
                                ),
                            },
                        }
                    ],
                }
                parity_risk_decisions.append(max_completed_trades_payload)
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.checked",
                    trace_type="risk",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="warning",
                    payload=max_completed_trades_payload,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_blocked",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="warning",
                    payload={
                        "reason": blocked_reason,
                        "currentCompletedTrades": max_completed_trades.get(
                            "currentCompletedTrades"
                        ),
                        "maxCompletedTrades": max_completed_trades.get(
                            "maxCompletedTrades"
                        ),
                        "events": max_completed_trades_payload["events"],
                    },
                )
                await self._stop_deployment_if_completed_trade_limit_reached(
                    deployment,
                    evaluation=max_completed_trades,
                )
                break
            if sec_type == "FUT" and self._contract_identity_token(contract_identity) is None:
                reason = "FUT Strategy Spec order requires explicit contract identity"
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="order_intent",
                    trace_id=f"contract:{deployment['deployment_id']}:{symbol}:{signal_stamp}",
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload={
                        "reason": reason,
                        "symbol": symbol,
                        "contractIdentity": contract_identity,
                    },
                )
                await self._publish_order_pre_submission_alert(
                    deployment=deployment,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    intent_id=intent_id,
                    correlation_id=correlation_id,
                    reason=reason,
                    contract_identity=contract_identity,
                )
                continue
            if self._risk_client is None:
                risk_payload.update(
                    {
                        "riskDecision": "ERROR",
                        "reason": "risk client is not configured",
                    }
                )
                parity_risk_decisions.append(dict(risk_payload))
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.checked",
                    trace_type="risk",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload=risk_payload,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload={"reason": "risk client is not configured"},
                )
                continue
            try:
                workflow_id = (
                    effective_spec.metadata.workflow_id
                    if effective_spec is not None
                    else workflow.workflow_id
                )
                spec_hash = effective_spec.spec_hash if effective_spec is not None else None
                risk_management_payload = (
                    effective_spec.risk_management_spec.model_dump(
                        by_alias=True,
                        exclude_none=True,
                        mode="json",
                    )
                    if effective_spec is not None
                    else None
                )
                exit_engine_payload = (
                    effective_spec.exit_engine_spec.model_dump(
                        by_alias=True,
                        exclude_none=True,
                        mode="json",
                    )
                    if effective_spec is not None and effective_spec.exit_engine_spec is not None
                    else None
                )
                last_realized_loss_at: str | None = None
                latest_loss_finder = getattr(
                    self.repository,
                    "find_latest_attributed_exit_order_for_spec",
                    None,
                )
                if callable(latest_loss_finder):
                    latest_loss = await latest_loss_finder(
                        package_id=int(deployment["package_id"]),
                        version_id=int(deployment["version_id"]),
                        deployment_id=int(deployment["deployment_id"]),
                        symbol=symbol,
                        realized_loss_only=True,
                    )
                    if isinstance(latest_loss, Mapping):
                        last_realized_loss_at = self._string_or_none(
                            latest_loss.get("executed_at")
                            or latest_loss.get("updated_at")
                            or latest_loss.get("created_at")
                        )
                risk_decision = await self._risk_client.evaluate_order(
                    OrderEvaluationRequest(
                        symbol=symbol,
                        side=side.upper(),
                        quantity=quantity,
                        entryPrice=limit_price,
                        stopPrice=self._resolve_signal_price(signal, "stopPrice", "stopLoss"),
                        riskDistance=self._resolve_pretrade_risk_distance(
                            signal,
                            effective_spec,
                            risk_workflow_atr,
                        ),
                        referenceLevels=(
                            dict(signal.get("referenceLevels"))
                            if isinstance(signal.get("referenceLevels"), Mapping)
                            else None
                        ),
                        metadata=(
                            dict(signal.get("metadata"))
                            if isinstance(signal.get("metadata"), Mapping)
                            else None
                        ),
                        atr=risk_workflow_atr,
                        localSymbol=self._string_or_none(contract_identity.get("local_symbol")),
                        contractId=self._coerce_int(contract_identity.get("contract_id")),
                        workflowId=workflow_id,
                        strategyId=str(deployment["package_key"]),
                        deploymentId=int(deployment["deployment_id"]),
                        specHash=spec_hash,
                        decisionTraceId=correlation_id,
                        riskManagementSpec=risk_management_payload,
                        exitEngineSpec=exit_engine_payload,
                        sourcePackageKey=str(deployment["package_key"]),
                        timestamp=datetime.now(timezone.utc).isoformat(),
                        lastRealizedLossAt=last_realized_loss_at,
                    )
                )
            except Exception as exc:
                risk_error_payload = {
                    **risk_payload,
                    "riskDecision": "ERROR",
                    "reason": str(exc),
                }
                parity_risk_decisions.append(risk_error_payload)
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.check_failed",
                    trace_type="risk",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload=risk_error_payload,
                )
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload={"reason": f"risk evaluation failed: {exc}"},
                )
                continue
            risk_payload.update(
                {
                    "riskDecision": "ALLOW" if risk_decision.permitted else "BLOCK",
                    "reason": risk_decision.reason,
                    "events": [event.model_dump(mode="json") for event in risk_decision.events],
                }
            )
            parity_risk_decisions.append(dict(risk_payload))
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=run_id,
                event_scope="runtime",
                event_type="risk",
                event_name="risk.checked",
                trace_type="risk",
                trace_id=intent_id,
                node_id=signal_node_id,
                position_group_id=int(position_group["position_group_id"]),
                correlation_id=correlation_id,
                severity="info" if risk_decision.permitted else "warning",
                payload=risk_payload,
            )
            if not risk_decision.permitted:
                for risk_event in risk_decision.events:
                    if (
                        isinstance(getattr(risk_event, "metrics", None), Mapping)
                        and getattr(risk_event, "metrics", {}).get("event")
                        == "GLOBAL_TRADING_HALTED"
                    ):
                        await self._publish_global_halt_risk_alert(
                            deployment=deployment,
                            symbol=symbol,
                            side=side,
                            quantity=quantity,
                            intent_id=intent_id,
                            correlation_id=correlation_id,
                            risk_event=risk_event,
                        )
                        break
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_blocked",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="warning",
                    payload={
                        "reason": risk_decision.reason,
                        "events": risk_payload["events"],
                    },
                )
                continue
            intent_payload = OrderIntent(
                intentId=intent_id,
                symbol=symbol,
                side=side.lower(),
                quantity=quantity,
                orderType=order_type,
                ts=str(signal.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                source="copilot" if dict(deployment.get("runtime_override") or {}).get("_copilotPlan") else "studio",
                limitPrice=limit_price if order_type in {"limit", "stop_limit"} else None,
                stopPrice=stop_price if order_type in {"stop", "stop_limit"} else None,
                localSymbol=self._string_or_none(contract_identity.get("local_symbol")),
                contractId=self._coerce_int(contract_identity.get("contract_id")),
                lastTradeDate=self._string_or_none(contract_identity.get("last_trade_date")),
                cryptoOrder=crypto_order,
                reduceOnly=bool(crypto_order and crypto_order["quantityUnit"] == "CONTRACTS"
                                and crypto_order["positionEffect"] == "CLOSE"),
                trace={
                    "strategyId": str(deployment["package_key"]),
                    "correlationId": correlation_id,
                    "runId": run_id,
                    "nodeId": signal_node_id,
                    "workflowId": (
                        effective_spec.metadata.workflow_id
                        if effective_spec is not None
                        else workflow.workflow_id
                    ),
                    "decisionTraceId": correlation_id,
                },
                metadata={
                    "entrySignal": dict(signal),
                    **({"copilotContext": dict(deployment['runtime_override']['_copilotPlan'])}
                       if dict(deployment.get("runtime_override") or {}).get("_copilotPlan") else {}),
                    "packageId": int(deployment["package_id"]),
                    "packageVersionId": int(deployment["version_id"]),
                    "deploymentId": int(deployment["deployment_id"]),
                    "workflowId": (
                        effective_spec.metadata.workflow_id
                        if effective_spec is not None
                        else workflow.workflow_id
                    ),
                    "strategyId": str(deployment["package_key"]),
                    "specHash": effective_spec.spec_hash if effective_spec is not None else None,
                    "positionGroupId": int(position_group["position_group_id"]),
                    "signalNodeId": signal_node_id,
                    "routeKey": signal.get("routeKey"),
                    "routeEpisodeId": signal.get("routeEpisodeId"),
                    "producerNodeId": signal.get("producerNodeId"),
                    "intentType": signal_intent_type,
                    "positionEffect": signal_position_effect,
                    "ibOpenClose": "C" if signal_intent_type == "EXIT" else "O",
                    "eeRuleId": risk_rule_id,
                    "executionPreferences": dict(deployment.get("runtime_override") or {}).get("executionPreferences", {}),
                    "executionPurpose": ("ML_VALIDATION" if ml_target_position_paper else
                        "VALIDATION" if deployment.get("deployment_type") == "SCREENER_ONE_SHOT"
                        or dict(dict(deployment.get("runtime_override") or {}).get("_screenerSource") or {}).get("paperOnly") is True else "LEDGER_TRADING"),
                    "metricsOwnerId": f"spec-deployment:{deployment['deployment_id']}",
                    "strategyName": package_display_name,
                    **(
                        {"runtimeV2Identity": runtime_v2_identity}
                        if runtime_v2_identity is not None
                        else {}
                    ),
                    **contract_identity,
                },
            ).model_dump(by_alias=True, mode="json")
            if deployment.get("entries_paused") and not (
                signal_intent_type == "EXIT" and signal_position_effect in {"CLOSE", "REDUCE"}
            ):
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="order",
                    event_name="order.submit_blocked",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    severity="info",
                    payload={"reason": "deployment_entries_paused", "orderSubmitted": False},
                )
                continue
            await self.repository.record_event(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=int(deployment["deployment_id"]),
                run_id=run_id,
                event_scope="runtime",
                event_type="order",
                event_name="order.intent.submitted",
                trace_type="order_intent",
                trace_id=intent_id,
                node_id=signal_node_id,
                position_group_id=int(position_group["position_group_id"]),
                correlation_id=correlation_id,
                severity="info",
                payload=intent_payload,
            )
            if self._orders_client is None:
                reason = "orders client is not configured"
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_skipped",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="warning",
                    payload={"reason": reason},
                )
                await self._publish_order_submission_alert(
                    deployment=deployment,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    intent_id=intent_id,
                    correlation_id=correlation_id,
                    reason=reason,
                    error_type="orders_client_not_configured",
                    order_payload=intent_payload,
                )
                continue
            try:
                command = await self._orders_client.submit_order_intent(intent_payload)
            except OrderServiceError as exc:
                unavailable_before_send = (
                    isinstance(exc, OrderServiceResponseError)
                    and exc.status_code == 503
                    and isinstance(exc.detail, Mapping)
                    and exc.detail.get("code") == "broker_preflight_unavailable"
                )
                submission_unknown |= not unavailable_before_send
                error_type = type(exc).__name__
                reason = str(exc)
                if unavailable_before_send:
                    error_type = "broker_preflight_unavailable"
                    reason = "Broker execution service is unavailable. The order was not sent."
                elif isinstance(exc, OrderServiceResponseError) and exc.status_code >= 500:
                    reason = f"Orders returned HTTP {exc.status_code}. The original order is awaiting a broker callback."
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_blocked" if unavailable_before_send else "order.submit_failed",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload={"reason": reason, "errorType": error_type},
                )
                await self._publish_order_submission_alert(
                    deployment=deployment,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    intent_id=intent_id,
                    correlation_id=correlation_id,
                    reason=reason,
                    error_type=error_type,
                    order_payload=intent_payload,
                )
                continue
            except Exception as exc:
                submission_unknown = True
                LOGGER.exception("Unexpected Orders submission error for intent %s", intent_id)
                reason = "The order submission is awaiting a broker callback."
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submit_failed",
                    trace_type="order_intent",
                    trace_id=intent_id,
                    node_id=signal_node_id,
                    position_group_id=int(position_group["position_group_id"]),
                    correlation_id=correlation_id,
                    severity="error",
                    payload={"reason": reason},
                )
                await self._publish_order_submission_alert(
                    deployment=deployment,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    intent_id=intent_id,
                    correlation_id=correlation_id,
                    reason=reason,
                    error_type=exc.__class__.__name__,
                    order_payload=intent_payload,
                )
                continue
            order = command.order
            if signal_intent_type != "EXIT":
                deployment = await self._record_entry_cooldown_state(
                    deployment,
                    symbol=symbol,
                    started_at=datetime.now(timezone.utc),
                    cooldown_seconds=cooldown_seconds,
                )
            filled_quantity = max(self._coerce_float(order.filled_quantity) or 0.0, 0.0)
            raw_order_status = getattr(order, "status", None)
            order_status = (
                str(getattr(raw_order_status, "value", raw_order_status) or "").strip().lower()
            )
            fill_confirmed = filled_quantity > 1e-9
            existing_metadata = (
                dict(position_group.get("metadata") or {})
                if isinstance(position_group.get("metadata"), Mapping)
                else {}
            )
            resulting_quantity = (
                max((self._coerce_float(position_group.get("net_quantity")) or 0.0) - filled_quantity, 0.0)
                if signal_intent_type == "EXIT"
                else filled_quantity
            )
            completed_trade = (
                signal_intent_type == "EXIT"
                and fill_confirmed
                and resulting_quantity <= 1e-9
                and position_group.get("entry_order_id") is not None
            )
            await self.repository.update_position_group_snapshot(
                int(position_group["position_group_id"]),
                status=(
                    "closed"
                    if signal_intent_type == "EXIT" and resulting_quantity <= 1e-9
                    else "open"
                    if fill_confirmed
                    else "closed"
                    if order_status in {"rejected", "cancelled", "apicancelled", "inactive"}
                    else "pending"
                ),
                net_quantity=resulting_quantity,
                realized_pnl=float(order.realized_pnl or 0.0) if order.realized_pnl is not None else 0.0,
                unrealized_pnl=float(order.unrealized_pnl or 0.0) if order.unrealized_pnl is not None else 0.0,
                entry_order_id=(
                    position_group.get("entry_order_id")
                    if signal_intent_type == "EXIT"
                    else int(order.id)
                ),
                exit_order_id=(int(order.id) if signal_intent_type == "EXIT" else None),
                metadata={
                    **existing_metadata,
                    "signalNodeId": signal_node_id,
                    "lastIntentId": intent_id,
                    "reconciledOrderFills": {**dict(existing_metadata.get("reconciledOrderFills") or {}), str(int(order.id)): filled_quantity},
                    "pendingOwnerRouteKey": None if fill_confirmed else signal.get("routeKey"),
                    "pendingRouteEpisodeId": None if fill_confirmed else signal.get("routeEpisodeId"),
                    "pendingProducerNodeId": None if fill_confirmed else signal.get("producerNodeId"),
                    **(
                        {
                            "entrySide": "long" if side == "BUY" else "short",
                            "ownerRouteKey": signal.get("routeKey"),
                            "entryRouteEpisodeId": signal.get("routeEpisodeId"),
                            "entryProducerNodeId": signal.get("producerNodeId"),
                        }
                        if fill_confirmed and signal_intent_type != "EXIT"
                        else {
                            "ownerRouteKey": existing_metadata.get("ownerRouteKey"),
                            "entryRouteEpisodeId": existing_metadata.get("entryRouteEpisodeId"),
                            "entryProducerNodeId": existing_metadata.get("entryProducerNodeId"),
                        }
                    ),
                },
                close_group=completed_trade,
            )
            await self.repository.record_event(
                package_id=int(deployment['package_id']), version_id=int(deployment['version_id']),
                deployment_id=int(deployment['deployment_id']), run_id=run_id,
                event_scope='runtime', event_type='signal', event_name='signal.effects_applied',
                trace_type='signal', trace_id=signal_id, node_id=signal_node_id, severity='info',
                payload={'intentId': intent_id, 'orderId': int(order.id)},
            )
            if completed_trade and await self._stop_deployment_if_completed_trade_limit_reached(
                deployment
            ):
                break
        await self._record_paper_runtime_parity_cycle(
            deployment=deployment,
            workflow_id=workflow.workflow_id,
            trigger=trigger,
            signals=parity_signals,
            risk_decisions=parity_risk_decisions,
        )
        if submission_unknown:
            raise RuntimeError("workflow_signal_submission_unknown: awaiting original broker callback")
        await finish_completed_flow()
        return deployment

    async def _ensure_runtime_projection(
        self,
        deployment: dict[str, Any],
        *,
        project_events: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        if not force and not self._runtime_projection_is_stale(deployment):
            return deployment
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        run_id = str(deployment.get("run_id") or f"spec-deployment-{deployment['deployment_id']}")
        heartbeat_at = datetime.now(timezone.utc)
        heartbeat_iso = heartbeat_at.isoformat()
        existing_bindings = [
            dict(item)
            for item in list(deployment.get("subscription_bindings") or [])
            if isinstance(item, Mapping)
        ]
        bindings = existing_bindings or self._build_subscription_bindings(bundle, deployment)
        runtime_state = self._build_runtime_state(
            bundle,
            deployment_id=int(deployment["deployment_id"]),
            run_id=run_id,
            status=str(deployment["status"]),
            symbol_override=deployment.get("symbol_override"),
            runtime_profile_key=str(deployment["runtime_profile_key"]),
            subscription_bindings=bindings,
            started_at=deployment.get("started_at"),
            last_heartbeat_at=heartbeat_iso if str(deployment["status"]) == "running" else deployment.get("last_heartbeat_at"),
            existing_state=deployment.get("runtime_state"),
        )
        deployment = (
            await self.repository.update_deployment_runtime(
                int(deployment["deployment_id"]),
                run_id=run_id,
                runtime_state=runtime_state,
                subscription_bindings=bindings if not existing_bindings else None,
                heartbeat_at=heartbeat_at if str(deployment["status"]) == "running" else None,
            )
            or deployment
        )
        if existing_bindings:
            deployment = {**deployment, "subscription_bindings": existing_bindings}
        if project_events:
            await self._ensure_runtime_events_for_deployment(
                deployment=deployment,
                bundle=bundle,
                run_id=run_id,
                subscription_bindings=bindings,
                heartbeat_at=heartbeat_at,
            )
        return deployment

    async def _ensure_runtime_events_for_deployment(
        self,
        *,
        deployment: dict[str, Any],
        bundle: StrategyPackageBundle,
        run_id: str,
        subscription_bindings: list[dict[str, Any]],
        heartbeat_at: datetime,
    ) -> None:
        deployment_id = int(deployment["deployment_id"])
        package_id = int(deployment["package_id"])
        version_id = int(deployment["version_id"])
        for binding in subscription_bindings:
            trace_id = f"{deployment_id}:{binding['subscriptionId']}"
            if await self.repository.runtime_event_exists(
                trace_type="subscription_binding",
                trace_id=trace_id,
                event_name="subscription.binding.resolved",
            ):
                continue
            await self.repository.record_event(
                package_id=package_id,
                version_id=version_id,
                deployment_id=deployment_id,
                run_id=run_id,
                event_scope="runtime",
                event_type="subscription",
                event_name="subscription.binding.resolved",
                trace_type="subscription_binding",
                trace_id=trace_id,
                severity="info",
                payload=binding,
                occurred_at=heartbeat_at.isoformat(),
            )
        await self._project_order_events(deployment=deployment, run_id=run_id)

    async def _project_order_events(
        self,
        *,
        deployment: dict[str, Any],
        run_id: str,
    ) -> None:
        orders = await self.repository.list_orders_for_spec(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]),
            limit=200,
        )
        position_groups_by_id: dict[int, dict[str, Any]] = {}
        if hasattr(self.repository, "list_position_groups"):
            groups = await self.repository.list_position_groups(
                deployment_id=int(deployment["deployment_id"]),
                limit=200,
            )
            position_groups_by_id = {
                int(group.get("position_group_id") or 0): dict(group)
                for group in groups
                if int(group.get("position_group_id") or 0) > 0
            }
        for order in sorted(orders, key=lambda item: int(item.get("id") or 0)):
            order_id = int(order.get("id") or 0)
            if order_id <= 0:
                continue
            order_payload = self._normalize_order_row(order)
            event_occurred_at = self._string_or_none(
                order_payload.get("executedAt") or order_payload.get("updatedAt")
            )
            correlation_id = order_payload.get("correlationId")
            signal_node_id = order_payload.get("signalNodeId")
            position_group_id = order_payload.get("positionGroupId")
            if position_group_id in position_groups_by_id:
                position_groups_by_id[
                    position_group_id
                ] = await self._reconcile_position_group_order_fill(
                        position_groups_by_id[position_group_id],
                        order_payload,
                    )
            order_trace_prefix = f"{deployment['deployment_id']}:{order_id}"
            intent_trace_id = order_payload.get("intentId") or correlation_id or order_trace_prefix
            if signal_node_id and not await self.repository.runtime_event_exists(
                trace_type="signal",
                trace_id=f"signal:{intent_trace_id}",
                event_name="signal.generated",
            ):
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="signal",
                    event_name="signal.generated",
                    trace_type="signal",
                    trace_id=f"signal:{intent_trace_id}",
                    node_id=signal_node_id,
                    order_id=order_id,
                    position_group_id=position_group_id,
                    correlation_id=correlation_id,
                    severity="info",
                    payload=order_payload,
                    occurred_at=event_occurred_at,
                )
            if not await self.repository.runtime_event_exists(
                trace_type="risk",
                trace_id=f"risk:{intent_trace_id}",
                event_name="risk.checked",
            ):
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="runtime",
                    event_type="risk",
                    event_name="risk.checked",
                    trace_type="risk",
                    trace_id=f"risk:{intent_trace_id}",
                    node_id=signal_node_id,
                    order_id=order_id,
                    position_group_id=position_group_id,
                    correlation_id=correlation_id,
                    severity="info",
                    payload={
                        "orderId": order_id,
                        "symbol": order_payload.get("symbol"),
                        "intentType": order_payload.get("intentType"),
                        "ruleId": order_payload.get("eeRuleId"),
                        "status": "passed",
                    },
                    occurred_at=event_occurred_at,
                )
            if not await self.repository.runtime_event_exists(
                trace_type="order",
                trace_id=f"order:{order_id}",
                event_name="order.submitted",
            ):
                await self.repository.record_event(
                    package_id=int(deployment["package_id"]),
                    version_id=int(deployment["version_id"]),
                    deployment_id=int(deployment["deployment_id"]),
                    run_id=run_id,
                    event_scope="order",
                    event_type="order",
                    event_name="order.submitted",
                    trace_type="order",
                    trace_id=f"order:{order_id}",
                    node_id=signal_node_id,
                    order_id=order_id,
                    position_group_id=position_group_id,
                    correlation_id=correlation_id,
                    severity="info",
                    payload=order_payload,
                    occurred_at=event_occurred_at,
                )

    async def _reconcile_position_group_order_fill(
        self,
        group: Mapping[str, Any],
        order: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Project idempotent broker fills into route ownership and position quantity."""

        group_id = int(group.get("position_group_id") or 0)
        if group_id <= 0:
            return dict(group)
        metadata = (
            dict(group.get("metadata") or {}) if isinstance(group.get("metadata"), Mapping) else {}
        )
        reconciled = (
            dict(metadata.get("reconciledOrderFills") or {})
            if isinstance(metadata.get("reconciledOrderFills"), Mapping)
            else {}
        )
        order_id = str(int(order.get("orderId") or 0))
        filled = max(self._coerce_float(order.get("filledQuantity")) or 0.0, 0.0)
        previous_filled = max(self._coerce_float(reconciled.get(order_id)) or 0.0, 0.0)
        delta = max(filled - previous_filled, 0.0)
        current_quantity = max(self._coerce_float(group.get("net_quantity")) or 0.0, 0.0)
        intent_type = str(order.get("intentType") or "").strip().upper()
        position_effect = str(order.get("positionEffect") or "").strip().upper()
        status = str(order.get("status") or "").strip().lower()
        is_entry = intent_type == "ENTRY" or position_effect in {"OPEN", "INCREASE"}
        is_exit = intent_type == "EXIT" or position_effect in {"CLOSE", "REDUCE"}

        if delta <= 1e-12:
            if (
                current_quantity <= 1e-12
                and str(group.get("status") or "").strip().lower() == "pending"
                and status in {"rejected", "cancelled", "apicancelled", "inactive"}
            ):
                metadata.update(
                    {
                        "pendingOwnerRouteKey": None,
                        "pendingRouteEpisodeId": None,
                        "pendingProducerNodeId": None,
                    }
                )
                updated = await self.repository.update_position_group_snapshot(
                    group_id,
                    status="closed",
                    net_quantity=0.0,
                    realized_pnl=self._coerce_float(group.get("realized_pnl")) or 0.0,
                    unrealized_pnl=0.0,
                    metadata=metadata,
                    close_group=True,
                )
                return dict(
                    updated
                    or {
                        **dict(group),
                        "status": "closed",
                        "net_quantity": 0.0,
                        "metadata": metadata,
                    }
                )
            return dict(group)

        reconciled[order_id] = filled
        metadata["reconciledOrderFills"] = reconciled
        next_quantity = current_quantity
        next_status = str(group.get("status") or "pending")
        close_group = False
        entry_order_id: int | None = None
        exit_order_id: int | None = None
        if is_entry:
            next_quantity = current_quantity + delta
            next_status = "open"
            entry_order_id = int(order.get("orderId") or 0) or None
            metadata.update(
                {
                    "entrySide": str(order.get("side") or "").strip().lower(),
                    "ownerRouteKey": order.get("routeKey") or metadata.get("pendingOwnerRouteKey"),
                    "entryRouteEpisodeId": order.get("routeEpisodeId") or metadata.get("pendingRouteEpisodeId"),
                    "entryProducerNodeId": order.get("producerNodeId") or metadata.get("pendingProducerNodeId"),
                    "pendingOwnerRouteKey": None,
                    "pendingRouteEpisodeId": None,
                    "pendingProducerNodeId": None,
                }
            )
        elif is_exit:
            next_quantity = max(current_quantity - delta, 0.0)
            exit_order_id = int(order.get("orderId") or 0) or None
            if next_quantity <= 1e-12:
                next_status = "closed"
                close_group = True
                metadata.update(
                    {
                        "ownerRouteKey": None,
                        "entryRouteEpisodeId": None,
                        "entryProducerNodeId": None,
                    }
                )
            else:
                next_status = "open"
        else:
            return dict(group)

        updated = await self.repository.update_position_group_snapshot(
            group_id,
            status=next_status,
            net_quantity=next_quantity,
            realized_pnl=self._coerce_float(order.get("realizedPnl"))
            or self._coerce_float(group.get("realized_pnl"))
            or 0.0,
            unrealized_pnl=self._coerce_float(order.get("unrealizedPnl")) or 0.0,
            entry_order_id=entry_order_id,
            exit_order_id=exit_order_id,
            metadata=metadata,
            close_group=close_group,
        )
        if close_group and group.get("entry_order_id") is not None:
            deployment_id = int(group.get("deployment_id") or 0)
            if deployment_id > 0:
                deployment = await self.repository.get_deployment(deployment_id)
                if deployment is not None:
                    await self._stop_deployment_if_completed_trade_limit_reached(deployment)
        return dict(
            updated
            or {
                **dict(group),
                "status": next_status,
                "net_quantity": next_quantity,
                "metadata": metadata,
            }
        )

    async def create_package_from_spec(
        self,
        request: StrategySpecCreateFromSpecRequest,
    ) -> StrategySpecBundleSaveResponse:
        bundle = self._build_bundle_from_spec(request, local_user=True)
        import_request = StrategySpecImportRequest(
            bundle=bundle,
            source="local_user",
            overwriteExisting=request.overwrite_existing,
        )
        import_result = await self.import_bundle(import_request)
        if not import_result.accepted:
            raise ValueError("spec bundle import failed validation")
        return await self._build_bundle_save_response(
            package_key=bundle.release_metadata.package_key,
            version_label=import_result.summary.version_label,
            import_result=import_result,
        )

    async def import_bundle(
        self,
        request: StrategySpecImportRequest,
        *,
        installed_from_release_uri: str | None = None,
        update_channel: str | None = None,
        remote_workflow_id: str | None = None,
        remote_package_key: str | None = None,
        remote_version_label: str | None = None,
    ) -> StrategySpecImportResponse:
        bundle = request.bundle.model_copy(deep=True)
        local_user = request.source == "local_user"
        if local_user and any((installed_from_release_uri, remote_workflow_id,
                               remote_package_key, remote_version_label)):
            raise ValueError("local_user_package_cannot_claim_cloud_release")
        if local_user:
            # User supplied metrics/baselines are not platform-verified evidence.
            bundle.runtime_baseline = None
            bundle.manifest.metrics_spec = {}
            bundle.manifest.metadata["origin"] = "LOCAL_USER"
            bundle.manifest.metadata["platformCertified"] = False
        issues: list[StrategySpecImportIssue] = []
        if self._is_research_only_audit_metadata(bundle.manifest.metadata):
            issues.append(StrategySpecImportIssue(
                severity="error",
                path="bundle.manifest.metadata.auditProvenance",
                message=RESEARCH_ONLY_AUDIT_IMPORT_ERROR,
            ))
        try:
            self._require_trading_execution_capabilities(bundle, storing_package=True)
        except ValueError as exc:
            issues.append(StrategySpecImportIssue(
                severity="error",
                path="bundle.normalizedSpec.stageGraphSpec",
                message=str(exc),
            ))

        computed_hash = compute_strategy_spec_hash(bundle.normalized_spec)
        release_hash = bundle.release_metadata.spec_hash
        if computed_hash != release_hash:
            issues.append(
                StrategySpecImportIssue(
                    severity="error",
                    path="bundle.releaseMetadata.specHash",
                    message="release metadata specHash does not match normalizedSpec hash",
                )
            )

        manifest_schema = bundle.manifest.schema_version
        release_schema = bundle.release_metadata.schema_version
        if manifest_schema != release_schema:
            issues.append(
                StrategySpecImportIssue(
                    severity="error",
                    path="bundle.manifest.schemaVersion",
                    message="manifest schemaVersion does not match release metadata",
                )
            )

        metadata_name = bundle.normalized_spec.metadata.name.strip()
        if not metadata_name:
            issues.append(
                StrategySpecImportIssue(
                    severity="error",
                    path="bundle.normalizedSpec.metadata.name",
                    message="normalizedSpec metadata.name is required",
                )
            )

        package_metadata_name = str(bundle.manifest.metadata.get("name") or "").strip()
        if package_metadata_name and package_metadata_name != metadata_name:
            issues.append(
                StrategySpecImportIssue(
                    severity="warning",
                    path="bundle.manifest.metadata.name",
                    message="manifest metadata.name differs from normalizedSpec metadata.name",
                )
            )

        compatible = (
            all(report.compatible for report in bundle.compatibility_reports)
            if bundle.compatibility_reports
            else True
        )
        if not compatible:
            issues.append(
                StrategySpecImportIssue(
                    severity="warning",
                    path="bundle.compatibilityReports",
                    message="bundle contains compatibility reports marked incompatible",
                )
            )

        package_type = str(bundle.manifest.package_type or "").strip().upper()
        raw_ml_runtime = bundle.manifest.runtime_specs.get("mlStrategy")
        if package_type == "ML_STRATEGY_PACKAGE":
            if not isinstance(raw_ml_runtime, Mapping):
                issues.append(
                    StrategySpecImportIssue(
                        severity="error",
                        path="bundle.manifest.runtimeSpecs.mlStrategy",
                        message="ML StrategyPackage requires a typed mlStrategy runtime spec",
                    )
                )
            elif not self._ml_bundle_signature_secret and self._require_ml_bundle_signature:
                issues.append(
                    StrategySpecImportIssue(
                        severity="error",
                        path="bundle.manifest.runtimeSpecs.mlStrategy.signature",
                        message="local ML package trust secret is not configured",
                    )
                )
            else:
                try:
                    ml_runtime = verify_ml_strategy_runtime_spec(
                        raw_ml_runtime,
                        key_id=self._ml_bundle_signature_key_id,
                        secret=self._ml_bundle_signature_secret,
                        require_signature=self._require_ml_bundle_signature,
                    )
                    if (
                        ml_runtime.decision_contract == "CANDIDATE_FILTER"
                        and ml_runtime.upstream_strategy_spec_ref is not None
                        and ml_runtime.upstream_strategy_spec_ref.spec_hash != computed_hash
                    ):
                        raise MlStrategyPackageError(
                            "ml_candidate_filter_strategy_spec_hash_mismatch"
                        )
                except MlStrategyPackageError as exc:
                    issues.append(
                        StrategySpecImportIssue(
                            severity="error",
                            path="bundle.manifest.runtimeSpecs.mlStrategy",
                            message=str(exc),
                        )
                    )
        elif raw_ml_runtime is not None:
            issues.append(
                StrategySpecImportIssue(
                    severity="error",
                    path="bundle.manifest.runtimeSpecs.mlStrategy",
                    message="mlStrategy runtime spec requires packageType ML_STRATEGY_PACKAGE",
                )
            )

        if not local_user and bundle.normalized_spec.screener_strategy_spec is not None:
            issues.append(StrategySpecImportIssue(severity="error",
                path="bundle.normalizedSpec.screenerStrategySpec",
                message="Screener templates are local-user strategies and cannot be imported as a Studio release"))

        if local_user:
            try:
                dedicated = bundle.normalized_spec.screener_strategy_spec
                if dedicated is not None:
                    from ati_shared_sdk.common.screener_strategy import ScreenerStrategyContract
                    # This is a typed native rule program, with dynamic inputs;
                    # the fixed-symbol graph validator is a different domain.
                    ScreenerStrategyContract.model_validate(dedicated)
                    if dedicated.risk.max_positions != 1:
                        raise ValueError('screener_v1_single_position_portfolio_required')
                elif not bundle.normalized_spec.stage_graph_spec.nodes:
                    raise ValueError("local_user_package_requires_executable_nodes")
                else:
                    self._validate_deployment_workflow(bundle, {})
            except ValueError as exc:
                issues.append(StrategySpecImportIssue(severity="error",
                    path="bundle.normalizedSpec.stageGraphSpec", message=str(exc)))
            if package_type == "ML_STRATEGY_PACKAGE":
                issues.append(StrategySpecImportIssue(severity="error",
                    path="bundle.manifest.packageType",
                    message="local_user import currently supports rule and Agent packages; ML requires its verified release path"))
            issues.append(StrategySpecImportIssue(severity="warning",
                path="source", message="LOCAL_USER: user-created package, not a verified Studio release"))
        elif bundle.release_metadata.signature is None:
            issues.append(
                StrategySpecImportIssue(
                    severity="error" if (self._require_bundle_signature or request.source in {"manual_upload", "cloud_release"}) else "warning",
                    path="bundle.releaseMetadata.signature",
                    message="bundle release signature is missing",
                )
            )
        else:
            if bundle.release_metadata.signature.key_id != self._bundle_signature_key_id:
                issues.append(
                    StrategySpecImportIssue(
                        severity="error",
                        path="bundle.releaseMetadata.signature.keyId",
                        message=(
                            "bundle release signature keyId does not match local trust configuration"
                        ),
                    )
                )
            else:
                signature_ok, signature_message = verify_release_metadata_signature(
                    bundle.release_metadata,
                    secret=self._bundle_signature_secret,
                )
                if not signature_ok:
                    issues.append(
                        StrategySpecImportIssue(
                            severity="error",
                            path="bundle.releaseMetadata.signature",
                            message=signature_message,
                        )
                    )

        summary = StrategySpecImportSummary(
            packageKey=bundle.release_metadata.package_key,
            versionLabel=bundle.release_metadata.version_label,
            schemaVersion=bundle.release_metadata.schema_version,
            specHash=computed_hash,
            workflowName=metadata_name,
            compatibilityReportCount=len(bundle.compatibility_reports),
        )
        has_error = any(issue.severity == "error" for issue in issues)
        response = StrategySpecImportResponse(
            ok=not has_error,
            accepted=not has_error,
            summary=summary,
            issues=issues,
        )
        if has_error:
            return response
        if bundle.runtime_baseline is not None:
            bundle.manifest.metrics_spec = {
                **dict(bundle.manifest.metrics_spec or {}),
                "runtimeBaseline": bundle.runtime_baseline.model_dump(
                    by_alias=True,
                    mode="json",
                ),
            }
        stored = await self.repository.import_bundle(
            bundle=bundle,
            source=request.source,
            overwrite_existing=request.overwrite_existing,
            installed_from_release_uri=installed_from_release_uri,
            update_channel=update_channel,
            remote_workflow_id=remote_workflow_id,
            remote_package_key=remote_package_key,
            remote_version_label=remote_version_label,
            import_diagnostics=response.model_dump(by_alias=True, mode="json"),
        )
        response.summary.version_label = stored["version_label"]
        self._invalidate_package_list_cache()
        await self._publish_catalog_change(packageKey=bundle.release_metadata.package_key)
        return response

    async def list_packages(self) -> StrategySpecPackageListResponse:
        now = time_module.monotonic()
        cached = self._package_list_cache
        if cached is not None and now < self._package_list_cache_expires_at:
            return cached.model_copy(deep=True)

        async with self._package_list_cache_lock:
            now = time_module.monotonic()
            cached = self._package_list_cache
            if cached is not None and now < self._package_list_cache_expires_at:
                return cached.model_copy(deep=True)
            rows = await self.repository.list_packages()
            response = StrategySpecPackageListResponse(
                items=[StrategySpecPackageSummary.model_validate(row) for row in rows]
            )
            self._package_list_cache = response
            self._package_list_cache_expires_at = now + 30.0
            return response.model_copy(deep=True)

    async def get_package(self, package_id: int) -> StrategySpecPackageDetailResponse | None:
        package = await self.repository.get_package(package_id)
        if package is None:
            return None
        agent_strategy = False
        screener_strategy = None
        latest_version_id = self._coerce_int(package.get("latest_version_id"))
        if latest_version_id is not None:
            get_payload = getattr(self.repository, "get_version_bundle_payload", None)
            if callable(get_payload):
                payload = await get_payload(latest_version_id)
                if payload is not None:
                    normalized = payload.get("normalizedSpec")
                    screener_strategy = normalized.get("screenerStrategySpec") if isinstance(normalized, Mapping) else None
                    graph = normalized.get("stageGraphSpec") if isinstance(normalized, Mapping) else None
                    nodes = graph.get("nodes") if isinstance(graph, Mapping) else None
                    agent_strategy = isinstance(nodes, list) and any(
                        isinstance(node, Mapping) and node.get("type") == "decision.agent_signal"
                        for node in nodes
                    )
            else:
                bundle = await self.repository.get_version_bundle(latest_version_id)
                if bundle is not None:
                    agent_strategy = bool(self._agent_signal_nodes(bundle))
                    contract = bundle.normalized_spec.screener_strategy_spec
                    screener_strategy = contract.model_dump(mode="json", by_alias=True) if contract is not None else None
        return StrategySpecPackageDetailResponse(
            package=StrategySpecPackageSummary.model_validate(package),
            agentStrategy=agent_strategy,
            agentProviderRequired=agent_strategy,
            screenerStrategy=screener_strategy,
        )

    async def delete_package(self, package_id: int) -> None:
        deleted = await self.repository.delete_package(package_id)
        if not deleted:
            raise KeyError("package not found")
        self._invalidate_package_list_cache()
        await self._publish_catalog_change(packageId=package_id, deleted=True)

    async def get_version(self, version_id: int) -> StrategySpecVersionSummary | None:
        row = await self.repository.get_version(version_id)
        if row is None:
            return None
        return StrategySpecVersionSummary.model_validate(row)

    def _sign_bundle(self, bundle: StrategyPackageBundle) -> StrategyPackageBundle:
        next_bundle = bundle.model_copy(deep=True)
        next_bundle.release_metadata.spec_hash = compute_strategy_spec_hash(next_bundle.normalized_spec)
        next_bundle.normalized_spec.spec_hash = next_bundle.release_metadata.spec_hash
        next_bundle.release_metadata.signature = sign_release_metadata(
            next_bundle.release_metadata,
            key_id=self._bundle_signature_key_id,
            secret=self._bundle_signature_secret,
        )
        return next_bundle

    def _retarget_bundle_package_key(
        self,
        bundle: StrategyPackageBundle,
        package_key: str,
    ) -> StrategyPackageBundle:
        next_bundle = bundle.model_copy(deep=True)
        next_bundle.release_metadata.package_key = package_key
        return self._sign_bundle(next_bundle)

    async def check_updates(
        self,
        request: StrategySpecUpdateCheckRequest,
        cloud_request_headers: Mapping[str, str] | None = None,
    ) -> StrategySpecUpdateCheckResponse:
        packages = await self.repository.list_packages()
        package_ids = set(request.package_ids)
        if package_ids:
            packages = [row for row in packages if int(row["id"]) in package_ids]
        items: list[StrategySpecUpdateCheckItem] = []
        async with httpx.AsyncClient(
            timeout=self._request_timeout,
            headers=self._cloud_authorization_headers_for_request(cloud_request_headers),
        ) as client:
            for package in packages:
                package_id = int(package["id"])
                package_key = str(package["package_key"])
                latest_version = None
                local_spec_hash = None
                latest_version_id = package.get("latest_version_id")
                if latest_version_id is not None:
                    latest_version = await self.repository.get_version(int(latest_version_id))
                    try:
                        local_bundle = await self.repository.get_version_bundle(
                            int(latest_version_id)
                        )
                    except Exception:
                        LOGGER.exception(
                            "Failed to load installed Strategy Spec bundle while checking updates "
                            "for package %s",
                            package_id,
                        )
                    else:
                        if local_bundle is not None:
                            local_spec_hash = self._stable_strategy_spec_hash(
                                local_bundle.normalized_spec
                            )
                workflow_identity = await self._resolve_remote_workflow_identity(
                    package=package,
                    latest_version=latest_version,
                )
                if isinstance(workflow_identity, str):
                    remote_error = workflow_identity
                    workflow_id = None
                else:
                    workflow_id, _remote_package_key = workflow_identity
                    remote_error = None
                local_version_label = (
                    str((latest_version or {}).get("remote_version_label") or package.get("latest_version_label") or "").strip()
                    or None
                )
                current_version_label = local_version_label
                current_workflow_version = self._parse_workflow_version_label(current_version_label)
                if workflow_id is not None:
                    latest_remote = await self._fetch_remote_workflow_active_version(
                        client=client,
                        cloud_base_url=self._resolve_cloud_base_url(request.cloud_base_url),
                        workflow_id=workflow_id,
                    )
                    remote_error = latest_remote if isinstance(latest_remote, str) else None
                if remote_error is not None:
                    items.append(
                        StrategySpecUpdateCheckItem(
                            packageId=package_id,
                            packageKey=package_key,
                            localVersionLabel=local_version_label,
                            currentVersionLabel=current_version_label,
                            currentWorkflowVersion=current_workflow_version,
                            remoteVersionLabel=None,
                            remoteWorkflowVersion=None,
                            remoteSpecHash=None,
                            remotePublishedAt=None,
                            hasUpdate=False,
                            downloadUrl=None,
                            releaseNotes=None,
                            error=remote_error,
                        )
                    )
                    continue
                assert not isinstance(latest_remote, str)
                if latest_remote is None:
                    items.append(
                        StrategySpecUpdateCheckItem(
                            packageId=package_id,
                            packageKey=package_key,
                            localVersionLabel=local_version_label,
                            currentVersionLabel=current_version_label,
                            currentWorkflowVersion=current_workflow_version,
                            remoteVersionLabel=None,
                            remoteWorkflowVersion=None,
                            remoteSpecHash=None,
                            remotePublishedAt=None,
                            hasUpdate=False,
                            downloadUrl=None,
                            releaseNotes=None,
                            error=None,
                        )
                    )
                    continue
                remote_version_number = self._coerce_int(latest_remote.get("version"))
                remote_version_label = (
                    self._workflow_version_label(remote_version_number)
                    if remote_version_number is not None
                    else None
                )
                remote_spec_hash = None
                if workflow_id is not None and remote_version_number is not None:
                    remote_version_spec = await self._fetch_remote_workflow_version_spec(
                        client=client,
                        cloud_base_url=self._resolve_cloud_base_url(request.cloud_base_url),
                        workflow_id=workflow_id,
                        version=remote_version_number,
                    )
                    if isinstance(remote_version_spec, SpecUpgradeGuidance):
                        items.append(
                            StrategySpecUpdateCheckItem(
                                packageId=package_id,
                                packageKey=package_key,
                                localVersionLabel=local_version_label,
                                currentVersionLabel=current_version_label,
                                currentWorkflowVersion=current_workflow_version,
                                remoteVersionLabel=remote_version_label,
                                remoteWorkflowVersion=remote_version_number,
                                remoteSpecHash=None,
                                remotePublishedAt=self._string_or_none(latest_remote.get("updatedAt")),
                                hasUpdate=False,
                                downloadUrl=None,
                                releaseNotes=self._string_or_none(latest_remote.get("changeNote")),
                                error=remote_version_spec.message,
                                upgradeGuidance=remote_version_spec,
                            )
                        )
                        continue
                    if isinstance(remote_version_spec, str):
                        items.append(
                            StrategySpecUpdateCheckItem(
                                packageId=package_id,
                                packageKey=package_key,
                                localVersionLabel=local_version_label,
                                currentVersionLabel=current_version_label,
                                currentWorkflowVersion=current_workflow_version,
                                remoteVersionLabel=remote_version_label,
                                remoteWorkflowVersion=remote_version_number,
                                remoteSpecHash=None,
                                remotePublishedAt=self._string_or_none(latest_remote.get("updatedAt")),
                                hasUpdate=False,
                                downloadUrl=None,
                                releaseNotes=self._string_or_none(latest_remote.get("changeNote")),
                                error=remote_version_spec,
                            )
                        )
                        continue
                    _, remote_spec = remote_version_spec
                    remote_spec_hash = self._stable_strategy_spec_hash(remote_spec)
                # The active version is the update target, even when Studio
                # deliberately activated an older revision.
                active_version_changed = (
                    remote_version_number is not None
                    and remote_version_number != current_workflow_version
                )
                remote_version_newer = remote_version_number is not None and (
                    current_workflow_version is None
                    or remote_version_number > current_workflow_version
                )
                same_version_content_changed = bool(
                    remote_version_number is not None
                    and current_workflow_version == remote_version_number
                    and local_spec_hash is not None
                    and remote_spec_hash is not None
                    and local_spec_hash != remote_spec_hash
                )
                has_update = active_version_changed or same_version_content_changed
                update_reason = (
                    "remote_version_newer"
                    if remote_version_newer
                    else "spec_content_changed"
                    if same_version_content_changed
                    else None
                )
                items.append(
                    StrategySpecUpdateCheckItem(
                        packageId=package_id,
                        packageKey=package_key,
                        localVersionLabel=local_version_label,
                        currentVersionLabel=current_version_label,
                        currentWorkflowVersion=current_workflow_version,
                        remoteVersionLabel=remote_version_label,
                        remoteWorkflowVersion=remote_version_number,
                        localSpecHash=local_spec_hash,
                        remoteSpecHash=remote_spec_hash,
                        updateReason=update_reason,
                        remotePublishedAt=self._string_or_none(latest_remote.get("updatedAt")),
                        hasUpdate=has_update,
                        downloadUrl=None,
                        releaseNotes=self._string_or_none(latest_remote.get("changeNote")),
                        error=None,
                    )
                )
        return StrategySpecUpdateCheckResponse(items=items)

    async def install_update(
        self,
        package_id: int,
        request: StrategySpecInstallUpdateRequest,
        cloud_request_headers: Mapping[str, str] | None = None,
    ) -> StrategySpecInstallUpdateResponse:
        package = await self.repository.get_package(package_id)
        if package is None:
            raise KeyError("package not found")
        package_key = str(package["package_key"])
        latest_version_id = package.get("latest_version_id")
        latest_version = None
        if latest_version_id is not None:
            latest_version = await self.repository.get_version(int(latest_version_id))
        workflow_identity = await self._resolve_remote_workflow_identity(
            package=package,
            latest_version=latest_version,
        )
        if isinstance(workflow_identity, str):
            raise ValueError(workflow_identity)
        workflow_id, remote_package_key = workflow_identity
        async with httpx.AsyncClient(
            timeout=self._request_timeout,
            headers=self._cloud_authorization_headers_for_request(cloud_request_headers),
        ) as client:
            expected_version = self._parse_workflow_version_label(request.target_version_label)
            if request.target_version_label is not None and (
                expected_version is None or expected_version < 1
            ):
                raise ValueError("target workflow version is invalid")
            selected_remote = await self._fetch_remote_workflow_active_version(
                client=client,
                cloud_base_url=self._resolve_cloud_base_url(request.cloud_base_url),
                workflow_id=workflow_id,
            )
            if isinstance(selected_remote, str):
                raise ValueError(selected_remote)
            if selected_remote is None:
                raise ValueError("remote workflow has no active version")
            target_version_number = self._coerce_int(selected_remote.get("version"))
            if target_version_number is None or target_version_number < 1:
                raise ValueError("remote workflow active version is invalid")
            if expected_version is not None and expected_version != target_version_number:
                raise ValueError("Studio active version has changed; check updates again before installing")
            remote_version_label = self._workflow_version_label(target_version_number)
            remote_version_spec = await self._fetch_remote_workflow_version_spec(
                client=client,
                cloud_base_url=self._resolve_cloud_base_url(request.cloud_base_url),
                workflow_id=workflow_id,
                version=target_version_number,
            )
            if isinstance(remote_version_spec, SpecUpgradeGuidance):
                raise SpecUpgradeRequiredError(remote_version_spec)
            if isinstance(remote_version_spec, str):
                raise ValueError(remote_version_spec)
            remote_workflow, normalized_spec = remote_version_spec
            runtime_baseline = await self._fetch_remote_workflow_runtime_baseline(
                client=client,
                cloud_base_url=self._resolve_cloud_base_url(request.cloud_base_url),
                workflow_id=workflow_id,
                version=target_version_number,
            )
        # The repository keeps an already imported revision immutable, including
        # when Studio republishes changed content under the same workflow version.
        overwrite_existing = True
        create_request = StrategySpecCreateFromSpecRequest(
            packageKey=package_key,
            versionLabel=remote_version_label,
            name=remote_workflow.name or normalized_spec.metadata.name,
            description=remote_workflow.description,
            tags=remote_workflow.tags,
            releaseNotes=self._string_or_none(selected_remote.get("changeNote")),
            normalizedSpec=normalized_spec,
            runtimeBaseline=runtime_baseline,
            overwriteExisting=overwrite_existing,
        )
        bundle = self._build_bundle_from_spec(create_request)
        bundle = self._retarget_bundle_package_key(bundle, package_key)
        remote_spec_uri = (
            f"{self._resolve_cloud_base_url(request.cloud_base_url)}/strategy-studio/spec?"
            f"{urlencode({'workflow_id': workflow_id, 'version': target_version_number})}"
        )
        import_request = StrategySpecImportRequest(
            bundle=bundle,
            source="cloud_release",
            overwriteExisting=overwrite_existing,
        )
        import_result = await self.import_bundle(
            import_request,
            installed_from_release_uri=remote_spec_uri,
            update_channel=request.channel,
            remote_workflow_id=workflow_id,
            remote_package_key=remote_package_key,
            remote_version_label=remote_version_label,
        )
        if not import_result.accepted:
            raise ValueError("remote workflow version import failed validation")
        package_detail = await self.get_package(package_id)
        if package_detail is None:
            raise RuntimeError("package disappeared after update install")
        version_row = await self.repository.get_version_by_label(package_id, import_result.summary.version_label)
        version = (
            None if version_row is None else StrategySpecVersionSummary.model_validate(version_row)
        )
        if version is None:
            raise RuntimeError("installed version was not found after import")
        return StrategySpecInstallUpdateResponse(
            ok=True,
            package=package_detail.package,
            version=version,
            importResult=import_result,
        )

    async def create_deployment(
        self,
        request: StrategySpecDeploymentCreateRequest,
    ) -> StrategySpecDeploymentSummary:
        package = await self.repository.get_package(request.package_id)
        if package is None:
            raise KeyError("package not found")
        version = await self.repository.get_version(request.version_id)
        if version is None or int(version["package_id"]) != request.package_id:
            raise ValueError("version does not belong to package")
        bundle = await self._get_version_bundle_or_raise(request.version_id)
        if getattr(getattr(getattr(bundle, "normalized_spec", None), "metadata", None), "usage", None) == "SCREENER":
            # A dynamic template must never fall through the legacy fixed-symbol
            # or first-qualified one-shot path and acquire trading authority.
            raise ValueError("screener_strategy_requires_portfolio_binding")
        self._require_trading_execution_capabilities(bundle)
        is_ml_package = (
            str(bundle.manifest.package_type or "").strip().upper()
            == "ML_STRATEGY_PACKAGE"
        )
        one_shot = request.deployment_type == "SCREENER_ONE_SHOT"
        if is_ml_package and one_shot:
            raise ValueError("ml_strategy_screener_one_shot_not_supported")
        ml_runtime = None
        if is_ml_package:
            ml_runtime = self._require_verified_ml_runtime_spec(bundle)
            if request.runtime_override:
                raise ValueError("ml_strategy_runtime_override_forbidden")
        if one_shot:
            if request.symbol_override:
                raise ValueError("one_shot_symbol_override_must_be_empty")
            if request.screener_binding is None:
                raise ValueError("one_shot_screener_binding_required")
            if str(package.get("lifecycle_status") or "").lower() != "published":
                raise ValueError("one_shot_package_not_published")
            if str(version.get("state") or "").lower() != "published":
                raise ValueError("one_shot_version_not_published")
        manual_screener_deployment = self._is_manual_screener_deployment(
            request.runtime_override
        )
        if manual_screener_deployment:
            self._validate_manual_screener_trade_parameters(
                symbol=request.symbol_override,
                runtime_override=request.runtime_override,
            )
            request.symbol_override = str(request.symbol_override).strip().upper()
        runtime_override = self._normalize_runtime_override(request.runtime_override)
        if ml_runtime is not None:
            runtime_override = self._ml_runtime_override(ml_runtime)
        agent_provider_validation = await self._require_agent_provider_ready(
            bundle,
            {
                "symbol_override": request.symbol_override,
                "runtime_override": runtime_override,
            },
        )
        workflow_validation = self._validate_deployment_workflow(
            bundle,
            {
                "symbol_override": request.symbol_override,
                "runtime_override": runtime_override,
            },
        )
        run_id = f"spec-deployment-{uuid.uuid4().hex[:12]}"
        subscription_bindings = (
            []
            if one_shot
            else self._build_subscription_bindings(
                bundle,
                None,
                symbol_override=request.symbol_override,
            )
        )
        runtime_state = self._build_runtime_state(
            bundle,
            deployment_id=None,
            run_id=run_id,
            status="draft",
            symbol_override=request.symbol_override,
            runtime_profile_key=request.runtime_profile_key,
            subscription_bindings=subscription_bindings,
            existing_state=None,
        )
        create_kwargs = dict(
            package_id=request.package_id,
            version_id=request.version_id,
            runtime_profile_key=request.runtime_profile_key,
            run_id=run_id,
            symbol_override=request.symbol_override,
            runtime_override=runtime_override,
            runtime_state=runtime_state,
            subscription_bindings=subscription_bindings,
            compatibility_snapshot={
                "runtimeProfileKey": request.runtime_profile_key,
                "subscriptionBindingCount": len(subscription_bindings),
                "compatible": True,
            },
            deployment_validation={
                **workflow_validation,
                "specHash": bundle.release_metadata.spec_hash,
                "packageType": bundle.manifest.package_type,
                **(
                    {
                        "mlRuntimeVerified": True,
                        "mlQuarantineStatus": "VERIFIED",
                        "mlStrategyPackageHash": (
                            ml_runtime.release_manifest.strategy_package_hash
                        ),
                        "mlDecisionContract": ml_runtime.decision_contract,
                        "mlResearchTrack": ml_runtime.research_track,
                        "mlActivation": {
                            "activeVersionId": request.version_id,
                            "activePackageHash": (
                                ml_runtime.release_manifest.strategy_package_hash
                            ),
                            "rollbackVersionId": None,
                            "rollbackPackageHash": None,
                            "switchedAt": None,
                        },
                    }
                    if ml_runtime is not None
                    else {}
                ),
                "symbolOverride": request.symbol_override,
                "runtimeOverride": runtime_override,
                "subscriptionBindings": subscription_bindings,
                **(
                    {"agentStrategy": True, "agentProvider": agent_provider_validation}
                    if agent_provider_validation is not None
                    else {}
                ),
            },
            deployment_type=request.deployment_type,
            screener_id=request.screener_binding.screener_id if request.screener_binding else None,
            screener_revision=request.screener_binding.screener_revision if request.screener_binding else None,
            selection_policy=request.screener_binding.selection_policy if request.screener_binding else None,
            one_shot_state="WAITING_FOR_SYMBOL" if one_shot else None,
            deadline_at=(
                self._parse_datetime(request.screener_binding.deadline_at)
                if request.screener_binding and request.screener_binding.deadline_at
                else None
            ),
        )
        if manual_screener_deployment:
            async with self._manual_screener_deployment_lock:
                active = await self.repository.active_screener_origin_deployments_for_symbol(
                    symbol=str(request.symbol_override).strip()
                )
                if active:
                    raise ValueError("screener_deployment_symbol_already_active")
                row = await self.repository.create_deployment(**create_kwargs)
        else:
            row = await self.repository.create_deployment(**create_kwargs)
        await self._save_deployment_runtime_baseline_from_bundle(row, bundle)
        await self.repository.record_event(
            package_id=request.package_id,
            version_id=request.version_id,
            deployment_id=int(row["deployment_id"]),
            event_scope="deploy",
            event_type="deployment",
            event_name="strategy_spec.deployment.created",
            trace_type="deployment",
            trace_id=f"deployment:{row['deployment_id']}:created",
            severity="info",
            payload={
                "deploymentId": row["deployment_id"],
                "runtimeProfileKey": request.runtime_profile_key,
                "runId": run_id,
                "deploymentType": request.deployment_type,
                "oneShotState": "WAITING_FOR_SYMBOL" if one_shot else None,
            },
        )
        response = StrategySpecDeploymentSummary.model_validate(row)
        if one_shot and request.screener_binding is not None:
            snapshot = await self.repository.latest_screener_candidate_snapshot(
                screener_id=request.screener_binding.screener_id,
                screener_revision=request.screener_binding.screener_revision,
            )
            if snapshot is not None:
                seed = f"{request.screener_binding.screener_id}:{snapshot['run_id']}:{snapshot['symbol_key']}"
                candidate_id = hashlib.sha256(seed.encode()).hexdigest()[:32]
                claimed = await self.deliver_one_shot_candidate(
                    StrategySpecOneShotCandidateEvent(
                        eventId=f"snapshot-{candidate_id}", candidateId=candidate_id,
                        screenerId=request.screener_binding.screener_id,
                        screenerRevision=request.screener_binding.screener_revision,
                        symbol=str(snapshot["symbol"]), symbolKey=str(snapshot["symbol_key"]),
                        qualifiedAt=str(snapshot["qualified_at"]), selectionRank=0,
                        snapshotVersion=1, fields=dict(snapshot["fields"]), contract={},
                    )
                )
                if claimed:
                    response = claimed[0]
        await self._publish_catalog_change(deploymentId=response.deployment_id)
        return response

    async def deliver_one_shot_candidate(
        self, event: StrategySpecOneShotCandidateEvent
    ) -> list[StrategySpecDeploymentSummary]:
        deployments = await self.repository.waiting_one_shot_deployments(
            screener_id=event.screener_id,
            screener_revision=event.screener_revision,
        )
        claimed_items: list[StrategySpecDeploymentSummary] = []
        for deployment in deployments:
            claimed = await self.repository.claim_one_shot_candidate(
                int(deployment["deployment_id"]),
                event_id=event.event_id,
                candidate_id=event.candidate_id,
                symbol=event.symbol,
                symbol_key=event.symbol_key,
                contract=dict(event.contract),
                payload=event.model_dump(by_alias=True, mode="json"),
            )
            if claimed is None:
                continue
            bundle = await self._get_version_bundle_or_raise(int(claimed["version_id"]))
            bindings = self._build_subscription_bindings(
                bundle, None, symbol_override=event.symbol
            )
            runtime_state = self._build_runtime_state(
                bundle,
                deployment_id=int(claimed["deployment_id"]),
                run_id=claimed.get("run_id"),
                status="draft",
                symbol_override=event.symbol,
                runtime_profile_key=str(claimed["runtime_profile_key"]),
                subscription_bindings=bindings,
                existing_state=claimed.get("runtime_state"),
            )
            claimed = await self.repository.update_deployment(
                int(claimed["deployment_id"]),
                version_id=int(claimed["version_id"]),
                runtime_profile_key=str(claimed["runtime_profile_key"]),
                symbol_override=event.symbol,
                runtime_override=dict(claimed.get("runtime_override") or {}),
                runtime_state=runtime_state,
                subscription_bindings=bindings,
                compatibility_snapshot=dict(claimed.get("compatibility_snapshot") or {}),
                deployment_validation={
                    **dict(claimed.get("deployment_validation") or {}),
                    "assignedSymbol": event.symbol,
                    "candidateId": event.candidate_id,
                    "candidateEventId": event.event_id,
                },
            )
            if claimed is None:
                continue
            await self.repository.record_event(
                package_id=int(claimed["package_id"]), version_id=int(claimed["version_id"]),
                deployment_id=int(claimed["deployment_id"]), run_id=claimed.get("run_id"),
                event_scope="deploy", event_type="one_shot",
                event_name="strategy_spec.one_shot.symbol_assigned",
                trace_type="candidate", trace_id=event.candidate_id, severity="info",
                payload=event.model_dump(by_alias=True, mode="json"),
            )
            deployment_id = int(claimed["deployment_id"])
            try:
                await self.start_deployment(deployment_id, _one_shot_internal=True)
                await self.repository.update_one_shot_state(deployment_id, "WAITING_FOR_ENTRY")
                self._ensure_one_shot_monitor(deployment_id)
            except Exception as exc:
                await self.repository.update_one_shot_state(
                    deployment_id, "START_FAILED", completion_reason="AUTO_START_FAILED"
                )
                await self.repository.record_event(
                    package_id=int(claimed["package_id"]), version_id=int(claimed["version_id"]),
                    deployment_id=deployment_id, run_id=claimed.get("run_id"),
                    event_scope="deploy", event_type="one_shot",
                    event_name="strategy_spec.one_shot.start_failed",
                    trace_type="deployment", trace_id=f"deployment:{deployment_id}:one-shot-start",
                    severity="error", payload={"error": str(exc)},
                )
            refreshed = await self.repository.get_deployment(int(claimed["deployment_id"]))
            if refreshed is not None:
                claimed_items.append(StrategySpecDeploymentSummary.model_validate(refreshed))
        return claimed_items

    def _ensure_one_shot_monitor(self, deployment_id: int) -> None:
        current = self._one_shot_monitor_tasks.get(deployment_id)
        if current is None or current.done():
            self._one_shot_monitor_tasks[deployment_id] = asyncio.create_task(
                self._monitor_one_shot(deployment_id),
                name=f"strategy-spec-one-shot-monitor-{deployment_id}",
            )

    async def _monitor_one_shot(self, deployment_id: int) -> None:
        from .deployment_events import wait_for_deployment_change
        changes = getattr(self.repository, "signals", None) or self._deployment_changes
        cursor = await changes.open()
        observed_position = False
        try:
            while True:
                deployment = await self.repository.get_deployment(deployment_id)
                if deployment is None:
                    return
                state = str(deployment.get("one_shot_state") or "")
                status = str(deployment.get("status") or "")
                if state in {"COMPLETED", "CANCELLED", "START_FAILED", "ENTRY_TIMEOUT", "FAILED"}:
                    return
                if status == "error":
                    await self.repository.update_one_shot_state(
                        deployment_id, "FAILED", completion_reason="RUNTIME_ERROR"
                    )
                    return
                groups = await self.repository.list_position_groups(
                    deployment_id=deployment_id, limit=200
                )
                quantities = [
                    abs(float(group.get("net_quantity") or 0)) for group in groups
                ]
                has_position = any(quantity > 0 for quantity in quantities)
                observed_position = observed_position or state in {"IN_POSITION", "COMPLETING"}
                if has_position and not observed_position:
                    observed_position = True
                    await self.repository.update_one_shot_state(deployment_id, "IN_POSITION")
                if observed_position and groups and not has_position:
                    await self.repository.update_one_shot_state(deployment_id, "COMPLETING")
                    await self.stop_deployment(deployment_id)
                    await self.repository.update_one_shot_state(
                        deployment_id, "COMPLETED", completion_reason="NORMAL_EXIT"
                    )
                    return
                assigned_at = self._parse_datetime(deployment.get("assigned_at"))
                runtime_override = dict(deployment.get("runtime_override") or {})
                timeout_seconds = max(
                    30, int(runtime_override.get("_oneShotEntryTimeoutSeconds") or 300)
                )
                if (
                    not observed_position
                    and assigned_at is not None
                    and (datetime.now(timezone.utc) - assigned_at).total_seconds() >= timeout_seconds
                ):
                    await self.stop_deployment(deployment_id)
                    await self.repository.update_one_shot_state(
                        deployment_id, "ENTRY_TIMEOUT", completion_reason="ENTRY_TIMEOUT"
                    )
                    return
                deadline = (assigned_at + timedelta(seconds=timeout_seconds)
                            if not observed_position and assigned_at is not None else None)
                await wait_for_deployment_change(cursor, deployment_id, deadline=deadline)
        finally:
            current = self._one_shot_monitor_tasks.get(deployment_id)
            if current is asyncio.current_task():
                self._one_shot_monitor_tasks.pop(deployment_id, None)

    async def create_deployment_from_screener_event(
        self,
        request: StrategySpecScreenerDeploymentRequest,
        *,
        idempotency_key: str,
    ) -> StrategySpecScreenerDeploymentResponse:
        """Create a draft Paper deployment without ever starting trading."""

        if not idempotency_key.strip():
            raise ValueError("screener_deployment_idempotency_key_required")
        package = await self.repository.get_package(request.package_id)
        if package is None:
            raise KeyError("package not found")
        if str(package.get("lifecycle_status") or "").lower() != "published":
            raise ValueError("screener_deployment_package_not_published")
        version = await self.repository.get_version(request.version_id)
        if version is None or int(version["package_id"]) != request.package_id:
            raise ValueError("version does not belong to package")
        if str(version.get("state") or "").lower() != "published":
            raise ValueError("screener_deployment_version_not_published")

        async with self._screener_deployment_lock:
            existing = await self.repository.find_screener_event_deployment(
                event_id=request.event_id,
                version_id=request.version_id,
            )
            if existing is not None:
                return StrategySpecScreenerDeploymentResponse(
                    deployment=StrategySpecDeploymentSummary.model_validate(existing),
                    deduplicated=True,
                )

            active = await self.repository.active_screener_deployments(
                screener_id=request.screener_id
            )
            if len(active) >= request.max_active_deployments:
                raise ValueError("screener_deployment_max_active_reached")
            duplicate_symbol = (
                await self.repository.active_screener_origin_deployments_for_symbol(
                    symbol=request.symbol,
                )
            )
            if duplicate_symbol:
                raise ValueError("screener_deployment_symbol_already_active")
            latest = await self.repository.latest_screener_symbol_deployment(
                screener_id=request.screener_id,
                symbol=request.symbol,
            )
            if latest is not None and request.per_symbol_cooldown_seconds:
                created_at = self._parse_datetime(latest.get("created_at"))
                if (
                    created_at is not None
                    and (datetime.now(timezone.utc) - created_at).total_seconds()
                    < request.per_symbol_cooldown_seconds
                ):
                    raise ValueError("screener_deployment_symbol_cooldown_active")

            source = {
                "source": "screener",
                "eventId": request.event_id,
                "screenerId": request.screener_id,
                "definitionRevision": request.definition_revision,
                "actor": request.actor,
                "mode": request.mode,
                "idempotencyKey": idempotency_key,
                "deploymentTemplateId": request.deployment_template_id,
                "paperOnly": True,
            }
            deployment = await self.create_deployment(
                StrategySpecDeploymentCreateRequest(
                    packageId=request.package_id,
                    versionId=request.version_id,
                    runtimeProfileKey=request.runtime_profile_key,
                    symbolOverride=request.symbol,
                    runtimeOverride={"_screenerSource": source},
                )
            )
            await self.repository.record_event(
                package_id=request.package_id,
                version_id=request.version_id,
                deployment_id=deployment.deployment_id,
                event_scope="deploy",
                event_type="deployment",
                event_name="strategy_spec.deployment.created_from_screener",
                trace_type="screener_event",
                trace_id=request.event_id,
                severity="info",
                payload={
                    "deploymentId": deployment.deployment_id,
                    "eventId": request.event_id,
                    "screenerId": request.screener_id,
                    "actor": request.actor,
                    "source": "screener",
                    "started": False,
                },
            )
            return StrategySpecScreenerDeploymentResponse(deployment=deployment)

    async def list_deployments(self) -> StrategySpecDeploymentListResponse:
        list_summaries = getattr(self.repository, "list_deployment_summaries", None)
        rows = await (
            list_summaries()
            if list_summaries is not None
            else self.repository.list_deployments()
        )
        return StrategySpecDeploymentListResponse(
            items=[StrategySpecDeploymentListItem.model_validate(row) for row in rows]
        )

    async def get_deployment(self, deployment_id: int) -> StrategySpecDeploymentSummary | None:
        row = await self.repository.get_deployment(deployment_id)
        if row is not None and str(row["status"]) == "running":
            try:
                row = await self._ensure_runtime_projection(row, project_events=False)
            except ValidationError:
                # The summary remains readable while the stored version needs
                # correction. Detail and Risk/EE endpoints expose the issues.
                pass
        return None if row is None else StrategySpecDeploymentSummary.model_validate(row)

    async def delete_deployment(self, deployment_id: int) -> None:
        current = await self.repository.get_deployment(deployment_id)
        if current is not None and str(current.get("status") or "").lower() in {"running", "starting"}:
            # Release runtime tasks, market subscriptions and Risk/EE before
            # removing the record that identifies their owner.
            await self.stop_deployment(deployment_id)
        deleted = await self.repository.delete_deployment(deployment_id)
        if not deleted:
            raise KeyError("deployment not found")
        if current is not None:
            await self._sync_history_cache_targets(current, clear=True)
        await self._publish_catalog_change(deploymentId=deployment_id, deleted=True)

    async def update_deployment(
        self,
        deployment_id: int,
        request: StrategySpecDeploymentUpdateRequest,
        *,
        _ml_activation_event_name: str = "ml.deployment.version.switched",
        _ml_activation_event_severity: str = "info",
        _run_lock_held: bool = False,
    ) -> StrategySpecDeploymentSummary:
        if _run_lock_held:
            # The optimizer already has authorization for this exact apply or rollback.
            return await self._update_deployment_locked(
                deployment_id, request, _ml_activation_event_name, _ml_activation_event_severity,
                pause_entries_on_cutover=False,
            )
        async with self._deployment_run_locks.setdefault(deployment_id, asyncio.Lock()):
            return await self._update_deployment_locked(
                deployment_id, request, _ml_activation_event_name, _ml_activation_event_severity,
                pause_entries_on_cutover=True,
            )

    async def _update_deployment_locked(
        self,
        deployment_id: int,
        request: StrategySpecDeploymentUpdateRequest,
        _ml_activation_event_name: str,
        _ml_activation_event_severity: str,
        *,
        pause_entries_on_cutover: bool,
    ) -> StrategySpecDeploymentSummary:
        current = await self.repository.get_deployment(deployment_id)
        if current is None:
            raise KeyError("deployment not found")
        is_ml_package = (
            str(current.get("package_type") or "").strip().upper()
            == "ML_STRATEGY_PACKAGE"
        )
        if (request.expected_deployment_version is not None
                and request.expected_deployment_version != int(current["deployment_version"])):
            raise ValueError("ml_strategy_deployment_revision_conflict" if is_ml_package else "strategy_deployment_revision_conflict")
        if is_ml_package and request.runtime_override is not None:
            raise ValueError("ml_strategy_runtime_override_forbidden")
        runtime_profile_key = (
            request.runtime_profile_key.strip()
            if request.runtime_profile_key is not None
            else str(current["runtime_profile_key"])
        )
        if not runtime_profile_key:
            raise ValueError("runtimeProfileKey is required")
        version_id = (
            request.version_id if request.version_id is not None else int(current["version_id"])
        )
        version_changed = version_id != int(current["version_id"])
        if version_changed and str(current.get("status") or "").lower() == "starting":
            raise ValueError("strategy_deployment_revision_conflict")
        if (
            is_ml_package
            and version_id != int(current["version_id"])
            and str(current.get("status") or "").lower() == "running"
        ):
            raise ValueError("ml_strategy_version_change_requires_stopped_deployment")
        if (
            is_ml_package
            and version_id != int(current["version_id"])
            and request.expected_deployment_version != int(current["deployment_version"])
        ):
            raise ValueError("ml_strategy_deployment_revision_conflict")
        version = await self.repository.get_version(version_id)
        if version is None or int(version["package_id"]) != int(current["package_id"]):
            raise ValueError("version does not belong to package")
        symbol_override = (
            request.symbol_override.strip() or None
            if request.symbol_override is not None
            else current.get("symbol_override")
        )
        runtime_override = (
            self._normalize_runtime_override(request.runtime_override)
            if request.runtime_override is not None
            else self._normalize_runtime_override(current.get("runtime_override"))
        )
        # User overrides belong to the deployment, not the installed version.
        # Preserve them when switching to the replacement Studio version.
        bundle = await self._get_version_bundle_or_raise(version_id)
        target_hash = bundle.release_metadata.spec_hash
        if ((request.expected_spec_hash is not None and request.expected_spec_hash != target_hash)
                or (version_changed and version.get("spec_hash") not in (None, target_hash))):
            raise ValueError("strategy_deployment_target_hash_conflict")
        self._require_trading_execution_capabilities(bundle)
        if version_changed and not await self.repository.deployment_is_flat_for_version_switch(deployment_id):
            raise ValueError("strategy_deployment_version_has_unsettled_execution")
        ml_runtime = self._require_verified_ml_runtime_spec(bundle) if is_ml_package else None
        if ml_runtime is not None:
            runtime_override = self._ml_runtime_override(ml_runtime)
        agent_provider_validation = await self._require_agent_provider_ready(
            bundle,
            {
                **dict(current),
                "symbol_override": symbol_override,
                "runtime_override": runtime_override,
            },
        )
        ml_activation: dict[str, Any] = {}
        if ml_runtime is not None:
            current_validation = dict(current.get("deployment_validation") or {})
            existing_activation = dict(current_validation.get("mlActivation") or {})
            if version_id != int(current["version_id"]):
                current_bundle = await self._get_version_bundle_or_raise(
                    int(current["version_id"])
                )
                current_ml_runtime = self._require_verified_ml_runtime_spec(current_bundle)
                current_release = current_ml_runtime.release_manifest
                target_release = ml_runtime.release_manifest
                if current_release is None or target_release is None:
                    raise MlStrategyPackageError("ml_strategy_release_manifest_missing")
                ml_activation = {
                    "activeVersionId": version_id,
                    "activePackageHash": target_release.strategy_package_hash,
                    "rollbackVersionId": int(current["version_id"]),
                    "rollbackPackageHash": current_release.strategy_package_hash,
                    "switchedAt": datetime.now(timezone.utc).isoformat(),
                }
            else:
                release = ml_runtime.release_manifest
                if release is None:
                    raise MlStrategyPackageError("ml_strategy_release_manifest_missing")
                ml_activation = existing_activation or {
                    "activeVersionId": version_id,
                    "activePackageHash": release.strategy_package_hash,
                    "rollbackVersionId": None,
                    "rollbackPackageHash": None,
                    "switchedAt": None,
                }
        # Strategy semantics belong to Studio. Replacing an installed version
        # must not run the local workflow validator as an additional save gate.
        workflow_validation = {
            "ok": True, "issues": [], "validationSource": "installed_spec", "localValidationPerformed": False
        }
        subscription_bindings = self._build_subscription_bindings(
            bundle,
            current,
            symbol_override=symbol_override,
        )
        runtime_state = self._build_runtime_state(
            bundle,
            deployment_id=int(current["deployment_id"]),
            run_id=current.get("run_id"),
            status=str(current["status"]),
            symbol_override=symbol_override,
            runtime_profile_key=runtime_profile_key,
            subscription_bindings=subscription_bindings,
            started_at=current.get("started_at"),
            last_heartbeat_at=current.get("last_heartbeat_at"),
            existing_state=current.get("runtime_state"),
        )
        runtime_state.pop(_RUNTIME_BLOCKING_ERROR_STATE_KEY, None)
        # Backoff belongs to the previous runtime attempt. A replacement SPEC
        # must get a fresh subscription check and bar-processing wakeup.
        runtime_state.pop(_SUBSCRIPTION_RECOVERY_STATE_KEY, None)
        runtime_state.pop("subscriptionsEnsuredAt", None)
        compatibility_snapshot = {
            "runtimeProfileKey": runtime_profile_key,
            "subscriptionBindingCount": len(subscription_bindings),
            "compatible": True,
        }
        deployment_validation = {
            **workflow_validation,
            "versionId": version_id,
            "specHash": bundle.release_metadata.spec_hash,
            "symbolOverride": symbol_override,
            "runtimeOverride": runtime_override,
            "subscriptionBindings": subscription_bindings,
            **(
                {"agentStrategy": True, "agentProvider": agent_provider_validation}
                if agent_provider_validation is not None
                else {}
            ),
            **(
                {
                    "mlRuntimeVerified": True,
                    "mlQuarantineStatus": "VERIFIED",
                    "mlStrategyPackageHash": (
                        ml_runtime.release_manifest.strategy_package_hash
                    ),
                    "mlDecisionContract": ml_runtime.decision_contract,
                    "mlResearchTrack": ml_runtime.research_track,
                    "mlActivation": ml_activation,
                }
                if ml_runtime is not None
                else {}
            ),
        }
        ml_version_changed = is_ml_package and version_changed
        if ml_version_changed:
            expected_deployment_version = request.expected_deployment_version
            if expected_deployment_version is None:
                raise ValueError("ml_strategy_deployment_revision_conflict")
            atomic_update = getattr(
                self.repository, "update_ml_deployment_with_event", None
            )
            if not callable(atomic_update):
                raise RuntimeError("ml_deployment_atomic_activation_repository_required")
            row = await atomic_update(
                deployment_id,
                package_id=int(current["package_id"]),
                version_id=version_id,
                run_id=current.get("run_id"),
                runtime_profile_key=runtime_profile_key,
                symbol_override=symbol_override,
                runtime_override=runtime_override,
                runtime_state=runtime_state,
                subscription_bindings=subscription_bindings,
                compatibility_snapshot=compatibility_snapshot,
                deployment_validation=deployment_validation,
                expected_deployment_version=expected_deployment_version,
                cutover_target_hash=target_hash,
                cutover_source_status=str(current["status"]),
                event_name=_ml_activation_event_name,
                event_type="ml_activation",
                event_severity=_ml_activation_event_severity,
                event_payload={
                    "deploymentId": deployment_id,
                    "previousVersionId": int(current["version_id"]),
                    "activeVersionId": version_id,
                    "rollbackVersionId": int(current["version_id"]),
                    "deploymentVersion": expected_deployment_version + 1,
                },
            )
        else:
            row = await self.repository.update_deployment(
                deployment_id,
                version_id=version_id,
                runtime_profile_key=runtime_profile_key,
                symbol_override=symbol_override,
                runtime_override=runtime_override,
                runtime_state=runtime_state,
                subscription_bindings=subscription_bindings,
                compatibility_snapshot=compatibility_snapshot,
                deployment_validation=deployment_validation,
                expected_deployment_version=(int(current["deployment_version"]) if version_changed
                                             else request.expected_deployment_version),
                cutover_target_hash=target_hash if version_changed else None,
                cutover_source_status=str(current["status"]) if version_changed else None,
                pause_entries_on_cutover=(version_changed and pause_entries_on_cutover
                                          and str(current["status"]).lower() == "running"),
            )
        if row is None:
            if version_changed and not await self.repository.deployment_is_flat_for_version_switch(deployment_id):
                raise ValueError("strategy_deployment_version_has_unsettled_execution")
            if request.expected_deployment_version is not None:
                raise ValueError("ml_strategy_deployment_revision_conflict" if is_ml_package else "strategy_deployment_revision_conflict")
            if version_changed:
                raise ValueError("ml_strategy_deployment_revision_conflict" if is_ml_package else "strategy_deployment_revision_conflict")
            raise KeyError("deployment not found")
        recovery_task = self._subscription_recovery_tasks.pop(deployment_id, None)
        if recovery_task is not None and not recovery_task.done():
            recovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await recovery_task
        for states in (
            self._subscription_recovery_states,
            self._subscription_recovery_queued_at,
            self._subscription_recovery_force_existing,
            self._subscription_recovery_subscription_ids,
            self._deployment_unprocessed_live_push_recovery_at,
        ):
            states.pop(deployment_id, None)
        await self._save_deployment_runtime_baseline_from_bundle(row, bundle)
        if not ml_version_changed:
            await self.repository.record_event(
                package_id=int(row["package_id"]),
                version_id=int(row["version_id"]),
                deployment_id=deployment_id,
                event_scope="deploy",
                event_type="deployment",
                event_name="strategy_spec.deployment.updated",
                trace_type="deployment",
                trace_id=f"deployment:{deployment_id}:updated",
                severity="info",
                payload={
                    "deploymentId": deployment_id,
                    "previousVersionId": int(current["version_id"]),
                    "versionId": version_id,
                    "specHash": target_hash,
                    "runtimeProfileKey": runtime_profile_key,
                    "symbolOverride": symbol_override,
                },
            )
        if str(row.get("status") or "") == "running":
            await self._sync_history_cache_targets(row, bundle)
            await self._register_risk_spec_runtime(deployment=row, bundle=bundle)
            # Registration replaces this deployment's previous Risk record by
            # deploymentId. A symbol-wide reload would re-read and validate
            # unrelated old bundles after this update has already been saved.
            self._queue_market_data_subscription_recovery(
                row, bypass_cooldown=True, force_existing=False
            )
            if self._market_data_client is not None:
                await self._signal_deployment_for_bar_wakeup(deployment_id)
        elif str(current.get("status") or "") == "running":
            await self._sync_history_cache_targets(row, clear=True)
        await self._publish_runtime_update(row, reason="deployment_updated")
        return StrategySpecDeploymentSummary.model_validate(row)

    async def rollback_ml_deployment(
        self,
        deployment_id: int,
        request: MlStrategyRollbackRequest,
    ) -> StrategySpecDeploymentSummary:
        current = await self.repository.get_deployment(deployment_id)
        if current is None:
            raise KeyError("deployment not found")
        if str(current.get("package_type") or "").strip().upper() != "ML_STRATEGY_PACKAGE":
            raise ValueError("deployment_is_not_ml_strategy_package")
        if str(current.get("status") or "").lower() == "running":
            raise ValueError("ml_strategy_rollback_requires_stopped_deployment")
        activation = dict(
            dict(current.get("deployment_validation") or {}).get("mlActivation") or {}
        )
        rollback_version_id = activation.get("rollbackVersionId")
        if not isinstance(rollback_version_id, int) or rollback_version_id <= 0:
            raise ValueError("ml_strategy_rollback_pointer_missing")
        if request.expected_deployment_version != int(current["deployment_version"]):
            raise ValueError("ml_strategy_deployment_revision_conflict")
        target = await self._get_version_bundle_or_raise(rollback_version_id)
        release = self._require_verified_ml_runtime_spec(target).release_manifest
        if release is None or release.strategy_package_hash != activation.get("rollbackPackageHash"):
            raise ValueError("ml_strategy_rollback_target_hash_conflict")
        updated = await self.update_deployment(
            deployment_id,
            StrategySpecDeploymentUpdateRequest(
                versionId=rollback_version_id,
                expectedDeploymentVersion=request.expected_deployment_version,
                expectedSpecHash=target.release_metadata.spec_hash,
            ),
            _ml_activation_event_name="ml.deployment.rollback.completed",
            _ml_activation_event_severity="warning",
        )
        return updated

    async def _save_deployment_runtime_baseline_from_bundle(
        self,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle,
    ) -> None:
        artifact = bundle.runtime_baseline
        if artifact is None:
            return
        baseline = artifact.baseline
        if not baseline:
            raise ValueError("runtime baseline artifact does not include baseline metrics")
        repository = self._runtime_evaluation_repository
        if repository is None:
            return
        deployment_id = int(deployment["deployment_id"])
        source_type = str(artifact.source_type or "workflow").strip() or "workflow"
        source_id = str(artifact.source_id or "").strip() or None
        await repository.save_baseline(
            {
                "baseline_id": f"workflow-{deployment_id}-{uuid.uuid4().hex[:12]}",
                "deployment_id": deployment_id,
                "package_id": str(deployment.get("package_id") or ""),
                "version_id": str(deployment.get("version_id") or ""),
                "workflow_id": artifact.workflow_id or bundle.normalized_spec.metadata.workflow_id,
                "backtest_run_id": source_id if source_type == "backtest" else None,
                "source_id": f"{source_type}:{source_id}" if source_id else source_type,
                "baseline": {
                    **dict(baseline),
                    "sourceType": source_type,
                    **({"sourceId": source_id} if source_id else {}),
                },
            }
        )

    @staticmethod
    def _runtime_rule_payload_from_spec(
        spec: StrategySpecDocument,
        *,
        universe: Mapping[str, Any] | None = None,
    ) -> StrategySpecRiskEESpecPayload:
        if spec.spec_layering_mode == "strategy_v3":
            projection = spec.strategy_v3_projection
            if not isinstance(projection, Mapping):
                raise ValueError("strategy_v3 StrategySpec is missing strategyV3Projection.")
            timeframe = _resolve_exit_primary_timeframe(spec, universe=universe)
            if not timeframe:
                raise ValueError(
                    "strategy_v3 StrategySpec requires a bars subscription timeframe "
                    "to compile exitLifecycle."
                )
            risk_payload = compile_strategy_v3_risk(
                normalize_persisted_strategy_v3_risk_overlay(
                    StrategySpecService._mapping_or_attr(
                        projection,
                        "riskOverlay",
                        "risk_overlay",
                    )
                    or {}
                )
            )
            risk_payload["riskSpecId"] = build_strategy_spec_identity(
                spec.metadata.workflow_id,
                "risk",
            )
            exit_engine = compile_strategy_v3_exit(
                StrategySpecService._mapping_or_attr(projection, "exitLifecycle", "exit_lifecycle") or {},
                timeframe=timeframe,
            )
            exit_engine.ee_spec_id = build_strategy_spec_identity(
                spec.metadata.workflow_id,
                "ee",
            )
            return StrategySpecRiskEESpecPayload(
                riskManagementSpec=risk_payload,
                exitEngineSpec=exit_engine.model_dump(
                    by_alias=True,
                    exclude_none=True,
                    mode="json",
                ),
            )
        if spec.exit_engine_spec is None:
            raise ValueError("Local strategy activation requires exitEngineSpec.")
        require_executable_exit_engine_spec(
            spec.exit_engine_spec,
            context="Local strategy activation",
        )
        return StrategySpecRiskEESpecPayload(
            riskManagementSpec=spec.risk_management_spec.model_dump(by_alias=True, exclude_none=True, mode="json"),
            exitEngineSpec=(
                spec.exit_engine_spec.model_dump(by_alias=True, exclude_none=True, mode="json")
                if spec.exit_engine_spec is not None
                else None
            ),
        )

    @staticmethod
    def _runtime_rule_overlay_from_runtime_override(
        runtime_override: Mapping[str, Any] | None,
    ) -> StrategySpecRiskEESpecPayload | None:
        candidate = (runtime_override or {}).get("riskEeOverlay")
        if not isinstance(candidate, Mapping):
            return None
        payload = StrategySpecRiskEESpecPayload.model_validate(
            {
                "riskManagementSpec": candidate.get("riskManagementSpec"),
                "exitEngineSpec": candidate.get("exitEngineSpec"),
            }
        )
        if not any(
            [
                payload.risk_management_spec,
                payload.exit_engine_spec,
            ]
        ):
            return None
        return payload

    @staticmethod
    def _merge_runtime_rule_payload(
        base: StrategySpecRiskEESpecPayload,
        overlay: StrategySpecRiskEESpecPayload | None,
    ) -> StrategySpecRiskEESpecPayload:
        if overlay is None:
            resolved = StrategySpecService._ensure_symbol_position_limit(base)
            if not isinstance(resolved.exit_engine_spec, Mapping):
                raise ValueError("Local strategy activation requires exitEngineSpec.")
            require_executable_exit_engine_spec(
                ExitEngineSpec.model_validate(resolved.exit_engine_spec),
                context="Local strategy activation",
            )
            return resolved
        merged = StrategySpecRiskEESpecPayload(
            riskManagementSpec=overlay.risk_management_spec or base.risk_management_spec,
            exitEngineSpec=overlay.exit_engine_spec if overlay.exit_engine_spec is not None else base.exit_engine_spec,
        )
        # Price/size editors serialize empty state arrays. They are not an
        # instruction to remove the source strategy's signal exits. An explicit
        # rule with enabled=false remains the supported way to disable one.
        if isinstance(base.exit_engine_spec, Mapping) and isinstance(merged.exit_engine_spec, Mapping):
            base_state = ((base.exit_engine_spec.get('strategyEESpec') or {}).get('layers') or {}).get('state') or []
            ee = dict(merged.exit_engine_spec)
            strategy_ee = dict(ee.get('strategyEESpec') or {})
            layers = dict(strategy_ee.get('layers') or {})
            state = list(layers.get('state') or [])
            explicit_ids = {r.get('ruleId') for r in state if isinstance(r, Mapping)}
            inherited = [dict(r) for r in base_state if isinstance(r, Mapping) and r.get('ruleId') not in explicit_ids]
            if inherited:
                layers['state'] = [*inherited, *state]
                strategy_ee['layers'] = layers
                ee['strategyEESpec'] = strategy_ee
                merged = merged.model_copy(update={'exit_engine_spec': ee})
        resolved = StrategySpecService._ensure_symbol_position_limit(merged)
        if not isinstance(resolved.exit_engine_spec, Mapping):
            raise ValueError("Local strategy activation requires exitEngineSpec.")
        require_executable_exit_engine_spec(
            ExitEngineSpec.model_validate(resolved.exit_engine_spec),
            context="Local strategy activation",
        )
        return resolved

    @staticmethod
    def _ensure_symbol_position_limit(
        payload: StrategySpecRiskEESpecPayload,
    ) -> StrategySpecRiskEESpecPayload:
        risk_payload = dict(payload.risk_management_spec or {})
        rules = risk_payload.get("rules")
        if not isinstance(rules, Mapping):
            return payload
        position_rules = rules.get("position")
        if not isinstance(position_rules, list):
            return payload
        has_symbol_limit = any(
            isinstance(rule, Mapping)
            and str(rule.get("type") or rule.get("ruleType") or "").strip() == "max_symbol_position"
            for rule in position_rules
        )
        if has_symbol_limit:
            return payload
        open_rule = next(
            (
                rule
                for rule in position_rules
                if isinstance(rule, Mapping)
                and str(rule.get("type") or rule.get("ruleType") or "").strip() == "max_open_positions"
            ),
            None,
        )
        if not isinstance(open_rule, Mapping) or open_rule.get("enabled") is False:
            return payload
        params = open_rule.get("params") if isinstance(open_rule.get("params"), Mapping) else {}
        max_open = params.get("maxOpenPositions")
        if max_open is None:
            return payload
        next_rules = dict(rules)
        next_rules["position"] = [
            *position_rules,
            {
                "ruleId": f"rule-{sum(len(items) for items in next_rules.values() if isinstance(items, list)) + 1}",
                "type": "max_symbol_position",
                "enabled": True,
                "params": {"maxSymbolPosition": max_open},
            },
        ]
        risk_payload["rules"] = next_rules
        return StrategySpecRiskEESpecPayload(
            riskManagementSpec=risk_payload,
            exitEngineSpec=payload.exit_engine_spec,
        )

    @staticmethod
    def _spec_with_runtime_rule_payload(
        spec: StrategySpecDocument,
        payload: StrategySpecRiskEESpecPayload,
    ) -> StrategySpecDocument:
        data = spec.model_dump(by_alias=True, exclude_none=True, mode="json")
        if payload.risk_management_spec is not None:
            data["riskManagementSpec"] = payload.risk_management_spec
        if payload.exit_engine_spec is not None:
            data["exitEngineSpec"] = payload.exit_engine_spec
        normalized = StrategySpecDocument.model_validate(data)
        normalized.spec_hash = compute_strategy_spec_hash(normalized)
        return normalized

    @staticmethod
    def _apply_symbol_override_to_runtime_rules(
        payload: StrategySpecRiskEESpecPayload,
        symbol_override: str | None,
    ) -> StrategySpecRiskEESpecPayload:
        symbol = str(symbol_override or "").strip().upper()
        if not symbol:
            return payload
        risk_payload = dict(payload.risk_management_spec or {})
        risk_target = dict(risk_payload.get("target") or {})
        risk_target["symbols"] = [symbol]
        risk_payload["target"] = risk_target
        ee_payload = (
            dict(payload.exit_engine_spec or {}) if payload.exit_engine_spec is not None else None
        )
        if ee_payload is not None and isinstance(ee_payload.get("strategyEESpec"), Mapping):
            strategy_ee = dict(ee_payload["strategyEESpec"])
            ee_target = dict(strategy_ee.get("target") or {})
            ee_target["symbols"] = [symbol]
            strategy_ee["target"] = ee_target
            ee_payload["strategyEESpec"] = strategy_ee
        return StrategySpecRiskEESpecPayload(
            riskManagementSpec=risk_payload or payload.risk_management_spec,
            exitEngineSpec=ee_payload,
        )

    @classmethod
    def _apply_screener_quantity_to_runtime_rules(
        cls,
        payload: StrategySpecRiskEESpecPayload,
        runtime_override: Mapping[str, Any] | None,
    ) -> StrategySpecRiskEESpecPayload:
        """Make the explicit Screener order size the matching risk ceiling.

        A Screener deployment is created from a user-selected candidate and its
        quantity is an execution input, not a sizing hint.  Letting inherited
        package limits remain below that value produces a deployment that can
        start but can never place its configured order.  Only the two quantity
        ceilings are changed; rule selection and every other risk parameter
        remain inherited from the package/overlay.
        """
        normalized_override = cls._normalize_runtime_override(runtime_override)
        if not cls._is_screener_deployment(normalized_override):
            return payload
        quantity = cls._coerce_non_negative_float(normalized_override.get("quantity"))
        if quantity is None or quantity <= 0:
            return payload

        risk_payload = dict(payload.risk_management_spec or {})
        rules = risk_payload.get("rules")
        if not isinstance(rules, Mapping):
            return payload
        next_rules = dict(rules)

        def replace_limit(
            section: str,
            rule_type: str,
            parameter: str,
        ) -> None:
            section_rules = next_rules.get(section)
            if not isinstance(section_rules, list):
                return
            next_section: list[Any] = []
            for rule in section_rules:
                if not isinstance(rule, Mapping) or str(
                    rule.get("type") or rule.get("ruleType") or ""
                ).strip() != rule_type:
                    next_section.append(rule)
                    continue
                next_rule = dict(rule)
                params = dict(next_rule.get("params") or {})
                params[parameter] = quantity
                next_rule["params"] = params
                next_section.append(next_rule)
            next_rules[section] = next_section

        replace_limit("order", "max_order_quantity", "maxQuantity")
        replace_limit("position", "max_symbol_position", "maxSymbolPosition")
        risk_payload["rules"] = next_rules
        return StrategySpecRiskEESpecPayload(
            riskManagementSpec=risk_payload,
            exitEngineSpec=payload.exit_engine_spec,
        )

    def _effective_spec_for_deployment(
        self,
        bundle: StrategyPackageBundle,
        deployment: Mapping[str, Any],
    ) -> StrategySpecDocument:
        base = self._runtime_rule_payload_from_spec(
            bundle.normalized_spec, universe=bundle.manifest.universe_spec
        )
        overlay = self._runtime_rule_overlay_from_runtime_override(deployment.get("runtime_override"))
        effective = self._merge_runtime_rule_payload(base, overlay)
        crypto_market = getattr(bundle.normalized_spec, "crypto_market", None)
        if crypto_market is not None:
            override = self._normalize_runtime_override(deployment.get("runtime_override"))
            if override.get("quantity") is not None:
                raise ValueError("crypto_strategy_quantity_override_forbidden")
            symbol = self._resolve_deployment_symbol(bundle, self._string_or_none(deployment.get("symbol_override")))
            effective = self._apply_symbol_override_to_runtime_rules(effective, symbol)
            return self._spec_with_runtime_rule_payload(bundle.normalized_spec, effective)
        effective = self._apply_screener_quantity_to_runtime_rules(
            effective,
            deployment.get("runtime_override"),
        )
        symbol_override = self._string_or_none(deployment.get("symbol_override"))
        if symbol_override:
            effective = self._apply_symbol_override_to_runtime_rules(
                effective,
                symbol_override,
            )
        else:
            # A fixed-symbol deployment may inherit its tradable symbol from
            # dataSubscriptionSpec instead of persisting a symbolOverride.
            # Keep an explicit EE target authoritative, but do not let an
            # otherwise executable EE disappear from Risk's symbol snapshot
            # merely because the deployment used that inherited symbol path.
            preliminary_spec = self._spec_with_runtime_rule_payload(
                bundle.normalized_spec,
                effective,
            )
            if not self._risk_runtime_target_symbols(preliminary_spec):
                effective = self._apply_symbol_override_to_runtime_rules(
                    effective,
                    self._resolve_deployment_symbol(bundle, None),
                )
        return self._spec_with_runtime_rule_payload(bundle.normalized_spec, effective)

    @staticmethod
    def _has_strategy_spec_document(bundle: Any) -> bool:
        spec = getattr(bundle, "normalized_spec", None)
        return isinstance(spec, StrategySpecDocument)

    def _risk_runtime_registration_payload(
        self,
        *,
        deployment: Mapping[str, Any],
        spec: StrategySpecDocument,
        status: str,
    ) -> dict[str, Any]:
        spec_hash = compute_strategy_spec_hash(spec)
        symbols = self._risk_runtime_target_symbols(spec)
        symbol = symbols[0] if len(symbols) == 1 else None
        return {
            "workflowId": spec.metadata.workflow_id,
            "strategyId": str(deployment.get("package_key") or ""),
            "specHash": spec_hash,
            "riskManagementSpec": spec.risk_management_spec.model_dump(
                by_alias=True,
                exclude_none=True,
                mode="json",
            ),
            "exitEngineSpec": (
                spec.exit_engine_spec.model_dump(by_alias=True, exclude_none=True, mode="json")
                if spec.exit_engine_spec is not None
                else None
            ),
            "activatedAt": datetime.now(timezone.utc).isoformat(),
            "sourcePackageKey": str(deployment.get("package_key") or ""),
            "status": status,
            "metadata": {
                "deploymentId": int(deployment.get("deployment_id") or 0),
                "packageId": int(deployment.get("package_id") or 0),
                "versionId": int(deployment.get("version_id") or 0),
                "runId": deployment.get("run_id"),
                "symbolOverride": deployment.get("symbol_override"),
                "symbol": symbol,
                "symbols": list(symbols),
                "runtimeKind": "ml" if self._runtime_uses_ml_authority(deployment, spec) else "non_ml",
                "exitMarketSessions": self._risk_runtime_exit_sessions(spec, deployment),
                **self._risk_runtime_session_metadata(spec, deployment=deployment),
            },
        }

    @staticmethod
    def _risk_runtime_exit_sessions(
        spec: StrategySpecDocument, deployment: Mapping[str, Any],
    ) -> dict[str, str]:
        """Carry the effective subscription session into protective exits.

        Match deployment subscription handling: unspecified barUseRth means
        ETH. Entry time-window gates do not disable protection of an open lot.
        Conflicting subscriptions never implicitly authorize extended hours.
        """
        sessions: dict[str, set[str]] = {}
        bindings = [row for row in deployment.get("subscription_bindings") or []
                    if isinstance(row, Mapping)]
        for subscription in spec.data_subscription_spec.subscriptions:
            if subscription.stream not in {"bars", "ticker", "latest_price"}:
                continue
            symbol = str(deployment.get("symbol_override") or subscription.symbol).strip().upper()
            stream = "latest_price" if subscription.stream == "ticker" else subscription.stream
            matching = [row for row in bindings
                        if str(row.get("symbol") or "").strip().upper() == symbol
                        and row.get("stream") == stream
                        and (stream != "bars" or row.get("timeframe") == subscription.timeframe)]
            for binding in matching or [{}]:
                metadata = {**subscription.metadata, **dict(binding.get("metadata") or {})}
                selected = metadata.get("session")
                use_rth = binding.get("barUseRth", binding.get("bar_use_rth",
                    metadata.get("barUseRth", metadata.get("bar_use_rth"))))
                if use_rth is not None:
                    if isinstance(use_rth, str):
                        use_rth = use_rth.strip().lower() in {"1", "true", "yes", "on"}
                    selected = "RTH" if use_rth else "ETH"
                elif selected not in {"RTH", "ETH"}:
                    selected = "ETH"
                sessions.setdefault(symbol, set()).add(selected)
        return {symbol: next(iter(values)) if len(values) == 1 else "CONFLICT"
                for symbol, values in sessions.items()}

    @staticmethod
    def _risk_runtime_session_metadata(
        spec: StrategySpecDocument, *, deployment: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve the no-overnight close independently of indicator sessions.

        Authored/subscription windows are not proof of exchange hours. Live
        Risk resolves these identities against the active broker before entry.
        Persisted deployment bindings carry qualification and symbol overrides;
        immutable imported spec metadata alone is not the effective contract.
        """
        from ati_shared_sdk.common.session_risk import no_overnight_rule_params

        params = no_overnight_rule_params(spec.risk_management_spec)
        if params is None:
            return {}
        if params.get('fixedSession') is not None:
            return {'sessionCalendarStatus': 'fixed_clock', 'sessionCalendarSources': [],
                    'fixedSession': dict(params['fixedSession'])}
        deployment = deployment or {}
        calendar_session = (deployment.get('runtime_override') or {}).get('noOvernightMarketSession')
        if calendar_session is not None and calendar_session not in {'RTH', 'ETH'}:
            raise ValueError('noOvernightMarketSession must be RTH or ETH')
        # A RTH bar feed is an indicator/data preference, not permission to
        # exclude premarket or the overnight part of a futures trading day.
        # Use the qualified contract's complete native trading hours by
        # default. Only an explicit risk-calendar override may select RTH.
        calendar_session = calendar_session or 'ETH'
        bindings = [row for row in deployment.get("subscription_bindings") or [] if isinstance(row, Mapping)]
        sources: list[dict[str, Any]] = []
        for subscription in spec.data_subscription_spec.subscriptions:
            if subscription.stream not in {"bars", "ticker", "latest_price"}:
                continue
            symbol = str(deployment.get("symbol_override") or subscription.symbol).strip().upper()
            stream = "latest_price" if subscription.stream == "ticker" else subscription.stream
            matching = [row for row in bindings
                        if str(row.get("symbol") or "").strip().upper() == symbol
                        and row.get("stream") == stream
                        and (stream != "bars" or row.get("timeframe") == subscription.timeframe)]
            # Multiple matched bindings are preserved; the provider rejects
            # conflicting selected sessions/qualified contracts instead of
            # choosing the first one.
            if not matching and symbol != subscription.symbol.strip().upper():
                # Imported identities belong to the original symbol; wait for
                # qualification of the overridden runtime binding.
                continue
            for binding in matching or [{}]:
                binding_metadata = binding.get("metadata")
                metadata = {**subscription.metadata,
                            **(dict(binding_metadata) if isinstance(binding_metadata, Mapping) else {})}
                identity = binding.get("contractIdentity") or metadata.get("contractIdentity")
                if not isinstance(identity, Mapping):
                    continue
                identity_symbols = {str(identity.get(key) or "").strip().upper() for key in ("symbol", "localSymbol")}
                identity_symbols.discard("")
                if identity_symbols and symbol not in identity_symbols:
                    continue
                sources.append({"subscriptionId": binding.get("subscriptionId") or subscription.subscription_id,
                                "symbol": symbol, "session": calendar_session,
                                "contractIdentity": dict(identity)})
        return {"sessionCalendarStatus": "broker_required" if sources else "missing",
                "sessionCalendarSources": sources}

    @staticmethod
    def _risk_runtime_target_symbols(spec: StrategySpecDocument) -> tuple[str, ...]:
        """Return effective EE, Risk or subscription target symbols from the SPEC.

        Deployment-level symbol overrides are already applied by
        ``_effective_spec_for_deployment``.  Keeping this extraction here makes
        Strategy Spec, rather than Risk, the authority for target resolution.
        """

        exit_engine_spec = spec.exit_engine_spec
        strategy_ee_spec = (
            exit_engine_spec.strategy_ee_spec if exit_engine_spec is not None else None
        )
        target = strategy_ee_spec.target if strategy_ee_spec is not None else {}
        raw_symbols = target.get("symbols") if isinstance(target, Mapping) else None
        if not raw_symbols:
            risk_target = spec.risk_management_spec.target
            raw_symbols = risk_target.get("symbols") if isinstance(risk_target, Mapping) else None
        if not raw_symbols:
            raw_symbols = [item.symbol for item in spec.data_subscription_spec.subscriptions
                           if item.stream in {"bars", "ticker", "latest_price"}]
        if isinstance(raw_symbols, str):
            raw_symbols = [raw_symbols]
        if not isinstance(raw_symbols, Sequence):
            return tuple()
        return tuple(dict.fromkeys(
            symbol for value in raw_symbols
            if (symbol := str(value or "").strip().upper())
        ))

    @staticmethod
    def _risk_snapshot_may_target_symbol(
        bundle: StrategyPackageBundle, deployment: Mapping[str, Any], symbol: str,
    ) -> bool:
        """Exclude only provably unrelated deployments before compiling their EE.

        This is a conservative superset, not an alternative runtime resolver.
        Unknown/malformed targets retain the existing fail-closed compilation;
        the effective SPEC is still the final authority for included records.
        """
        candidates: set[str] = set()

        def collect(raw: Any) -> bool:
            if raw is None:
                return True
            values = [raw] if isinstance(raw, str) else raw
            if not isinstance(values, (list, tuple)):
                return False
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    return False
                normalized = value.strip().upper()
                if any(char in normalized for char in "*?[]{}"):
                    return False
                candidates.add(normalized)
            return True

        def target(raw: Any) -> bool:
            if raw is None:
                return True
            # Unknown target selectors must not be treated as a disjoint set.
            return (isinstance(raw, Mapping) and not set(raw) - {"symbols"}
                    and collect(raw.get("symbols")))

        spec = bundle.normalized_spec
        universe = bundle.manifest.universe_spec
        override = deployment.get("runtime_override")
        if override is not None and not isinstance(override, Mapping):
            return True
        overlay = (override or {}).get("riskEeOverlay")
        if overlay is not None and not isinstance(overlay, Mapping):
            return True
        if not collect(deployment.get("symbol_override") or None):
            return True
        if not isinstance(universe, Mapping) or not collect(universe.get("symbols")):
            return True
        # Include every subscription: even a non-bars source can provide the
        # fallback deployment symbol, and source order must not select a clock.
        if any(not collect(item.symbol) for item in spec.data_subscription_spec.subscriptions):
            return True
        payloads = [
            (spec.risk_management_spec.model_dump(by_alias=True), "risk"),
            (spec.exit_engine_spec.model_dump(by_alias=True) if spec.exit_engine_spec else None, "ee"),
            ((overlay or {}).get("riskManagementSpec"), "risk"),
            ((overlay or {}).get("exitEngineSpec"), "ee"),
        ]
        for payload, kind in payloads:
            if payload is None:
                continue
            if not isinstance(payload, Mapping):
                return True
            if kind == "ee":
                payload = payload.get("strategyEESpec")
                if payload is None:
                    continue
                if not isinstance(payload, Mapping):
                    return True
            if not target(payload.get("target")):
                return True
        return not candidates or symbol in candidates

    async def _risk_snapshot_bundle_read(self, deployment: Mapping[str, Any]) -> StrategyPackageBundle | None:
        version_id = self._coerce_int(deployment.get("version_id"))
        if version_id is None:
            return None
        async with self._risk_snapshot_bundle_slots:
            return await self._get_version_bundle_or_raise(version_id)

    async def _risk_snapshot_bundle_batches(self):
        deployments = [
            deployment for deployment in await self.repository.list_deployments()
            if str(deployment.get("status") or "").strip().lower() == "running"
        ]
        # Only the independent read-only version loads overlap. A small window
        # bounds per-request work; gather drains cancellation before returning.
        # Consume results in the original order, including the first error.
        for offset in range(0, len(deployments), 4):
            window = deployments[offset:offset + 4]
            bundles = await asyncio.gather(
                *(self._risk_snapshot_bundle_read(deployment) for deployment in window),
                return_exceptions=True,
            )
            for deployment, bundle in zip(window, bundles):
                yield deployment, bundle

    async def active_risk_runtime_records_for_symbol(
        self, symbol: str, *, unavailable_deployments: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Build the authoritative active Risk/EE runtime snapshot for ``symbol``.

        This intentionally derives targets from each deployment's *effective*
        SPEC, including its runtime overlay and symbol override.  It does not
        rely on previously pushed Risk registrations, which are process-local
        and disappear whenever Risk restarts.
        """

        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            return []
        records: list[dict[str, Any]] = []
        async for deployment, bundle in self._risk_snapshot_bundle_batches():
            try:
                # Risk/EE configuration is authoritative in the persisted
                # deployment and SPEC. Reading it must not rebuild or write the
                # runtime projection on every position evaluation.
                projected = dict(deployment)
                if isinstance(bundle, BaseException):
                    raise bundle
                if bundle is None:
                    continue
                if not self._risk_snapshot_may_target_symbol(bundle, projected, normalized_symbol):
                    continue
                effective_spec = self._effective_spec_for_deployment(bundle, projected)
            except (ValueError, ValidationError):
                if unavailable_deployments is not None:
                    # Native lot owners are resolved independently. An invalid
                    # owner must stay unavailable without suppressing another
                    # owner's valid protection on the same broker position.
                    unavailable_deployments.append({
                        "deploymentId": deployment.get("deployment_id"),
                        "versionId": deployment.get("version_id"),
                        "code": "risk_ee_spec_invalid",
                    })
                    continue
                LOGGER.exception(
                    "Risk/EE snapshot for %s failed at deployment %s (version %s)",
                    normalized_symbol,
                    deployment.get("deployment_id"),
                    deployment.get("version_id"),
                )
                raise
            if normalized_symbol not in self._risk_runtime_target_symbols(effective_spec):
                continue
            projected = await self._qualified_risk_calendar_deployment(bundle, projected, effective_spec)
            records.append(
                self._risk_runtime_registration_payload(
                    deployment=projected,
                    spec=effective_spec,
                    status="running",
                )
            )
        from .copilot_order_protection import active_records as copilot_order_records
        records.extend(await copilot_order_records(self, normalized_symbol))
        from .screener_execution_protection import active_records as screener_order_records
        records.extend(await screener_order_records(self, normalized_symbol))
        if unavailable_deployments and not records:
            # Never turn a failed snapshot into an authoritative empty one;
            # that could enable legacy asset protection for an unknown owner.
            raise ValueError("No valid Risk/EE records for the requested symbol")
        return records

    async def _qualified_risk_calendar_deployment(self, bundle, deployment, spec):
        """Qualify read-only calendar identities before registration, even pre-subscription."""
        from ati_shared_sdk.common.session_risk import no_overnight_rule_params
        params = no_overnight_rule_params(spec.risk_management_spec)
        if params is None or params.get('fixedSession') is not None:
            return dict(deployment)
        bindings = deployment.get('subscription_bindings') or self._build_subscription_bindings(bundle, deployment)
        qualified = []
        cache = getattr(self, '_risk_calendar_identity_cache', None)
        if cache is None:
            cache = self._risk_calendar_identity_cache = {}
        now = time_module.monotonic()
        for binding in bindings:
            key = json.dumps(binding, sort_keys=True, default=str)
            cached = cache.get(key)
            if cached and now - cached[0] < 60:
                enriched = dict(cached[1])
            else:
                enriched = await self._binding_with_adapter_contract_identity(binding)
                identity = enriched.get('contractIdentity') or {}
                if identity.get('contractId') or identity.get('conId'):
                    cache[key] = (now, enriched)
            qualified.append(enriched)
        return {**deployment, 'subscription_bindings': qualified}

    async def _register_risk_spec_runtime(
        self,
        *,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle,
        record_event: bool = True,
    ) -> None:
        effective_spec = self._effective_spec_for_deployment(bundle, deployment)
        deployment = await self._qualified_risk_calendar_deployment(bundle, deployment, effective_spec)
        payload = self._risk_runtime_registration_payload(
            deployment=deployment,
            spec=effective_spec,
            status=str(deployment.get("status") or "running"),
        )
        if self._risk_client is not None:
            await self._risk_client.register_spec_runtime(payload)
        if not record_event:
            return
        await self.repository.record_event(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]),
            run_id=deployment.get("run_id"),
            event_scope="runtime",
            event_type="risk",
            event_name="spec_runtime.registered",
            trace_type="risk_runtime",
            trace_id=f"risk-runtime:{deployment['deployment_id']}:{payload['specHash']}",
            severity="info",
            payload={
                "workflowId": payload["workflowId"],
                "strategyId": payload["strategyId"],
                "specHash": payload["specHash"],
                "symbolOverride": deployment.get("symbol_override"),
            },
        )

    async def _notify_risk_spec_runtime_reload(
        self,
        *,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle,
    ) -> None:
        """Tell Risk to replace its local Risk/EE view from Strategy SPEC."""

        effective_spec = self._effective_spec_for_deployment(bundle, deployment)
        target_symbols = self._risk_runtime_target_symbols(effective_spec)
        if not target_symbols:
            return
        if self._risk_client is None:
            raise RuntimeError("Risk client is unavailable for Strategy SPEC runtime reload")
        await self._risk_client.reload_spec_runtime(target_symbols)

    async def _unregister_risk_spec_runtime(
        self,
        *,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle,
    ) -> None:
        # Stop must work even when an old strategy can no longer be compiled.
        # Risk retains the exact registered hash and deployment identity.
        payload = {
            "workflowId": bundle.normalized_spec.metadata.workflow_id,
            "strategyId": str(deployment.get("package_key") or ""),
            "deploymentId": int(deployment['deployment_id']),
        }
        if self._risk_client is not None:
            await self._risk_client.unregister_spec_runtime(payload)
        await self.repository.record_event(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=int(deployment["deployment_id"]),
            run_id=deployment.get("run_id"),
            event_scope="runtime",
            event_type="risk",
            event_name="spec_runtime.unregistered",
            trace_type="risk_runtime",
            trace_id=f"risk-runtime:{deployment['deployment_id']}:stopped",
            severity="info",
            payload=payload,
        )

    @staticmethod
    def _mapping(value: Any) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    @classmethod
    def _mapping_list(cls, value: Any) -> list[Mapping[str, Any]]:
        return (
            [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []
        )

    @staticmethod
    def _number_or_none(value: Any) -> float | None:
        if value is None or value == "":
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) else None

    @classmethod
    def _runtime_rule_params(cls, spec: Mapping[str, Any], group: str, rule_type: str) -> Mapping[str, Any]:
        rules = cls._mapping(spec.get("rules"))
        for rule in cls._mapping_list(rules.get(group)):
            if rule.get("enabled") is False:
                continue
            if rule.get("type") == rule_type:
                return cls._mapping(rule.get("params"))
        return {}

    @classmethod
    def _ee_rule_params(cls, spec: Mapping[str, Any], layer: str, semantic: str) -> Mapping[str, Any]:
        strategy = cls._mapping(spec.get("strategyEESpec"))
        layers = cls._mapping(strategy.get("layers"))
        for rule in cls._mapping_list(layers.get(layer)):
            if rule.get("enabled") is False:
                continue
            params = cls._mapping(rule.get("params"))
            if resolve_ee_rule_semantic(rule.get("type"), params) == semantic:
                return params
        return {}

    @staticmethod
    def _runtime_rule_value(value: Any) -> str:
        if value is None or value == "":
            return "-"
        return str(value)

    @classmethod
    def _ee_trigger(cls, params: Mapping[str, Any], fallback_timeframe: Any = None) -> str:
        mode = str(params.get("triggerMode") or params.get("trigger_mode") or "realtime_price")
        if mode in {"realtime_price", "realtime", "real_time_price"}:
            return "real-time"
        timeframe = str(
            params.get("monitorTimeframe")
            or params.get("monitor_timeframe")
            or params.get("timeframe")
            or fallback_timeframe
            or "-"
        )
        return f"{mode} @ {timeframe}" if timeframe and timeframe != "-" else mode

    @classmethod
    def _hard_stop_summary(cls, *candidates: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
        params = next(
            (
                candidate
                for candidate in candidates
                if candidate.get("value") is not None
                or candidate.get("atrMultiplier") is not None
                or candidate.get("atrMultiple") is not None
            ),
            {},
        )
        mode = str(params.get("mode") or "").strip()
        unit = str(params.get("unit") or "").strip()
        if mode == "atr_multiple" or unit == "atr":
            return (
                f"{cls._runtime_rule_value(params.get('value') or params.get('atrMultiplier') or params.get('atrMultiple'))} ATR",
                params,
            )
        if mode == "percent" or unit in {"percent", "pct"}:
            ratio = cls._number_or_none(params.get('value') or params.get('percent') or params.get('pct'))
            return (
                f"{ratio * 100:g}%" if ratio is not None else "-",
                params,
            )
        if params.get("value") is not None:
            return (
                f"{cls._runtime_rule_value(params.get('value'))} {params.get('unit') or 'points'}",
                params,
            )
        return "-", params

    @classmethod
    def _summarize_risk_spec(cls, spec: Mapping[str, Any] | None) -> list[str]:
        current = cls._mapping(spec)
        daily_trade = cls._runtime_rule_params(current, "preEntry", "daily_trade_limit")
        order_quantity = cls._runtime_rule_params(current, "order", "max_order_quantity")
        symbol_position = cls._runtime_rule_params(current, "position", "max_symbol_position")
        risk_per_trade = cls._runtime_rule_params(current, "order", "max_risk_per_trade")
        daily_loss = cls._runtime_rule_params(current, "account", "daily_max_loss")
        lines = [
            f"schema {current.get('schemaVersion') or 'legacy'}",
            f"mode {current.get('mode') or 'unspecified'}",
            f"max order qty {cls._runtime_rule_value(order_quantity.get('maxQuantity'))}",
            f"max symbol position {cls._runtime_rule_value(symbol_position.get('maxSymbolPosition'))}",
            f"max trades/day {cls._runtime_rule_value(daily_trade.get('maxTradesPerDay'))}",
            f"max risk/trade {cls._runtime_rule_value(risk_per_trade.get('maxRiskPerTrade'))}",
            f"daily max loss {cls._runtime_rule_value(daily_loss.get('maxDailyLoss'))}",
        ]
        from ati_shared_sdk.common.session_risk import no_overnight_rule_params
        no_overnight = no_overnight_rule_params(current)
        if no_overnight is not None:
            clock = no_overnight.get('fixedSession')
            basis = (f"fixed window {clock['open']}–{clock['close']} {clock['timezone']}"
                     if clock else "contract trading close (including ETH by default)")
            lines.append(
                f"no overnight · {basis} · stop entries "
                f"{no_overnight['noEntryBeforeCloseMinutes']:g} min before close · flatten "
                f"{no_overnight['forceCloseBeforeCloseMinutes']:g} min before close"
            )
        return lines

    @classmethod
    def _summarize_ee_spec(cls, spec: Mapping[str, Any] | None) -> list[str]:
        current = cls._mapping(spec)
        strategy = cls._mapping(current.get("strategyEESpec"))
        runtime = cls._mapping(strategy.get("runtime"))
        reverse_summaries: list[str] = []
        for rule in cls._mapping_list(cls._mapping(strategy.get("layers")).get("state")):
            params = cls._mapping(rule.get("params"))
            if resolve_ee_rule_semantic(rule.get("type"), params) != "reverse_signal.reduce_then_close":
                continue
            enabled = current.get("enabled") is True and rule.get("enabled") is True
            reverse_summaries.append(
                f"reverse signal {'enabled' if enabled else 'disabled'} · "
                f"policy {cls._runtime_rule_value(params.get('policy'))} · "
                f"ownership {cls._runtime_rule_value(params.get('ownershipScope'))} · "
                f"{cls._ee_trigger(params, runtime.get('timeframe'))}"
            )
        fixed_stop = cls._ee_rule_params(current, "risk", "hard_stop.fixed_points")
        percent_stop = cls._ee_rule_params(current, "risk", "hard_stop.percent")
        atr_stop = cls._ee_rule_params(current, "risk", "hard_stop.atr_multiple")
        time_stop = cls._ee_rule_params(current, "risk", "time_stop.not_profitable")
        targets: list[str] = []
        for semantic, keys, unit in (
            ("take_profit.rr", ("rr",), "R"),
            ("take_profit.fixed_points", ("value",), "points"),
            ("take_profit.atr_multiple", ("value",), "ATR"),
            ("take_profit.percent", ("percent", "pct", "value"), "%"),
        ):
            params = cls._ee_rule_params(current, "profit", semantic)
            if not params:
                continue
            value = next((params[key] for key in keys if params.get(key) is not None), None)
            if unit == "%" and (ratio := cls._number_or_none(value)) is not None:
                distance = f"{ratio * 100:g}%"
            else:
                distance = f"{cls._runtime_rule_value(value)} {unit}"
            targets.append(f"take profit {distance} · {cls._ee_trigger(params, runtime.get('timeframe'))}")
        break_even = cls._ee_rule_params(current, "profit", "break_even.after_rr")
        trailing = cls._ee_rule_params(current, "profit", "trailing_stop.atr")
        hard_stop, hard_stop_params = cls._hard_stop_summary(fixed_stop, percent_stop, atr_stop)
        trailing_activation_text = (
            "active immediately"
            if trailing.get("activateAtRR") == 0
            else f"activate at {cls._runtime_rule_value(trailing.get('activateAtRR'))}R"
        )
        return [
            f"schema {current.get('schemaVersion') or 'missing'}",
            f"mode {current.get('mode') or 'unspecified'}",
            f"template {strategy.get('templateId') or '-'}",
            f"hard stop {hard_stop} · {cls._ee_trigger(hard_stop_params, runtime.get('timeframe'))}",
            *(targets or ["no fixed take profit target"]),
            *reverse_summaries,
            f"break even RR {cls._runtime_rule_value(break_even.get('activateAtRR'))} · {cls._ee_trigger(break_even, runtime.get('timeframe'))}",
            (
                f"trailing ATR {trailing_activation_text} · "
                f"SL {cls._runtime_rule_value(trailing.get('atrMultiple'))} ATR · TP ratio {cls._runtime_rule_value(trailing.get('riskRatio'))} · "
                f"update {cls._ee_trigger(trailing, runtime.get('timeframe'))}; stop real-time"
            ),
            f"time stop bars {cls._runtime_rule_value(time_stop.get('maxHoldingBars'))} · {cls._ee_trigger(time_stop, runtime.get('timeframe'))}",
        ]

    @classmethod
    def _runtime_rule_display(
        cls,
        effective: StrategySpecRiskEESpecPayload,
        source: str,
        validation: StrategySpecRiskEEValidationResponse,
    ) -> dict[str, StrategySpecRuntimeRuleDisplaySection]:
        source_status = "deployment overlay" if source == "deployment_overlay" else "base spec"
        return {
            "risk": StrategySpecRuntimeRuleDisplaySection(
                title="Risk",
                status=source_status,
                lines=cls._summarize_risk_spec(effective.risk_management_spec),
            ),
            "exitEngine": StrategySpecRuntimeRuleDisplaySection(
                title="Exit Engine",
                status="validated" if validation.ok else f"{len(validation.issues)} issues",
                lines=cls._summarize_ee_spec(effective.exit_engine_spec),
            ),
        }

    @classmethod
    def _runtime_rule_editable(cls, effective: StrategySpecRiskEESpecPayload) -> StrategySpecRiskEEEditablePayload:
        from .runtime_rule_thresholds import threshold_catalog
        risk = cls._mapping(effective.risk_management_spec)
        ee = cls._mapping(effective.exit_engine_spec)
        strategy_ee = cls._mapping(ee.get("strategyEESpec"))
        runtime = cls._mapping(strategy_ee.get("runtime"))
        fixed_stop = cls._ee_rule_params(ee, "risk", "hard_stop.fixed_points")
        atr_stop = cls._ee_rule_params(ee, "risk", "hard_stop.atr_multiple")
        hard_stop_value = fixed_stop.get("value") if fixed_stop else atr_stop.get("value")
        return StrategySpecRiskEEEditablePayload(
            thresholds=[{k: v for k, v in row.items() if k != "path"}
                        for row in threshold_catalog(dict(risk), dict(ee))],
            risk=StrategySpecRiskEditableFields(
                riskSpecId=cls._string_or_none(risk.get("riskSpecId")),
                mode=cls._string_or_none(risk.get("mode")),
                maxRiskPerTrade=cls._number_or_none(cls._runtime_rule_params(risk, "order", "max_risk_per_trade").get("maxRiskPerTrade")),
                dailyMaxLoss=cls._number_or_none(cls._runtime_rule_params(risk, "account", "daily_max_loss").get("maxDailyLoss")),
            ),
            ee=StrategySpecEEEditableFields(
                eeSpecId=cls._string_or_none(ee.get("eeSpecId")),
                timeframe=cls._string_or_none(runtime.get("timeframe")),
                hardStopValue=cls._number_or_none(hard_stop_value),
                takeProfitRR=cls._number_or_none(cls._ee_rule_params(ee, "profit", "take_profit.rr").get("rr")),
                breakEvenMonitorTimeframe=cls._string_or_none(cls._ee_rule_params(ee, "profit", "break_even.after_rr").get("monitorTimeframe")),
                trailingMonitorTimeframe=cls._string_or_none(cls._ee_rule_params(ee, "profit", "trailing_stop.atr").get("monitorTimeframe")),
            ),
        )

    @classmethod
    def _update_runtime_rule_params(
        cls,
        spec: Mapping[str, Any],
        group: str,
        rule_type: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        current = dict(spec)
        rules = dict(cls._mapping(current.get("rules")))
        next_group: list[Any] = []
        for rule in cls._mapping_list(rules.get(group)):
            if rule.get("type") == rule_type:
                next_group.append(
                    {
                        **dict(rule),
                        "params": {**dict(cls._mapping(rule.get("params"))), **dict(params)},
                    }
                )
            else:
                next_group.append(dict(rule))
        rules[group] = next_group
        current["rules"] = rules
        return current

    @classmethod
    def _update_ee_rule_params(
        cls,
        spec: Mapping[str, Any],
        layer: str,
        semantic: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        current = dict(spec)
        strategy = dict(cls._mapping(current.get("strategyEESpec")))
        layers = dict(cls._mapping(strategy.get("layers")))
        next_layer: list[Any] = []
        for rule in cls._mapping_list(layers.get(layer)):
            current_params = cls._mapping(rule.get("params"))
            if resolve_ee_rule_semantic(rule.get("type"), current_params) == semantic:
                next_layer.append(
                    {
                        **dict(rule),
                        "params": {
                            **dict(current_params),
                            **dict(params),
                        },
                    }
                )
            else:
                next_layer.append(dict(rule))
        layers[layer] = next_layer
        strategy["layers"] = layers
        current["strategyEESpec"] = strategy
        return current

    @classmethod
    def _apply_editable_runtime_rules(
        cls,
        effective: StrategySpecRiskEESpecPayload,
        editable: StrategySpecRiskEEEditablePayload,
    ) -> StrategySpecRiskEESpecPayload:
        from .runtime_rule_thresholds import apply_thresholds
        original = cls._runtime_rule_editable(effective)
        for group, fields in (("risk", ("risk_spec_id", "mode")),
                              ("ee", ("ee_spec_id", "timeframe", "break_even_monitor_timeframe", "trailing_monitor_timeframe"))):
            for field in fields:
                supplied = getattr(getattr(editable, group), field)
                if supplied is not None and supplied != getattr(getattr(original, group), field):
                    raise ValueError(f"Deployment cannot change {group}.{field}; edit the strategy in Studio.")
        base_payload = effective.model_dump(by_alias=True)
        apply_thresholds(base_payload, editable.thresholds)
        original_values = {item.key: item.value for item in original.thresholds}
        changed_thresholds = [item for item in editable.thresholds if item.value != original_values[item.key]]
        risk = dict(cls._mapping(effective.risk_management_spec))
        if editable.risk.risk_spec_id is not None:
            risk["riskSpecId"] = editable.risk.risk_spec_id
        if editable.risk.mode is not None:
            risk["mode"] = editable.risk.mode
        if editable.risk.max_risk_per_trade is not None:
            risk = cls._update_runtime_rule_params(
                risk,
                "order",
                "max_risk_per_trade",
                {"maxRiskPerTrade": editable.risk.max_risk_per_trade},
            )
        if editable.risk.daily_max_loss is not None:
            risk = cls._update_runtime_rule_params(
                risk,
                "account",
                "daily_max_loss",
                {"maxDailyLoss": editable.risk.daily_max_loss},
            )

        ee = dict(cls._mapping(effective.exit_engine_spec))
        strategy = dict(cls._mapping(ee.get("strategyEESpec")))
        runtime = dict(cls._mapping(strategy.get("runtime")))
        if editable.ee.ee_spec_id is not None:
            ee["eeSpecId"] = editable.ee.ee_spec_id
        if editable.ee.timeframe is not None:
            runtime["timeframe"] = editable.ee.timeframe
            strategy["runtime"] = runtime
            ee["strategyEESpec"] = strategy
        if editable.ee.hard_stop_value is not None:
            fixed_stop = cls._ee_rule_params(ee, "risk", "hard_stop.fixed_points")
            semantic = "hard_stop.fixed_points" if fixed_stop else "hard_stop.atr_multiple"
            ee = cls._update_ee_rule_params(
                ee,
                "risk",
                semantic,
                {"value": editable.ee.hard_stop_value},
            )
        if editable.ee.take_profit_rr is not None:
            ee = cls._update_ee_rule_params(ee, "profit", "take_profit.rr", {"rr": editable.ee.take_profit_rr})
        if editable.ee.break_even_monitor_timeframe is not None:
            ee = cls._update_ee_rule_params(
                ee,
                "profit",
                "break_even.after_rr",
                {
                    "triggerMode": "bar_close_confirmed",
                    "monitorTimeframe": editable.ee.break_even_monitor_timeframe,
                },
            )
        if editable.ee.trailing_monitor_timeframe is not None:
            ee = cls._update_ee_rule_params(
                ee,
                "profit",
                "trailing_stop.atr",
                {
                    "triggerMode": "bar_close_confirmed",
                    "monitorTimeframe": editable.ee.trailing_monitor_timeframe,
                },
            )
        result = {**base_payload, "riskManagementSpec": risk, "exitEngineSpec": ee}
        return StrategySpecRiskEESpecPayload.model_validate(apply_thresholds(result, changed_thresholds))

    def _validate_runtime_rule_payload(
        self,
        spec: StrategySpecDocument,
        payload: StrategySpecRiskEESpecPayload,
    ) -> StrategySpecRiskEEValidationResponse:
        normalized_spec = self._spec_with_runtime_rule_payload(spec, payload)
        issues = [
            StrategySpecRuntimeRuleIssue(
                severity=issue.severity,
                path=issue.path,
                message=issue.message,
            )
            for issue in validate_strategy_spec_risk_ee(normalized_spec)
        ]
        return StrategySpecRiskEEValidationResponse(
            ok=not any(issue.severity == "error" for issue in issues),
            issues=issues,
        )

    async def get_effective_risk_ee(
        self,
        deployment_id: int,
    ) -> StrategySpecRiskEESummaryResponse:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        try:
            bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        except ValidationError as exc:
            raw = await self.repository.get_version_bundle_payload(int(deployment["version_id"]))
            if raw is None:
                raise KeyError("version not found") from exc
            return self._build_invalid_stored_spec_summary(deployment, exc.errors(), raw)
        try:
            return self._build_effective_risk_ee_summary(deployment, bundle)
        except (ValueError, SpecUpgradeRequiredError) as exc:
            # Reading an installed configuration must remain possible even when
            # its contract cannot execute. Do not infer clocks or rewrite it.
            summary = self._build_invalid_stored_spec_summary(
                deployment, [{"loc": ("normalizedSpec",), "msg": str(exc)}],
                bundle.model_dump(by_alias=True, mode="json"),
            )
            guidance = (exc.guidance if isinstance(exc, SpecUpgradeRequiredError)
                        else local_runtime_upgrade_guidance(
                    package_id=int(deployment["package_id"]),
                    deployment_id=deployment_id,
                    workflow_id=self._string_or_none(bundle.normalized_spec.metadata.workflow_id),
                    technical_reason=str(exc),
                ))
            summary.upgrade_guidance = guidance
            return summary

    def _build_effective_risk_ee_summary(
        self,
        deployment: Mapping[str, Any],
        bundle: StrategyPackageBundle,
    ) -> StrategySpecRiskEESummaryResponse:
        deployment_id = int(deployment["deployment_id"])
        base = self._runtime_rule_payload_from_spec(
            bundle.normalized_spec, universe=bundle.manifest.universe_spec
        )
        overlay = self._runtime_rule_overlay_from_runtime_override(deployment.get("runtime_override"))
        effective = self._merge_runtime_rule_payload(base, overlay)
        effective = self._apply_symbol_override_to_runtime_rules(
            effective,
            deployment.get("symbol_override"),
        )
        effective_spec = self._spec_with_runtime_rule_payload(bundle.normalized_spec, effective)
        validation = self._validate_runtime_rule_payload(bundle.normalized_spec, effective)
        response = StrategySpecRiskEESummaryResponse(
            deploymentId=deployment_id,
            deploymentVersion=int(deployment.get("deployment_version") or 1),
            versionId=int(deployment["version_id"]),
            specHash=compute_strategy_spec_hash(effective_spec),
            source="deployment_overlay" if overlay is not None else "base_spec",
            supportsHotReload=True,
            requiresDeploymentUpdate=False,
            display=self._runtime_rule_display(effective, "deployment_overlay" if overlay is not None else "base_spec", validation),
            editable=self._runtime_rule_editable(effective),
            validation=validation,
        )
        response._effective = effective
        return response

    async def validate_risk_ee_overlay(
        self,
        deployment_id: int,
        request: StrategySpecRiskEEOverlayRequest,
    ) -> StrategySpecRiskEEValidationResponse:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        base = self._runtime_rule_payload_from_spec(
            bundle.normalized_spec, universe=bundle.manifest.universe_spec
        )
        overlay = StrategySpecRiskEESpecPayload(
            riskManagementSpec=request.risk_management_spec,
            exitEngineSpec=request.exit_engine_spec,
        )
        effective = self._merge_runtime_rule_payload(base, overlay)
        return self._validate_runtime_rule_payload(bundle.normalized_spec, effective)

    async def apply_risk_ee_overlay(
        self,
        deployment_id: int,
        request: StrategySpecRiskEEOverlayRequest,
    ) -> StrategySpecRiskEEApplyResponse:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        validation = await self.validate_risk_ee_overlay(deployment_id, request)
        if not validation.ok:
            raise ValueError("Risk / EE overlay validation failed")
        runtime_override = self._normalize_runtime_override(deployment.get("runtime_override"))
        runtime_override["riskEeOverlay"] = {
            "riskManagementSpec": request.risk_management_spec,
            "exitEngineSpec": request.exit_engine_spec,
            "note": request.note,
        }
        updated = await self.update_deployment(
            deployment_id,
            StrategySpecDeploymentUpdateRequest(
                versionId=int(deployment["version_id"]),
                runtimeProfileKey=str(deployment["runtime_profile_key"]),
                symbolOverride=deployment.get("symbol_override"),
                runtimeOverride=runtime_override,
            ),
        )
        await self.repository.record_event(
            package_id=int(deployment["package_id"]),
            version_id=int(deployment["version_id"]),
            deployment_id=deployment_id,
            run_id=deployment.get("run_id"),
            event_scope="runtime",
            event_type="risk",
            event_name="strategy_spec.risk_ee_overlay.applied",
            trace_type="deployment",
            trace_id=f"deployment:{deployment_id}:risk-ee-overlay",
            severity="info",
            payload={
                "deploymentId": deployment_id,
                "deploymentVersion": updated.deployment_version,
                "requiresDeploymentUpdate": False,
                "supportsHotReload": True,
                "effectiveRiskSpecId": (request.risk_management_spec or {}).get("riskSpecId"),
                "effectiveEESpecId": (request.exit_engine_spec or {}).get("eeSpecId"),
            },
        )
        summary = await self.get_effective_risk_ee(deployment_id)
        return StrategySpecRiskEEApplyResponse(deployment=updated, summary=summary)

    async def apply_risk_ee_editable(
        self,
        deployment_id: int,
        request: StrategySpecRiskEEEditableApplyRequest,
    ) -> StrategySpecRiskEEApplyResponse:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        base = self._runtime_rule_payload_from_spec(
            bundle.normalized_spec, universe=bundle.manifest.universe_spec
        )
        overlay = self._runtime_rule_overlay_from_runtime_override(deployment.get("runtime_override"))
        effective = self._merge_runtime_rule_payload(base, overlay)
        effective = self._apply_symbol_override_to_runtime_rules(effective, deployment.get("symbol_override"))
        updated_payload = self._apply_editable_runtime_rules(effective, request.editable)
        return await self.apply_risk_ee_overlay(
            deployment_id,
            StrategySpecRiskEEOverlayRequest(
                riskManagementSpec=updated_payload.risk_management_spec,
                exitEngineSpec=updated_payload.exit_engine_spec,
                note=request.note or f"Updated {request.kind.upper()} from /spec-runtime",
            ),
        )

    async def start_deployment(self, deployment_id: int, *, _one_shot_internal: bool = False) -> StrategySpecDeploymentSummary:
        row = await self.repository.get_deployment(deployment_id)
        if row is None:
            raise KeyError("deployment not found")
        if (
            row.get("deployment_type") == "SCREENER_ONE_SHOT"
            and row.get("one_shot_state") == "WAITING_FOR_SYMBOL"
            and not _one_shot_internal
        ):
            raise ValueError("one_shot_waiting_for_symbol")
        bundle = await self._get_version_bundle_or_raise(int(row["version_id"]))
        self._require_trading_execution_capabilities(bundle)
        was_running = str(row["status"]) == "running"
        if not was_running:
            started_at = datetime.now(timezone.utc)
            started = await self.repository.start_deployment_if_current(
                deployment_id,
                expected_version_id=int(row["version_id"]),
                expected_deployment_version=int(row["deployment_version"]),
                expected_status=str(row["status"]),
                started_at=started_at,
            )
            if not started:
                if await self.repository.get_deployment(deployment_id) is None:
                    raise KeyError("deployment not found")
                raise ValueError("strategy_deployment_revision_conflict")
            await self.repository.record_event(
                package_id=int(row["package_id"]),
                version_id=int(row["version_id"]),
                deployment_id=deployment_id,
                run_id=row.get("run_id"),
                event_scope="deploy",
                event_type="deployment",
                event_name="strategy_spec.deployment.started",
                trace_type="deployment",
                trace_id=f"deployment:{deployment_id}:started",
                severity="info",
                payload={
                    "deploymentId": deployment_id,
                    "status": "running",
                    "runId": row.get("run_id"),
                },
                occurred_at=started_at.isoformat(),
            )
            await self._ensure_startup_bootstrap_task(deployment_id)
        row = await self.repository.get_deployment(deployment_id)
        if row is None:
            raise KeyError("deployment not found")
        return StrategySpecDeploymentSummary.model_validate(row)

    async def get_ml_deployment_overview(
        self,
        deployment_id: int,
    ) -> MlStrategyDeploymentOverviewResponse:
        row = await self.repository.get_deployment(deployment_id)
        if row is None:
            raise KeyError("deployment not found")
        bundle = await self._get_version_bundle_or_raise(int(row["version_id"]))
        ml_runtime = self._require_verified_ml_runtime_spec(bundle)
        release_manifest = ml_runtime.release_manifest
        if release_manifest is None:  # verified packages always have one
            raise MlStrategyPackageError("ml_strategy_release_manifest_missing")

        runtime_health = "UNAVAILABLE"
        runtime_attestation: dict[str, Any] | None = None
        try:
            runtime_attestation = await self._require_compatible_ml_inference_runtime(
                ml_runtime
            )
            runtime_health = "HEALTHY"
        except RuntimeError as exc:
            if str(exc) == "ml_inference_runtime_identity_mismatch":
                runtime_health = "IDENTITY_MISMATCH"

        artifacts = [
            MlStrategyArtifactSummary(
                role=role,
                artifactType=artifact.artifact_type,
                schemaVersion=artifact.schema_version,
                contentHash=artifact.content_hash,
            )
            for role, artifact in (
                ("featureGraph", ml_runtime.feature_graph),
                ("decisionPolicy", ml_runtime.decision_policy),
                ("modelBundle", ml_runtime.model_bundle),
                ("parityReport", ml_runtime.parity_report),
                ("observationReport", ml_runtime.observation_report),
            )
            if artifact is not None
        ]
        upstream = (
            None
            if ml_runtime.upstream_strategy_spec_ref is None
            else ml_runtime.upstream_strategy_spec_ref.model_dump(
                by_alias=True, mode="json"
            )
        )
        return MlStrategyDeploymentOverviewResponse(
            deployment=StrategySpecDeploymentSummary.model_validate(row),
            modelStrategyId=ml_runtime.model_strategy_id,
            researchRunId=ml_runtime.research_run_id,
            decisionContract=ml_runtime.decision_contract,
            researchTrack=ml_runtime.research_track,
            packageStage=ml_runtime.package_stage,
            executionMode=self._ml_execution_mode(ml_runtime),
            packageHash=release_manifest.strategy_package_hash,
            quarantineStatus=(
                "VERIFIED"
                if dict(row.get("deployment_validation") or {}).get(
                    "mlQuarantineStatus"
                )
                == "VERIFIED"
                and dict(row.get("deployment_validation") or {}).get(
                    "mlStrategyPackageHash"
                )
                == release_manifest.strategy_package_hash
                else "BLOCKED"
            ),
            activation=dict(
                dict(row.get("deployment_validation") or {}).get("mlActivation")
                or {}
            ),
            observationThresholds=ml_runtime.observation_thresholds,
            paperThresholds=ml_runtime.paper_thresholds,
            runtime={
                "runtimeId": ml_runtime.runtime_manifest.runtime_id,
                "contractVersion": ml_runtime.runtime_manifest.contract_version,
                "imageDigest": ml_runtime.runtime_manifest.image_digest,
                "sourceRevision": ml_runtime.runtime_manifest.source_revision,
                "supportedContracts": ml_runtime.runtime_manifest.supported_contracts,
                "isolation": "container",
                "networkExposure": "internal-only",
                "health": runtime_health,
                "attestation": runtime_attestation,
            },
            upstreamStrategy=upstream,
            artifacts=artifacts,
            authorityBoundaries=[
                "ML inference cannot call Broker, Order, Risk, Exit Engine, or the database.",
                (
                    "PAPER target changes must pass Risk, Exit Engine, and Order authority."
                    if ml_runtime.package_stage == "PAPER_CANDIDATE"
                    else "SHADOW decisions are recorded but cannot change the rule-strategy path."
                ),
                "A missing, unhealthy, or mismatched inference runtime fails closed.",
            ],
        )

    async def seal_ml_observation_report(
        self,
        deployment_id: int,
        *,
        research_run_id: str,
    ) -> MlObservationReportEnvelope:
        """Seal M14 evidence from persisted Local Runtime events.

        The caller supplies only the expected research-run identity. Gate
        thresholds come from the signed candidate package; package/artifact
        hashes, runtime identity and metrics are derived server-side. A running
        deployment cannot be sealed because the evidence window could change.
        """

        row = await self.repository.get_deployment(deployment_id)
        if row is None:
            raise KeyError("deployment not found")
        if str(row.get("status") or "").strip().lower() != "stopped":
            raise ValueError("ml_observation_requires_stopped_deployment")
        if not self._ml_observation_signing_secret:
            raise RuntimeError("ml_observation_signer_not_configured")
        bundle = await self._get_version_bundle_or_raise(int(row["version_id"]))
        ml_runtime = self._require_verified_ml_runtime_spec(bundle)
        if ml_runtime.decision_contract not in {
            "CANDIDATE_FILTER",
            "SIGNAL_SCORE",
            "TARGET_POSITION",
        }:
            raise ValueError(
                f"ml_observation_contract_not_supported:{ml_runtime.decision_contract}"
            )
        if ml_runtime.package_stage != "SHADOW_CANDIDATE":
            raise ValueError("ml_observation_requires_shadow_candidate_package")
        release = ml_runtime.release_manifest
        if release is None:
            raise MlStrategyPackageError("ml_strategy_release_manifest_missing")
        if research_run_id != ml_runtime.research_run_id:
            raise ValueError("ml_observation_research_run_mismatch")
        thresholds = ml_runtime.observation_thresholds
        runtime_attestation = await self._require_compatible_ml_inference_runtime(
            ml_runtime
        )

        rows = await self.repository.list_runtime_events(
            deployment_id=deployment_id,
            limit=5_000,
        )
        started_at = self._parse_utc_datetime(row.get("started_at"))
        selected: list[dict[str, Any]] = []
        for event in rows:
            occurred = self._parse_utc_datetime(event.get("occurred_at"))
            if started_at is not None and (occurred is None or occurred < started_at):
                continue
            selected.append(dict(event))
        if not selected:
            raise ValueError("ml_observation_evidence_missing")
        selected.sort(key=lambda item: int(item.get("id") or 0))

        decisions = [
            item
            for item in selected
            if str(item.get("event_type") or "").lower() == "ml_decision"
            and item.get("event_name") == "ml.shadow_decision.recorded"
        ]
        if not decisions:
            raise ValueError("ml_observation_decisions_missing")
        standard_funnel = None
        if ml_runtime.runtime_manifest.contract_version == "ml-decision.v2":
            from ati_shared_sdk.common.ml_signal import MlSignalReceipt, signal_funnel, validate_signal_policy
            contract, confidence = validate_signal_policy(ml_runtime.decision_policy.payload or {})
            receipts = []
            for item in decisions:
                payload = dict(item.get("payload") or {})
                receipt = MlSignalReceipt.model_validate(payload.get("signalReceipt"))
                if payload.get("packageHash") != release.strategy_package_hash or receipt.bundle_ref != release.strategy_package_hash or receipt.contract_ref != contract.ref:
                    raise ValueError("ml_observation_signal_identity_mismatch")
                receipts.append(receipt)
            standard_funnel = signal_funnel(receipts, confidence)
            decision_names = []
        else:
            decision_names = [
                str(dict(item.get("payload") or {}).get("decision") or "").upper()
                for item in decisions
            ]
            allowed_decisions = (
                {"ACCEPT", "VETO"}
                if ml_runtime.decision_contract == "CANDIDATE_FILTER"
                else {"BUY", "SELL", "NO_SCORE"}
                if ml_runtime.decision_contract == "SIGNAL_SCORE"
                else {"SHORT", "FLAT", "LONG"}
            )
            if any(item not in allowed_decisions for item in decision_names):
                raise ValueError("ml_observation_decision_contract_invalid")
            if ml_runtime.decision_contract == "TARGET_POSITION":
                expected_positions = {"SHORT": -1, "FLAT": 0, "LONG": 1}
                if any(
                    isinstance((position := dict(item.get("payload") or {}).get("targetPosition")), bool)
                    or position != expected_positions[decision]
                    for item, decision in zip(decisions, decision_names, strict=True)
                ):
                    raise ValueError("ml_observation_target_position_invalid")
        latencies = sorted(
            float(value)
            for value in (
                dict(item.get("payload") or {}).get("latencyMs")
                for item in decisions
            )
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
            and float(value) >= 0
        )
        if len(latencies) != len(decisions):
            raise ValueError("ml_observation_latency_evidence_incomplete")
        p95_index = min(math.ceil(len(latencies) * 0.95) - 1, len(latencies) - 1)
        p95_latency = latencies[p95_index]
        missing_inputs = (standard_funnel["NOT_READY"] if standard_funnel else 0) + sum(
            1 for item in selected if item.get("event_name") == "workflow.input_blocked"
        )
        runtime_errors = (standard_funnel["ERROR"] if standard_funnel else 0) + sum(
            1
            for item in selected
            if str(item.get("severity") or "").lower() == "error"
            and str(item.get("event_type") or "").lower() in {"runtime", "deployment"}
        )
        orders_submitted = sum(
            1
            for item in selected
            if str(item.get("event_type") or "").lower() == "order"
        )

        def event_timestamp(item: Mapping[str, Any]) -> datetime | None:
            payload = dict(item.get("payload") or {})
            return self._parse_utc_datetime(
                payload.get("timestamp") or item.get("occurred_at")
            )

        timestamps = [
            value for value in (event_timestamp(item) for item in decisions) if value
        ]
        sessions = len({value.date().isoformat() for value in timestamps})
        observed = len(decisions) + missing_inputs + runtime_errors
        if standard_funnel:
            observed -= standard_funnel["NOT_READY"] + standard_funnel["ERROR"]
        missing_rate = missing_inputs / observed if observed else 1.0
        error_rate = runtime_errors / observed if observed else 1.0
        gate_passed = (
            sessions >= thresholds.minimum_sessions
            and len(decisions) >= thresholds.minimum_decisions
            and missing_rate <= thresholds.maximum_missing_rate
            and error_rate <= thresholds.maximum_error_rate
            and p95_latency <= thresholds.maximum_p95_latency_ms
            and orders_submitted == 0
        )
        evidence_projection = [
            {
                "id": int(item["id"]),
                "eventName": item.get("event_name"),
                "eventType": item.get("event_type"),
                "severity": item.get("severity"),
                "payload": dict(item.get("payload") or {}),
                "occurredAt": item.get("occurred_at"),
            }
            for item in selected
        ]
        evidence_hash = hashlib.sha256(
            json.dumps(
                evidence_projection,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        protocol_hash = compute_ml_observation_protocol_hash(
            package_hash=release.strategy_package_hash,
            feature_graph_hash=ml_runtime.feature_graph.content_hash,
            model_hash=ml_runtime.model_bundle.content_hash,
            decision_policy_hash=ml_runtime.decision_policy.content_hash,
            thresholds=thresholds,
            runtime_attestation=runtime_attestation,
            decision_contract=ml_runtime.decision_contract,
        )
        occurred_values = [
            value
            for value in (
                self._parse_utc_datetime(item.get("occurred_at")) for item in selected
            )
            if value is not None
        ]
        if not occurred_values:
            raise ValueError("ml_observation_event_timestamps_missing")
        sealed_at = datetime.now(timezone.utc)
        report = MlObservationReport(
            reportId=(
                f"ml-observation-{deployment_id}-{selected[-1]['id']}-"
                f"{evidence_hash[:12]}"
            ),
            modelStrategyId=ml_runtime.model_strategy_id,
            researchRunId=ml_runtime.research_run_id,
            decisionContract=ml_runtime.decision_contract,
            deploymentId=deployment_id,
            packageHash=release.strategy_package_hash,
            featureGraphHash=ml_runtime.feature_graph.content_hash,
            modelHash=ml_runtime.model_bundle.content_hash,
            decisionPolicyHash=ml_runtime.decision_policy.content_hash,
            protocolHash=protocol_hash,
            windowStart=min(occurred_values).isoformat(),
            windowEnd=max(occurred_values).isoformat(),
            firstEventId=int(selected[0]["id"]),
            lastEventId=int(selected[-1]["id"]),
            evidenceHash=evidence_hash,
            thresholds=thresholds,
            metrics=MlObservationMetrics(
                sessions=sessions,
                decisions=len(decisions),
                signalFunnel=standard_funnel,
                accepted=decision_names.count("ACCEPT"),
                vetoed=decision_names.count("VETO"),
                buys=decision_names.count("BUY"),
                sells=decision_names.count("SELL"),
                noScores=decision_names.count("NO_SCORE"),
                shortPositions=decision_names.count("SHORT"),
                flatPositions=decision_names.count("FLAT"),
                longPositions=decision_names.count("LONG"),
                missingInputs=missing_inputs,
                runtimeErrors=runtime_errors,
                p95LatencyMs=p95_latency,
                ordersSubmitted=orders_submitted,
            ),
            runtimeAttestation=runtime_attestation,
            gatePassed=gate_passed,
            sealedAt=sealed_at.isoformat(),
            sealedBy="local-spec-runtime",
        )
        envelope = sign_ml_observation_report(
            report,
            key_id=self._ml_observation_signing_key_id,
            secret=self._ml_observation_signing_secret,
        )
        await self.repository.record_event(
            package_id=int(row["package_id"]),
            version_id=int(row["version_id"]),
            deployment_id=deployment_id,
            run_id=row.get("run_id"),
            event_scope="runtime",
            event_type="ml_observation",
            event_name="ml.observation_report.sealed",
            trace_type="ml_observation",
            trace_id=report.report_id,
            severity="info" if report.gate_passed else "warning",
            payload={
                "reportId": report.report_id,
                "researchRunId": report.research_run_id,
                "protocolHash": report.protocol_hash,
                "evidenceHash": report.evidence_hash,
                "gatePassed": report.gate_passed,
            },
            occurred_at=sealed_at,
        )
        return envelope

    async def seal_ml_paper_report(
        self,
        deployment_id: int,
        *,
        research_run_id: str,
    ) -> MlPaperReportEnvelope:
        """Seal RL13 evidence from a stopped, bounded PAPER_CANDIDATE deployment."""

        row = await self.repository.get_deployment(deployment_id)
        if row is None:
            raise KeyError("deployment not found")
        if str(row.get("status") or "").strip().lower() != "stopped":
            raise ValueError("ml_paper_requires_stopped_deployment")
        if not self._ml_observation_signing_secret:
            raise RuntimeError("ml_observation_signer_not_configured")
        bundle = await self._get_version_bundle_or_raise(int(row["version_id"]))
        ml_runtime = self._require_verified_ml_runtime_spec(bundle)
        if (
            ml_runtime.package_stage != "PAPER_CANDIDATE"
            or ml_runtime.decision_contract != "TARGET_POSITION"
            or ml_runtime.paper_thresholds is None
            or ml_runtime.shadow_report_hash is None
        ):
            raise ValueError("ml_paper_candidate_package_required")
        if research_run_id != ml_runtime.research_run_id:
            raise ValueError("ml_paper_research_run_mismatch")
        release = ml_runtime.release_manifest
        if release is None:
            raise MlStrategyPackageError("ml_strategy_release_manifest_missing")
        runtime_attestation = await self._require_compatible_ml_inference_runtime(ml_runtime)
        provider = self._broker_capability_provider
        if provider is None:
            raise RuntimeError("ml_paper_broker_capability_unavailable")
        _adapter_id, capabilities = await provider()
        if str(capabilities.get("environment") or "").strip().upper() != "PAPER":
            raise ValueError("ml_paper_requires_paper_broker_environment")
        runtime_attestation = {
            **runtime_attestation,
            "brokerEnvironment": "PAPER",
        }
        rows = await self.repository.list_runtime_events(
            deployment_id=deployment_id, limit=5_000
        )
        started_at = self._parse_utc_datetime(row.get("started_at"))
        selected = [
            dict(item)
            for item in rows
            if started_at is None
            or (
                (occurred := self._parse_utc_datetime(item.get("occurred_at")))
                is not None
                and occurred >= started_at
            )
        ]
        selected.sort(key=lambda item: int(item.get("id") or 0))
        decisions = [
            item for item in selected
            if item.get("event_name") == "ml.paper_decision.recorded"
        ]
        if not decisions:
            raise ValueError("ml_paper_decisions_missing")
        orders = await self.repository.list_orders_for_spec(
            package_id=int(row["package_id"]),
            version_id=int(row["version_id"]),
            deployment_id=deployment_id,
            limit=5_000,
        )
        normalized_orders = [self._normalize_order_row(item) for item in orders]
        submitted = len(normalized_orders)
        rejected_statuses = {"rejected", "cancelled", "apicancelled", "inactive"}
        rejected = sum(
            1 for item in normalized_orders
            if str(item.get("status") or "").strip().lower() in rejected_statuses
            and float(item.get("filledQuantity") or 0) <= 0
        )
        accepted = submitted - rejected
        position = 0.0
        maximum_abs_position = 0.0
        for item in sorted(
            normalized_orders,
            key=lambda value: str(value.get("createdAt") or value.get("updatedAt") or ""),
        ):
            filled = max(float(item.get("filledQuantity") or 0), 0.0)
            side = str(item.get("side") or "").strip().upper()
            position += filled if side == "BUY" else -filled if side == "SELL" else 0
            maximum_abs_position = max(maximum_abs_position, abs(position))
        groups = await self.repository.list_position_groups(
            deployment_id=deployment_id, limit=200
        )
        rollback_verified = all(
            str(item.get("status") or "").strip().lower() != "open"
            or abs(float(item.get("net_quantity") or 0)) <= 1e-9
            for item in groups
        )
        runtime_errors = sum(
            1 for item in selected
            if str(item.get("severity") or "").strip().lower() == "error"
            and str(item.get("event_type") or "").strip().lower()
            in {"runtime", "deployment"}
        )
        timestamps = [
            value for value in (
                self._parse_utc_datetime(
                    dict(item.get("payload") or {}).get("timestamp")
                    or item.get("occurred_at")
                )
                for item in decisions
            )
            if value is not None
        ]
        if not timestamps or not selected:
            raise ValueError("ml_paper_event_timestamps_missing")
        thresholds = ml_runtime.paper_thresholds
        sessions = len({value.date().isoformat() for value in timestamps})
        reject_rate = rejected / submitted if submitted else 0.0
        gate_passed = (
            sessions >= thresholds.minimum_sessions
            and len(decisions) >= thresholds.minimum_decisions
            and submitted >= thresholds.minimum_orders_submitted
            and maximum_abs_position <= thresholds.maximum_abs_position
            and reject_rate <= thresholds.maximum_order_reject_rate
            and runtime_errors <= thresholds.maximum_runtime_errors
            and rollback_verified
        )
        evidence_projection = [
            {
                "id": int(item["id"]),
                "eventName": item.get("event_name"),
                "eventType": item.get("event_type"),
                "severity": item.get("severity"),
                "payload": dict(item.get("payload") or {}),
                "occurredAt": item.get("occurred_at"),
            }
            for item in selected
        ]
        evidence_hash = hashlib.sha256(
            json.dumps(
                evidence_projection,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        protocol_hash = compute_ml_paper_protocol_hash(
            candidate_package_hash=release.strategy_package_hash,
            shadow_report_hash=ml_runtime.shadow_report_hash,
            thresholds=thresholds,
            runtime_attestation=runtime_attestation,
        )
        occurred_values = [
            value for value in (
                self._parse_utc_datetime(item.get("occurred_at")) for item in selected
            ) if value is not None
        ]
        if not occurred_values:
            raise ValueError("ml_paper_event_timestamps_missing")
        sealed_at = datetime.now(timezone.utc)
        report = MlPaperReport(
            reportId=f"ml-paper-{deployment_id}-{selected[-1]['id']}-{evidence_hash[:12]}",
            modelStrategyId=ml_runtime.model_strategy_id,
            researchRunId=ml_runtime.research_run_id,
            deploymentId=deployment_id,
            candidatePackageHash=release.strategy_package_hash,
            shadowReportHash=ml_runtime.shadow_report_hash,
            protocolHash=protocol_hash,
            windowStart=min(occurred_values).isoformat(),
            windowEnd=max(occurred_values).isoformat(),
            firstEventId=int(selected[0]["id"]),
            lastEventId=int(selected[-1]["id"]),
            evidenceHash=evidence_hash,
            authorityPath=["RISK", "EXIT_ENGINE", "ORDER"],
            thresholds=thresholds,
            metrics=MlPaperMetrics(
                sessions=sessions,
                decisions=len(decisions),
                ordersSubmitted=submitted,
                ordersAccepted=accepted,
                ordersRejected=rejected,
                maximumAbsPosition=math.ceil(maximum_abs_position),
                runtimeErrors=runtime_errors,
            ),
            runtimeAttestation=runtime_attestation,
            rollbackVerified=rollback_verified,
            gatePassed=gate_passed,
            sealedAt=sealed_at.isoformat(),
            sealedBy="local-spec-runtime",
        )
        envelope = sign_ml_paper_report(
            report,
            key_id=self._ml_observation_signing_key_id,
            secret=self._ml_observation_signing_secret,
        )
        await self.repository.record_event(
            package_id=int(row["package_id"]),
            version_id=int(row["version_id"]),
            deployment_id=deployment_id,
            run_id=row.get("run_id"),
            event_scope="runtime",
            event_type="ml_paper",
            event_name="ml.paper_report.sealed",
            trace_type="ml_paper",
            trace_id=report.report_id,
            severity="info" if report.gate_passed else "warning",
            payload={
                "reportId": report.report_id,
                "researchRunId": report.research_run_id,
                "protocolHash": report.protocol_hash,
                "evidenceHash": report.evidence_hash,
                "gatePassed": report.gate_passed,
            },
            occurred_at=sealed_at,
        )
        return envelope

    @classmethod
    def _collect_declared_asset_classes(cls, value: Any) -> set[str]:
        result: set[str] = set()
        keys = {"sectype", "sec_type", "assetclass", "asset_class"}

        def visit(item: Any) -> None:
            if hasattr(item, "model_dump"):
                visit(item.model_dump(by_alias=True))
                return
            if isinstance(item, Mapping):
                for raw_key, child in item.items():
                    key = str(raw_key).strip().lower()
                    if key in keys:
                        if isinstance(child, Sequence) and not isinstance(
                            child, (str, bytes, bytearray)
                        ):
                            result.update(
                                str(token).strip().upper()
                                for token in child
                                if str(token).strip()
                            )
                        elif str(child or "").strip():
                            result.add(str(child).strip().upper())
                    else:
                        visit(child)
                return
            if isinstance(item, Sequence) and not isinstance(
                item, (str, bytes, bytearray)
            ):
                for child in item:
                    visit(child)

        visit(value)
        return result

    @staticmethod
    def _capability_symbol_examples(
        capabilities: Mapping[str, Any],
    ) -> dict[str, list[str]]:
        raw_examples = capabilities.get("symbol_examples")
        if not isinstance(raw_examples, Mapping):
            return {}
        examples: dict[str, list[str]] = {}
        for raw_asset_class, raw_symbols in raw_examples.items():
            asset_class = normalize_asset_class(raw_asset_class)
            if (
                not asset_class
                or not isinstance(raw_symbols, Sequence)
                or isinstance(
                raw_symbols,
                (str, bytes, bytearray),
                )
            ):
                continue
            symbols = [str(symbol).strip().upper() for symbol in raw_symbols if str(symbol).strip()]
            if symbols:
                examples[asset_class] = list(dict.fromkeys(symbols))
        return examples

    @classmethod
    def _build_broker_compatibility(
        cls,
        *,
        adapter_id: str,
        capabilities: Mapping[str, Any],
        requested_asset_classes: Iterable[str],
        requested_symbols: Iterable[str],
    ) -> StrategySpecBrokerCompatibility:
        supported_assets = sorted(
            {
                normalize_asset_class(asset_class)
                for asset_class in capabilities.get("asset_classes", ())
                if normalize_asset_class(asset_class)
            }
        )
        requested_assets = sorted(
            {
                normalize_asset_class(asset_class)
                for asset_class in requested_asset_classes
                if normalize_asset_class(asset_class)
            }
        )
        environment = str(capabilities.get("environment") or "UNKNOWN").strip().upper()
        unsupported_assets = set(requested_assets).difference(supported_assets)
        compatible = None if not requested_assets else not unsupported_assets
        if environment == "SIMULATED":
            compatible = True
            unsupported_assets.clear()
        symbol_examples = cls._capability_symbol_examples(capabilities)
        default_asset_class = normalize_asset_class(
            capabilities.get("default_asset_class")
        )
        if default_asset_class not in supported_assets:
            default_asset_class = next(
                (asset for asset in supported_assets if symbol_examples.get(asset)),
                None,
            )
        recommended_symbols = (
            list(symbol_examples.get(default_asset_class, ()))
            if unsupported_assets and default_asset_class
            else []
        )
        return StrategySpecBrokerCompatibility(
            adapterId=adapter_id,
            environment=environment,
            supportedAssetClasses=supported_assets,
            requestedAssetClasses=requested_assets,
            requestedSymbols=sorted(
                {
                    str(symbol).strip().upper()
                    for symbol in requested_symbols
                    if str(symbol).strip()
                }
            ),
            compatible=compatible,
            requiresSymbolChange=bool(unsupported_assets),
            defaultAssetClass=default_asset_class,
            recommendedSymbols=recommended_symbols,
        )

    async def _strategy_spec_broker_compatibility(
        self,
        spec: StrategySpecDocument,
    ) -> StrategySpecBrokerCompatibility | None:
        provider = self._broker_capability_provider
        if provider is None:
            return None
        adapter_id, capabilities = await provider()
        return self._build_broker_compatibility(
            adapter_id=adapter_id,
            capabilities=capabilities,
            requested_asset_classes=self._collect_declared_asset_classes(spec),
            requested_symbols=(
                subscription.symbol
                for subscription in spec.data_subscription_spec.subscriptions
            ),
        )

    async def set_deployment_entries_paused(
        self, deployment_id: int, *, paused: bool, expected_version: int,
    ) -> StrategySpecDeploymentSummary:
        lock = self._deployment_run_locks.setdefault(deployment_id, asyncio.Lock())
        async with lock:
            row = await self.repository.get_deployment(deployment_id)
            if row is None:
                raise KeyError("deployment not found")
            if row["status"] != "running":
                raise ValueError("deployment_not_running")
            if bool(row.get("entries_paused")) == paused:
                return StrategySpecDeploymentSummary.model_validate(row)
            if row["deployment_version"] != expected_version:
                raise ValueError("deployment_version_conflict")
            row = await self.repository.set_deployment_entries_paused(
                deployment_id, paused=paused, expected_version=expected_version,
            )
            if row is None:
                raise ValueError("deployment_version_conflict")
            await self._publish_runtime_update(row, reason="deployment_entries_paused" if paused else "deployment_entries_resumed")
            return StrategySpecDeploymentSummary.model_validate(row)

    async def stop_deployment(self, deployment_id: int) -> StrategySpecDeploymentSummary:
        await self._cancel_startup_bootstrap_task(deployment_id)
        await self._cancel_runtime_task(deployment_id)
        row = await self.repository.update_deployment_status(deployment_id, status="stopped")
        if row is None:
            raise KeyError("deployment not found")
        bundle = await self._get_version_bundle_or_raise(int(row["version_id"]))
        await self._unregister_risk_spec_runtime(deployment=row, bundle=bundle)
        runtime_state = self._build_runtime_state(
            bundle,
            deployment_id=int(row["deployment_id"]),
            run_id=row.get("run_id"),
            status="stopped",
            symbol_override=row.get("symbol_override"),
            runtime_profile_key=str(row["runtime_profile_key"]),
            subscription_bindings=list(row.get("subscription_bindings") or []),
            started_at=row.get("started_at"),
            last_heartbeat_at=row.get("last_heartbeat_at"),
            existing_state=row.get("runtime_state"),
        )
        row = (
            await self.repository.update_deployment_runtime(
                deployment_id,
                status="stopped",
                runtime_state=runtime_state,
            )
            or row
        )
        await self._stop_market_data_subscriptions(
            deployment=row,
            subscription_bindings=list(row.get("subscription_bindings") or []),
        )
        await self._sync_history_cache_targets(row, bundle, clear=True)
        await self.repository.record_event(
            package_id=int(row["package_id"]),
            version_id=int(row["version_id"]),
            deployment_id=deployment_id,
            run_id=row.get("run_id"),
            event_scope="runtime",
            event_type="deployment",
            event_name="strategy_spec.deployment.stopped",
            trace_type="deployment",
            trace_id=f"deployment:{deployment_id}:stopped",
            severity="info",
            payload={"deploymentId": deployment_id, "status": "stopped"},
        )
        await self._publish_runtime_update(row, reason="deployment_stopped")
        return StrategySpecDeploymentSummary.model_validate(row)

    async def cancel_one_shot(self, deployment_id: int) -> StrategySpecDeploymentSummary:
        row = await self.repository.get_deployment(deployment_id)
        if row is None:
            raise KeyError("deployment not found")
        if row.get("deployment_type") != "SCREENER_ONE_SHOT":
            raise ValueError("deployment_is_not_one_shot")
        if row.get("one_shot_state") not in {"WAITING_FOR_SYMBOL", "SYMBOL_ASSIGNED"}:
            raise ValueError("one_shot_cannot_be_cancelled")
        updated = await self.repository.cancel_one_shot(deployment_id)
        if updated is None:
            raise KeyError("deployment not found")
        return StrategySpecDeploymentSummary.model_validate(updated)

    async def list_runtime_events(
        self,
        *,
        deployment_id: int | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ) -> StrategySpecRuntimeEventListResponse:
        if deployment_id is not None:
            deployment = await self.repository.get_deployment(deployment_id)
            if deployment is not None and str(deployment["status"]) == "running":
                await self._ensure_runtime_projection(deployment, project_events=False)
        rows = await self.repository.list_runtime_events(
            deployment_id=deployment_id,
            event_type=event_type,
            limit=limit,
        )
        return StrategySpecRuntimeEventListResponse(
            items=[StrategySpecRuntimeEventSummary.model_validate(row) for row in rows]
        )

    async def get_runtime_parity_shadow(
        self,
        deployment_id: int,
    ) -> StrategySpecRuntimeParityShadowResponse:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        runtime_override = deployment.get("runtime_override")
        shadow_input = (
            runtime_override.get("unifiedRuntimeShadow")
            if isinstance(runtime_override, Mapping)
            else None
        )
        if not isinstance(shadow_input, Mapping):
            return StrategySpecRuntimeParityShadowResponse(
                schemaVersion="unified-runtime-shadow-result.v1",
                authorityMode="shadow",
                runnerEnvironment="paper",
                status="not_configured",
                error={
                    "code": "PAPER_RUNTIME_PARITY_NOT_CONFIGURED",
                    "message": "Deployment runtimeOverride has no explicit unifiedRuntimeShadow input.",
                },
            )

        adapter_id = ""
        adapter_environment = ""
        adapter_capabilities: Mapping[str, Any] | None = None
        if self._broker_capability_provider is not None:
            try:
                adapter_id, capabilities = await self._broker_capability_provider()
                adapter_capabilities = capabilities
                adapter_environment = str(capabilities.get("environment") or "")
            except Exception:
                LOGGER.exception(
                    "Paper runtime parity could not read broker capability",
                    extra={"deployment_id": deployment_id},
                )
                return StrategySpecRuntimeParityShadowResponse(
                    schemaVersion="unified-runtime-shadow-result.v1",
                    authorityMode="shadow",
                    runnerEnvironment="paper",
                    status="failed",
                    error={
                        "code": "PAPER_ADAPTER_CAPABILITY_UNAVAILABLE",
                        "message": "Paper adapter capability could not be verified.",
                    },
                )

        run_id = str(deployment.get("run_id") or "")
        (
            runtime_events,
            signal_events,
            risk_events,
            order_rows,
            position_groups,
        ) = await asyncio.gather(
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                run_id=run_id,
                event_type="runtime",
                limit=10001,
            ),
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                run_id=run_id,
                event_type="signal",
                limit=10001,
            ),
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                run_id=run_id,
                event_type="risk",
                limit=10001,
            ),
            self._list_all_orders_for_spec(
                package_id=int(deployment["package_id"]),
                version_id=int(deployment["version_id"]),
                deployment_id=deployment_id,
                start_time=None,
                end_time=None,
            ),
            self.repository.list_position_groups(
                deployment_id=deployment_id,
                limit=10000,
            ),
        )
        if any(
            len(events) > 10000
            for events in (runtime_events, signal_events, risk_events)
        ):
            return StrategySpecRuntimeParityShadowResponse(
                schemaVersion="unified-runtime-shadow-result.v1",
                authorityMode="shadow",
                runnerEnvironment="paper",
                adapterId=adapter_id or None,
                status="failed",
                error={
                    "code": "PAPER_RUNTIME_PARITY_EVIDENCE_TRUNCATED",
                    "message": "Run-scoped Paper runtime evidence exceeds the verified capture window.",
                },
            )
        scoped_order_ids = [
            int(row["id"])
            for row in order_rows
            if row.get("id") is not None and int(row["id"]) > 0
        ]
        fill_rows = await self.repository.list_fills_for_order_ids(scoped_order_ids)
        result = capture_paper_runtime_parity_shadow(
            deployment_id=deployment_id,
            run_id=run_id,
            adapter_id=adapter_id,
            adapter_environment=adapter_environment,
            adapter_capabilities=adapter_capabilities,
            shadow_input=shadow_input,
            runtime_events=runtime_events,
            signal_events=signal_events,
            risk_events=risk_events,
            orders=[
                {
                    **self._normalize_order_row(row),
                    "adapterId": self._string_or_none(
                        row.get("adapter_id") or row.get("adapterId")
                    ),
                }
                for row in order_rows
            ],
            fills=[
                {
                    "orderId": self._coerce_int(row.get("order_id")),
                    "adapterId": self._string_or_none(row.get("adapter_id")),
                    "fillId": self._string_or_none(row.get("adapter_execution_id")),
                    "timestamp": self._string_or_none(row.get("fill_time")),
                    "quantity": self._coerce_float(row.get("quantity")),
                    "price": self._coerce_float(row.get("price")),
                    "commission": self._coerce_float(row.get("commission")),
                    "realizedPnl": self._coerce_float(row.get("realized_pnl")),
                    "currency": self._string_or_none(row.get("currency")),
                    "commissionCurrency": self._string_or_none(
                        row.get("commission_currency")
                    ),
                    "pnlCurrency": self._string_or_none(row.get("pnl_currency")),
                    "sourceHash": self._string_or_none(row.get("source_hash")),
                    "priceMultiplier": self._coerce_float(row.get("price_multiplier")),
                }
                for row in fill_rows
            ],
            position_groups=position_groups,
            captured_at=datetime.now(timezone.utc),
        )
        return StrategySpecRuntimeParityShadowResponse.model_validate(result)

    @staticmethod
    def _is_runtime_heartbeat_event(event: Mapping[str, Any]) -> bool:
        event_name = str(event.get("event_name") or "").strip().lower()
        event_type = str(event.get("event_type") or "").strip().lower()
        return event_name == "deployment.heartbeat" or (
            event_type == "deployment" and "heartbeat" in event_name
        )

    @staticmethod
    def _sort_runtime_events_desc(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        def sort_key(item: Mapping[str, Any]) -> tuple[float, int]:
            occurred_at = item.get("occurred_at")
            parsed = datetime.fromtimestamp(0, tz=timezone.utc)
            if isinstance(occurred_at, str) and occurred_at.strip():
                maybe_parsed = StrategySpecService._parse_datetime(occurred_at)
                if maybe_parsed is not None:
                    parsed = maybe_parsed
            return (parsed.timestamp(), int(item.get("id") or 0))

        return sorted(events, key=sort_key, reverse=True)

    @staticmethod
    def _parse_datetime(value: object) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip()
            if not text:
                return None
            normalized = text.replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(normalized)
            except ValueError:
                return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _build_running_processing_summary(deployment: Mapping[str, Any]) -> dict[str, Any] | None:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return None
        last_heartbeat_at = deployment.get("last_heartbeat_at")
        occurred_at = str(last_heartbeat_at or "").strip() or None
        return {
            "id": deployment_id * 1_000_000_000,
            "package_id": int(deployment.get("package_id") or 0) or None,
            "version_id": int(deployment.get("version_id") or 0) or None,
            "deployment_id": deployment_id,
            "run_id": deployment.get("run_id"),
            "event_scope": "runtime",
            "event_type": "deployment",
            "event_name": "deployment.running",
            "trace_type": "deployment_state",
            "trace_id": f"deployment:{deployment_id}:running",
            "node_id": None,
            "order_id": None,
            "position_group_id": None,
            "correlation_id": None,
            "severity": "info",
            "payload": {
                "deploymentId": deployment_id,
                "status": deployment.get("status"),
                "runId": deployment.get("run_id"),
                "lastHeartbeatAt": occurred_at,
            },
            "occurred_at": occurred_at,
        }

    async def _load_market_data_subscription_snapshots(self) -> dict[str, dict[str, Any]] | None:
        return await self._load_market_data_subscription_snapshots_for_bindings(None)

    async def _load_market_data_subscription_snapshots_for_bindings(
        self,
        bindings: Iterable[Mapping[str, Any]] | None,
        *,
        owner_id: str | None = None,
        cache_ttl_seconds: float | None = 60.0,
    ) -> dict[str, dict[str, Any]] | None:
        if self._market_data_client is None:
            return {}
        subscription_ids: list[str] = []
        seen_subscription_ids: set[str] = set()
        streams: set[str] = set()
        for binding in bindings or []:
            if not isinstance(binding, Mapping):
                continue
            for subscription_id in self._candidate_market_data_subscription_ids(binding):
                if subscription_id and subscription_id not in seen_subscription_ids:
                    seen_subscription_ids.add(subscription_id)
                    subscription_ids.append(subscription_id)
            stream = str(binding.get("stream") or "").strip().lower()
            if stream:
                streams.add(stream)
        owner_ids = [owner_id] if owner_id else None
        try:
            subscriptions = await asyncio.wait_for(
                self._market_data_client.list_subscriptions(
                    include_historical=False,
                    subscription_ids=subscription_ids or None,
                    streams=sorted(streams) or None,
                    owner_ids=owner_ids,
                    fields=("subscribers", "diagnostics"),
                    cache_ttl_seconds=cache_ttl_seconds if subscription_ids else None,
                ),
                timeout=_MARKET_DATA_SUBSCRIPTION_SNAPSHOT_TIMEOUT_SECONDS,
            )
        except (
            asyncio.TimeoutError,
            MarketDataServiceResponseError,
            MarketDataServiceUnavailable,
        ) as exc:
            LOGGER.warning(
                "Unable to load market-data subscription snapshots: %s",
                repr(exc),
            )
            return None
        except Exception:
            LOGGER.exception("Unexpected failure loading market-data subscription snapshots")
            return None
        snapshots: dict[str, dict[str, Any]] = {}
        for item in subscriptions:
            payload = item.model_dump(mode="python", exclude_none=True)
            subscription_id = str(
                payload.get("subscription_id")
                or payload.get("subscriptionId")
                or ""
            ).strip()
            if subscription_id:
                snapshots[subscription_id] = payload
            downstream_subscription_id = str(
                payload.get("downstream_subscription_id")
                or payload.get("downstreamSubscriptionId")
                or ""
            ).strip()
            if downstream_subscription_id and downstream_subscription_id not in snapshots:
                snapshots[downstream_subscription_id] = payload
        return snapshots

    @staticmethod
    def _extract_market_data_subscriber(
        snapshot: Mapping[str, Any] | None,
        *,
        stream: str,
        owner_id: str,
    ) -> Mapping[str, Any] | None:
        if not isinstance(snapshot, Mapping):
            return None
        subscriber_key = {
            "bars": "bar_subscribers",
            "ticker": "ticker_subscribers",
            "latest_price": "latest_price_subscribers",
            "dom": "dom_subscribers",
        }.get(stream, "subscribers")
        subscribers = snapshot.get(subscriber_key)
        if not isinstance(subscribers, list):
            return None
        for item in subscribers:
            if not isinstance(item, Mapping):
                continue
            subscriber_owner = str(item.get("owner_id") or "").strip()
            # Market Data normalizes attachment owners to a public logical
            # owner, but older nodes can expose the composed token
            # ``owner::stream::source``. Accept both forms so a valid 5m bar
            # stream is not misdiagnosed as missing and needlessly restarted.
            normalized_owner = subscriber_owner.split("::", 1)[0]
            if subscriber_owner == owner_id or normalized_owner == owner_id:
                return item
        return None

    @staticmethod
    def _describe_subscription_health_reason(
        *,
        binding: Mapping[str, Any],
        snapshot: Mapping[str, Any] | None,
        snapshots_available: bool = True,
        historical_count: int,
        has_live_push: bool,
        sibling_push_detected: bool,
        update_due: bool = True,
        recovery_status: str = _SUBSCRIPTION_RECOVERY_NONE,
    ) -> str | None:
        stream = str(binding.get("stream") or "").strip().lower()
        timeframe = str(binding.get("timeframe") or "").strip() or "unknown"
        subscription_id = str(binding.get("subscriptionId") or "").strip() or "unknown"
        recovery_label = {
            _SUBSCRIPTION_RECOVERY_QUEUED: "queued",
            _SUBSCRIPTION_RECOVERY_SKIPPED_BY_COOLDOWN: "skipped_by_cooldown",
            _SUBSCRIPTION_RECOVERY_IN_PROGRESS: "in_progress",
            _SUBSCRIPTION_RECOVERY_START_FAILED: "start_failed",
            _SUBSCRIPTION_RECOVERY_RECOVERED: "recovered",
        }.get(recovery_status, _SUBSCRIPTION_RECOVERY_NONE)
        if snapshot is None:
            if not snapshots_available:
                return (
                    f"market-data 订阅快照暂时不可用，恢复状态={recovery_label}，系统正在重新确认 {subscription_id}；"
                    "这不代表 market-data 已丢失该订阅。若持续出现，请检查 market-data /subscription 接口响应耗时。"
                )
            if recovery_status == _SUBSCRIPTION_RECOVERY_START_FAILED:
                return (
                    f"market-data 中未找到当前订阅 {subscription_id}，自动恢复状态=start_failed；"
                    "请查看 subscription.start_failed 事件中的错误详情。"
                )
            if recovery_status == _SUBSCRIPTION_RECOVERY_SKIPPED_BY_COOLDOWN:
                return (
                    f"market-data 中未找到当前订阅 {subscription_id}，自动恢复状态=skipped_by_cooldown；"
                    "系统仍在恢复冷却窗口内，避免重复重启订阅流。"
                )
            return (
                f"market-data 中未找到当前订阅 {subscription_id}，自动恢复状态={recovery_label}；"
                "若持续缺失，请检查 market-data 服务是否已丢失该订阅。"
            )
        if stream != "bars":
            return None
        if not update_due:
            return None
        if historical_count <= 0 and not has_live_push:
            reason = (
                f"{timeframe} 未加载到历史 bars，且尚未收到实时 bar push。"
                f"自动恢复状态={recovery_label}；若持续缺失，请检查 {subscription_id} 的历史 bootstrap / bar stream。"
            )
            if sibling_push_detected:
                reason += " 同 symbol 的其他周期已有实时 push，因此问题集中在当前周期本身。"
            return reason
        if historical_count <= 0 and has_live_push:
            return None
        if historical_count > 0 and not has_live_push:
            return (
                f"{timeframe} 已加载历史 bars，但还没有新的实时 push。"
                "如果长时间保持这样，请检查 market-data bar stream 是否卡住。"
            )
        return None

    def _build_live_subscription_summaries(
        self,
        deployment: Mapping[str, Any],
        *,
        snapshots: Mapping[str, Mapping[str, Any]],
        snapshots_available: bool = True,
        history_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return []
        owner_id = self._deployment_owner_id(deployment_id)
        last_heartbeat_at = self._parse_datetime(deployment.get("last_heartbeat_at"))
        now_utc = datetime.now(timezone.utc)
        bindings = list(deployment.get("subscription_bindings") or [])
        summaries: list[dict[str, Any]] = []
        sibling_push_by_symbol: dict[str, bool] = defaultdict(bool)
        recovery_state = self._subscription_recovery_state_for_deployment(deployment)
        recovery_status = (
            str(recovery_state.get("status") or _SUBSCRIPTION_RECOVERY_NONE).strip()
            or _SUBSCRIPTION_RECOVERY_NONE
        )

        for binding in bindings:
            stream = str(binding.get("stream") or "").strip().lower()
            if stream != "bars":
                continue
            canonical_id = self._canonical_market_data_subscription_id(binding)
            if not canonical_id:
                continue
            snapshot = self._market_data_snapshot_for_binding(
                binding,
                snapshots=snapshots,
            )
            if not isinstance(snapshot, Mapping):
                continue
            symbol = str(binding.get("symbol") or "").strip().upper()
            subscriber = self._extract_market_data_subscriber(
                snapshot,
                stream="bars",
                owner_id=owner_id,
            )
            pushed_at = self._parse_datetime(
                subscriber.get("pushed_at") if isinstance(subscriber, Mapping) else None
            )
            if pushed_at is not None and symbol:
                sibling_push_by_symbol[symbol] = True

        for index, binding in enumerate(bindings):
            stream = str(binding.get("stream") or "").strip().lower()
            symbol = str(binding.get("symbol") or "").strip().upper()
            timeframe = str(binding.get("timeframe") or "").strip() or None
            requested_subscription_id = (
                str(
                binding.get("requestedSubscriptionId") or binding.get("subscriptionId") or ""
                ).strip()
                or None
            )
            canonical_id = self._canonical_market_data_subscription_id(binding)
            snapshot = self._market_data_snapshot_for_binding(
                binding,
                snapshots=snapshots,
            )
            binding = self._binding_with_market_data_contract_identity(binding, snapshot)
            subscriber = self._extract_market_data_subscriber(
                snapshot,
                stream=stream,
                owner_id=owner_id,
            )
            historical_bars = (
                list(snapshot.get("historical_bars") or []) if isinstance(snapshot, Mapping) else []
            )
            historical_count = len(historical_bars)
            cached_history = (
                history_snapshots.get(canonical_id or "") if history_snapshots is not None else None
            )
            if historical_count <= 0 and isinstance(cached_history, Mapping):
                historical_count = int(cached_history.get("count") or 0)
            latest_bar_at = self._latest_bar_timestamp_from_subscription_state(
                binding=binding,
                historical_bars=historical_bars,
                cached_history=cached_history if isinstance(cached_history, Mapping) else None,
            )
            if latest_bar_at is not None and self._timeframe_interval_delta(
                str(binding.get("timeframe") or "")
            ) == timedelta(days=1):
                latest_bar_at = (
                    self._cme_daily_provider_bar_close(binding, latest_bar_at) or latest_bar_at
                )
            subscribed_at = self._parse_datetime(
                subscriber.get("subscribed_at") if isinstance(subscriber, Mapping) else None
            )
            pushed_at = self._parse_datetime(
                subscriber.get("pushed_at") if isinstance(subscriber, Mapping) else None
            )
            raw_processed_at = self._processed_bar_timestamp_for_binding(
                deployment,
                binding,
            )
            latest_bar_at_for_processed = latest_bar_at
            if (
                latest_bar_at_for_processed is not None
                and raw_processed_at is not None
                and pushed_at is not None
                and raw_processed_at > pushed_at
                and latest_bar_at_for_processed <= pushed_at
            ):
                latest_bar_at_for_processed = None
            processed_at = self._processed_bar_timestamp_for_binding(
                deployment,
                binding,
                latest_bar_at=latest_bar_at_for_processed,
            )
            market_open = True
            next_market_open_at: datetime | None = None
            if stream == "bars":
                market_open, next_market_open_at = self._bar_binding_market_window(
                    binding,
                    now=now_utc,
                )
            live_pushed_at = pushed_at
            inferred_from_processed_bar = (
                stream == "bars"
                and processed_at is not None
                and (live_pushed_at is None or processed_at > live_pushed_at)
                and not self._bar_binding_update_due(
                    binding,
                    reference_at=processed_at,
                    now=now_utc,
                )
            )
            if inferred_from_processed_bar:
                pushed_at = processed_at
            has_live_push = pushed_at is not None
            processed_update_due = (
                self._bar_binding_update_due(
                    binding,
                    reference_at=processed_at if processed_at is not None else pushed_at or subscribed_at,
                    now=now_utc,
                )
                if stream == "bars" and self._binding_is_decision_clock(deployment, binding)
                else False
            )
            open_newer_bar_pending = self._snapshot_has_only_open_newer_bar(
                binding,
                snapshot,
                processed_at=processed_at,
                now=now_utc,
                history_snapshot=(
                    cached_history if isinstance(cached_history, Mapping) else None
                ),
            )
            processing_grace_active = (
                stream == "bars"
                and latest_bar_at is None
                and pushed_at is not None
                and processed_at is not None
                and pushed_at > processed_at
                and (
                    (interval := self._timeframe_interval_delta(timeframe or ""))
                    is not None
                    and pushed_at - processed_at <= interval
                )
                and (now_utc - pushed_at).total_seconds()
                < _LIVE_PUSH_PROCESSING_GRACE_SECONDS
            )
            # A processing alert must compare the processed closed bar with
            # the latest closed bar, not with wall-clock time.  Between bar
            # closes (and during delayed broker pushes) a successfully
            # processed 5m bar naturally becomes older than five minutes.
            # Treating that age alone as "unprocessed" produced the
            # contradictory UI state where deployment.running / HOLD was
            # recorded but the subscription table claimed the same bar had
            # not been handled.
            processed_latest_bar_pending = (
                (
                    (processed_at is None or processed_at < latest_bar_at)
                    if latest_bar_at is not None
                    # A snapshot without bars has no bar timestamp to compare.
                    # Keep the existing bounded age check in that degraded
                    # diagnostic case, so a newly pushed-but-never-processed
                    # stream is still surfaced and recovered.
                    else self._bar_binding_update_due(
                        binding,
                        reference_at=processed_at
                        if processed_at is not None
                        else pushed_at or subscribed_at,
                        now=now_utc,
                    )
                )
                and not open_newer_bar_pending
                and not processing_grace_active
                and self._binding_is_decision_clock(deployment, binding)
            )
            history_update_due = self._history_snapshot_update_due(
                binding,
                cached_history if isinstance(cached_history, Mapping) else None,
                now=now_utc,
            )
            if (
                history_update_due
                and processed_at is not None
                and (live_pushed_at is None or processed_at > live_pushed_at)
                and not self._bar_binding_update_due(
                    binding,
                    reference_at=processed_at,
                    now=now_utc,
                )
            ):
                history_update_due = False
            source_update_due = (
                self._bar_binding_update_due(
                    binding,
                    reference_at=pushed_at or subscribed_at,
                    now=now_utc,
                )
                if stream == "bars"
                else False
            )
            staleness_seconds = (
                round(max(0.0, (now_utc - pushed_at).total_seconds()))
                if stream == "bars" and pushed_at is not None
                else round(max(0.0, (now_utc - subscribed_at).total_seconds()))
                if stream == "bars" and subscribed_at is not None and not has_live_push
                else None
            )
            processing_lag_seconds = (
                round(max(0.0, (now_utc - processed_at).total_seconds()))
                if stream == "bars" and processed_at is not None
                else None
            )
            if stream == "bars" and not processed_latest_bar_pending:
                processing_lag_seconds = 0
            if stream == "bars" and not market_open:
                staleness_seconds = 0
                processing_lag_seconds = 0
            occurred_at = processed_at or pushed_at or last_heartbeat_at or subscribed_at or now_utc
            severity = "info"
            event_name = "subscription.active"
            if not snapshots_available:
                severity = "warning"
                event_name = "subscription.snapshot_unavailable"
            elif stream == "bars" and not market_open:
                event_name = "subscription.market_closed"
                severity = "info"
            elif snapshot is None and not inferred_from_processed_bar:
                severity = "warning"
                event_name = "subscription.missing"
            elif stream == "bars":
                if not processed_latest_bar_pending and not history_update_due:
                    event_name = "subscription.active"
                    severity = "info"
                elif has_live_push or history_update_due:
                    severity = "warning"
                    event_name = "subscription.stale"
                elif historical_count <= 0:
                    severity = "warning"
                    event_name = "historical.bars.unavailable"
                else:
                    event_name = "historical.bars.loaded"
            status = (
                "unknown"
                if not snapshots_available
                else "idle"
                if stream == "bars" and not market_open
                else "missing"
                if snapshot is None and not inferred_from_processed_bar
                else "stale"
                if stream == "bars" and (processed_latest_bar_pending or history_update_due)
                else "active"
                if has_live_push
                else "idle"
            )
            effective_recovery_status = recovery_status
            if (
                status == "active"
                or (
                    status == "idle"
                    and stream == "bars"
                    and not market_open
                    and isinstance(snapshot, Mapping)
                    and isinstance(subscriber, Mapping)
                )
            ) and recovery_status != _SUBSCRIPTION_RECOVERY_RECOVERED:
                effective_recovery_status = _SUBSCRIPTION_RECOVERY_NONE
            reason_code: str | None = None
            if stream == "bars" and not market_open:
                reason_code = "market_closed"
                next_open_text = (
                    next_market_open_at.isoformat() if next_market_open_at else "unknown"
                )
                reason = (
                    f"{timeframe or 'bars'} 市场当前关闭，订阅延迟检查已暂停；"
                    f"将在 {next_open_text} 开市后恢复检查。"
                )
            else:
                reason = self._describe_subscription_health_reason(
                    binding=binding,
                    snapshot={} if inferred_from_processed_bar else snapshot,
                    snapshots_available=snapshots_available,
                    historical_count=historical_count,
                    has_live_push=has_live_push,
                    sibling_push_detected=bool(symbol and sibling_push_by_symbol.get(symbol)),
                    update_due=source_update_due or processed_update_due,
                    recovery_status=effective_recovery_status,
                )
                if reason is not None:
                    if not snapshots_available:
                        reason_code = "snapshot_unavailable"
                    elif snapshot is None:
                        reason_code = "subscription_missing"
                    elif historical_count <= 0 and not has_live_push:
                        reason_code = "history_unavailable_no_push"
                    elif historical_count > 0 and not has_live_push:
                        reason_code = "history_loaded_no_push"
            if reason is None and stream == "bars" and history_update_due:
                reason_code = "history_cache_stale"
                last_bar_at = (
                    cached_history.get("lastBarAt")
                    if isinstance(cached_history, Mapping)
                    else None
                )
                reason = (
                    f"{timeframe or 'bars'} 的历史缓存最新 bar 停在 {last_bar_at or 'unknown'}；"
                    "策略运行会从 market-data 历史接口刷新输入。若持续如此，请检查实时 bar 流。"
                )
            if (
                reason is None
                and stream == "bars"
                and processed_latest_bar_pending
                and has_live_push
            ):
                reason_code = "live_push_unprocessed"
                reason = (
                    f"{timeframe or 'bars'} 已收到 market-data 实时 push，"
                    "但 deployment 尚未处理到最新 bar；系统会唤醒运行循环补跑。"
                )
            summaries.append(
                {
                    "id": deployment_id * 1_000_000_000 + 100_000 + index,
                    "package_id": int(deployment.get("package_id") or 0) or None,
                    "version_id": int(deployment.get("version_id") or 0) or None,
                    "deployment_id": deployment_id,
                    "run_id": deployment.get("run_id"),
                    "event_scope": "runtime",
                    "event_type": "subscription",
                    "event_name": event_name,
                    "trace_type": "subscription_state",
                    "trace_id": f"{deployment_id}:{canonical_id or requested_subscription_id or 'subscription'}:state",
                    "node_id": None,
                    "order_id": None,
                    "position_group_id": None,
                    "correlation_id": None,
                    "severity": severity,
                    "payload": {
                        "subscriptionId": canonical_id,
                        "requestedSubscriptionId": requested_subscription_id,
                        "symbol": symbol or None,
                        "stream": stream or None,
                        "timeframe": timeframe,
                        "historyLookback": binding.get("historyLookback"),
                        "historicalBarCount": historical_count,
                        "firstBarAt": (
                            historical_bars[0].get("timestamp")
                            if historical_bars
                            else cached_history.get("firstBarAt")
                            if isinstance(cached_history, Mapping)
                            else None
                        ),
                        "lastBarAt": (
                            historical_bars[-1].get("timestamp")
                            if historical_bars
                            else cached_history.get("lastBarAt")
                            if isinstance(cached_history, Mapping)
                            else None
                        ),
                        "subscribedAt": subscribed_at.isoformat() if subscribed_at else None,
                        "lastPushedAt": pushed_at.isoformat() if pushed_at else None,
                        "lastProcessedBarAt": processed_at.isoformat() if processed_at else None,
                        "stalenessSeconds": staleness_seconds,
                        "processingLagSeconds": processing_lag_seconds,
                        "sourceUpdateDue": source_update_due,
                        "processedUpdateDue": processed_latest_bar_pending,
                        "historyUpdateDue": history_update_due,
                        "openNewerBarPending": open_newer_bar_pending,
                        "processingGraceActive": processing_grace_active,
                        "marketOpen": market_open if stream == "bars" else None,
                        "nextMarketOpenAt": (
                            next_market_open_at.isoformat()
                            if next_market_open_at is not None
                            else None
                        ),
                        "status": status,
                        "reasonCode": reason_code,
                        "reason": reason,
                        "recoveryStatus": effective_recovery_status,
                        "recoveryReason": (
                            recovery_state.get("reason")
                            if effective_recovery_status != _SUBSCRIPTION_RECOVERY_NONE
                            else None
                        ),
                        "recoveryUpdatedAt": (
                            recovery_state.get("updatedAt")
                            if effective_recovery_status != _SUBSCRIPTION_RECOVERY_NONE
                            else None
                        ),
                        "recoveryNextAllowedAt": (
                            recovery_state.get("nextAllowedAt")
                            if effective_recovery_status != _SUBSCRIPTION_RECOVERY_NONE
                            else None
                        ),
                        "recoveryMessage": (
                            recovery_state.get("message")
                            if effective_recovery_status != _SUBSCRIPTION_RECOVERY_NONE
                            else None
                        ),
                        "inferredFromProcessedBar": inferred_from_processed_bar,
                    },
                    "occurred_at": occurred_at.isoformat(),
                }
            )
        return summaries

    async def _wake_runtime_for_unprocessed_live_pushes(
        self,
        deployment: Mapping[str, Any],
        live_rows: Sequence[Mapping[str, Any]],
    ) -> bool:
        if str(deployment.get("status") or "").strip().lower() != "running":
            return False
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return False
        should_wake = False
        for row in live_rows:
            payload = row.get("payload")
            if not isinstance(payload, Mapping):
                continue
            if str(payload.get("stream") or "").strip().lower() != "bars":
                continue
            if str(payload.get("status") or "").strip().lower() != "stale":
                continue
            if self._parse_datetime(payload.get("lastPushedAt")) is None:
                continue
            if payload.get("processedUpdateDue") is not True:
                continue
            should_wake = True
            break
        if not should_wake:
            return False
        now = datetime.now(timezone.utc)
        last_recovery_at = self._deployment_unprocessed_live_push_recovery_at.get(
            deployment_id
        )
        recovery_due = (
            last_recovery_at is None
            or (
                now - last_recovery_at
            ).total_seconds()
            >= _UNPROCESSED_LIVE_PUSH_RUNTIME_RECOVERY_COOLDOWN_SECONDS
        )
        if not recovery_due:
            return False
        await self._ensure_runtime_task(deployment_id)
        self._deployment_unprocessed_live_push_recovery_at[deployment_id] = now
        run_lock = self._deployment_run_locks.setdefault(deployment_id, asyncio.Lock())
        if run_lock.locked():
            self._wake_deployment_runtime(deployment_id)
            return True
        try:
            async with run_lock:
                await self._run_deployment_once(deployment_id)
        except asyncio.CancelledError:
            raise
        except (MarketDataServiceResponseError, MarketDataServiceUnavailable) as exc:
            if not self._is_recoverable_runtime_error(exc):
                raise
            await self._record_recoverable_runtime_error(deployment, exc)
        except Exception:
            LOGGER.exception(
                "Failed to run Strategy Spec deployment %s while recovering unprocessed live push",
                deployment_id,
            )
        return True

    @staticmethod
    def _subscription_ids_for_runtime_event(row: Mapping[str, Any]) -> set[str]:
        payload = row.get("payload")
        if not isinstance(payload, Mapping):
            return set()
        ids: set[str] = set()
        for key in ("subscriptionId", "subscription_id", "requestedSubscriptionId"):
            value = str(payload.get(key) or "").strip()
            if value:
                ids.add(value)
        return ids

    @classmethod
    def _filter_subscription_rows_shadowed_by_live_state(
        cls,
        rows: list[dict[str, Any]],
        *,
        live_rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        live_subscription_ids: set[str] = set()
        for row in live_rows:
            payload = row.get("payload")
            if not isinstance(payload, Mapping):
                continue
            live_status = str(payload.get("status") or "").strip().lower()
            if live_status not in {"active", "unknown"}:
                continue
            live_subscription_ids.update(cls._subscription_ids_for_runtime_event(row))
        if not live_subscription_ids:
            return rows
        return [
            row
            for row in rows
            if not (
                str(row.get("event_type") or "").strip().lower() == "subscription"
                and str(row.get("event_name") or "").strip().lower()
                != "subscription.start_failed"
                and cls._subscription_ids_for_runtime_event(row) & live_subscription_ids
            )
        ]

    @classmethod
    def _filter_subscription_failures_shadowed_by_success(
        cls,
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        latest_success_by_id: dict[str, datetime] = {}
        for row in rows:
            event_name = str(row.get("event_name") or "").strip().lower()
            if event_name not in {
                "subscription.started",
                "subscription.active",
                "historical.bars.loaded",
            }:
                continue
            occurred_at = cls._parse_datetime(row.get("occurred_at"))
            if occurred_at is None:
                continue
            for subscription_id in cls._subscription_ids_for_runtime_event(row):
                current = latest_success_by_id.get(subscription_id)
                if current is None or occurred_at > current:
                    latest_success_by_id[subscription_id] = occurred_at
        if not latest_success_by_id:
            return rows
        filtered: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("event_name") or "").strip().lower() != "subscription.start_failed":
                filtered.append(row)
                continue
            occurred_at = cls._parse_datetime(row.get("occurred_at"))
            if occurred_at is None:
                filtered.append(row)
                continue
            if any(
                latest_success_by_id.get(subscription_id) is not None
                and latest_success_by_id[subscription_id] > occurred_at
                for subscription_id in cls._subscription_ids_for_runtime_event(row)
            ):
                continue
            filtered.append(row)
        return filtered

    @classmethod
    def _limit_subscription_rows_preserving_live_state(
        cls,
        rows: list[dict[str, Any]],
        *,
        live_rows: list[dict[str, Any]],
        limit: int,
    ) -> list[dict[str, Any]]:
        latest_rows = list(rows[:limit])
        included_ids = {row.get("id") for row in latest_rows}
        missing_live_rows = [
            row for row in live_rows if row.get("id") not in included_ids
        ]
        if not missing_live_rows:
            return latest_rows
        return cls._sort_runtime_events_desc([*latest_rows, *missing_live_rows])

    def _trigger_missing_market_data_subscription_recovery(
        self,
        deployment: dict[str, Any],
        *,
        snapshots: Mapping[str, Mapping[str, Any]],
        history_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> str:
        if self._market_data_client is None:
            return _SUBSCRIPTION_RECOVERY_NONE
        if str(deployment.get("status") or "").strip().lower() != "running":
            return _SUBSCRIPTION_RECOVERY_NONE
        now = datetime.now(timezone.utc)
        bindings = [
            binding
            for binding in list(deployment.get("subscription_bindings") or [])
            if isinstance(binding, Mapping)
        ]
        bar_bindings = [
            binding
            for binding in bindings
            if str(binding.get("stream") or "").strip().lower() == "bars"
        ]
        if bar_bindings and all(
            not self._bar_binding_market_window(binding, now=now)[0]
            for binding in bar_bindings
        ):
            return _SUBSCRIPTION_RECOVERY_NONE
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return _SUBSCRIPTION_RECOVERY_NONE
        recoverable = self._recoverable_market_data_subscription_bindings(
            deployment,
            subscription_bindings=[dict(binding) for binding in bindings],
            snapshots=snapshots,
            history_snapshots=history_snapshots,
        )
        if not recoverable:
            return _SUBSCRIPTION_RECOVERY_NONE
        missing_ids = {
            self._canonical_market_data_subscription_id(binding)
            for binding in self._missing_market_data_subscription_bindings(
                deployment,
                subscription_bindings=recoverable,
                snapshots=snapshots,
            )
        }
        return self._queue_market_data_subscription_recovery(
            deployment,
            bypass_cooldown=False,
            force_existing=any(
                self._canonical_market_data_subscription_id(binding) not in missing_ids
                for binding in self._recoverable_market_data_subscription_bindings(
                    deployment, subscription_bindings=recoverable,
                    snapshots=snapshots, history_snapshots={},
                )
            ),
            subscription_ids=[
                subscription_id
                for binding in recoverable
                for subscription_id in [
                    self._canonical_market_data_subscription_id(binding)
                ]
                if subscription_id
            ],
        )

    def _queue_market_data_subscription_recovery(
        self,
        deployment: Mapping[str, Any],
        *,
        bypass_cooldown: bool = False,
        force_existing: bool = True,
        subscription_ids: Iterable[str] | None = None,
    ) -> str:
        runtime_state = deployment.get("runtime_state")
        if isinstance(runtime_state, Mapping):
            blocking_error = runtime_state.get(_RUNTIME_BLOCKING_ERROR_STATE_KEY)
            if (
                isinstance(blocking_error, Mapping)
                and int(blocking_error.get("versionId") or 0)
                == int(deployment.get("version_id") or 0)
            ):
                return _SUBSCRIPTION_RECOVERY_NONE
        if self._market_data_client is None:
            return _SUBSCRIPTION_RECOVERY_NONE
        deployment_id = int(deployment.get("deployment_id") or 0)
        if deployment_id <= 0:
            return _SUBSCRIPTION_RECOVERY_NONE
        all_subscription_ids: list[str] = []
        for binding in list(deployment.get("subscription_bindings") or []):
            if isinstance(binding, Mapping):
                subscription_id = self._canonical_market_data_subscription_id(binding)
                if subscription_id and subscription_id not in all_subscription_ids:
                    all_subscription_ids.append(subscription_id)
        requested_subscription_ids = {
            str(subscription_id).strip()
            for subscription_id in (subscription_ids or [])
            if str(subscription_id).strip()
        }
        effective_subscription_ids = []
        for binding in list(deployment.get("subscription_bindings") or []):
            if not isinstance(binding, Mapping):
                continue
            canonical_id = self._canonical_market_data_subscription_id(binding)
            if not canonical_id:
                continue
            if requested_subscription_ids and not (
                requested_subscription_ids
                & set(self._candidate_market_data_subscription_ids(binding))
            ):
                continue
            if canonical_id not in effective_subscription_ids:
                effective_subscription_ids.append(canonical_id)
        if requested_subscription_ids and all_subscription_ids and not effective_subscription_ids:
            LOGGER.warning(
                "Skipping Strategy Spec subscription recovery because requested subscriptions do not match deployment bindings",
                extra={
                    "deployment_id": deployment_id,
                    "requested_subscription_ids": sorted(requested_subscription_ids),
                },
            )
            return _SUBSCRIPTION_RECOVERY_NONE
        existing = self._subscription_recovery_tasks.get(deployment_id)
        if existing is not None and not existing.done():
            if force_existing:
                self._subscription_recovery_force_existing[deployment_id] = True
            self._subscription_recovery_subscription_ids.setdefault(
                deployment_id,
                set(),
            ).update(effective_subscription_ids)
            current_recovery = self._subscription_recovery_state_for_deployment(deployment)
            state = self._subscription_recovery_payload(
                status=_SUBSCRIPTION_RECOVERY_IN_PROGRESS,
                reason="recovery_task_already_running",
                subscription_ids=sorted(
                    self._subscription_recovery_subscription_ids[deployment_id]
                ),
                next_allowed_at=self._parse_datetime(current_recovery.get("nextAllowedAt")),
                attempt_count=self._coerce_int(current_recovery.get("attemptCount")) or 0,
            )
            self._set_subscription_recovery_state_memory(deployment_id, state)
            return _SUBSCRIPTION_RECOVERY_IN_PROGRESS
        now = datetime.now(timezone.utc)
        cooldown_seconds = self._market_data_subscription_recovery_interval_seconds(
            deployment
        )
        persisted_recovery = self._subscription_recovery_state_for_deployment(
            deployment
        )
        persisted_next_allowed_at = self._parse_datetime(
            persisted_recovery.get("nextAllowedAt")
            or persisted_recovery.get("next_allowed_at")
        )
        if (
            not bypass_cooldown
            and persisted_next_allowed_at is not None
            and now < persisted_next_allowed_at
        ):
            state = self._subscription_recovery_payload(
                status=_SUBSCRIPTION_RECOVERY_SKIPPED_BY_COOLDOWN,
                reason="persisted_recovery_cooldown_active",
                subscription_ids=effective_subscription_ids,
                cooldown_seconds=max(
                    1.0,
                    (persisted_next_allowed_at - now).total_seconds(),
                ),
                next_allowed_at=persisted_next_allowed_at,
                attempt_count=self._coerce_int(persisted_recovery.get("attemptCount")) or 0,
            )
            self._set_subscription_recovery_state_memory(deployment_id, state)
            return _SUBSCRIPTION_RECOVERY_SKIPPED_BY_COOLDOWN
        last_queued_at = self._subscription_recovery_queued_at.get(deployment_id)
        if not bypass_cooldown and last_queued_at is not None:
            elapsed = (now - last_queued_at).total_seconds()
            if elapsed < cooldown_seconds:
                next_allowed_at = last_queued_at + timedelta(seconds=cooldown_seconds)
                state = self._subscription_recovery_payload(
                    status=_SUBSCRIPTION_RECOVERY_SKIPPED_BY_COOLDOWN,
                    reason="recovery_cooldown_active",
                    subscription_ids=effective_subscription_ids,
                    cooldown_seconds=cooldown_seconds,
                    next_allowed_at=next_allowed_at,
                    attempt_count=self._coerce_int(persisted_recovery.get("attemptCount")) or 0,
                )
                self._set_subscription_recovery_state_memory(deployment_id, state)
                return _SUBSCRIPTION_RECOVERY_SKIPPED_BY_COOLDOWN
        self._subscription_recovery_queued_at[deployment_id] = now
        self._subscription_recovery_force_existing[deployment_id] = bool(force_existing)
        self._subscription_recovery_subscription_ids[deployment_id] = set(
            effective_subscription_ids
        )
        state = self._subscription_recovery_payload(
            status=_SUBSCRIPTION_RECOVERY_QUEUED,
            reason="missing_or_stale_subscription",
            subscription_ids=effective_subscription_ids,
            cooldown_seconds=cooldown_seconds,
            attempt_count=self._coerce_int(persisted_recovery.get("attemptCount")) or 0,
        )
        self._set_subscription_recovery_state_memory(deployment_id, state)
        LOGGER.warning(
            "Queueing recovery for Strategy Spec market-data subscriptions for deployment %s",
            deployment_id,
            extra={
                "deployment_id": deployment_id,
                "cooldown_seconds": cooldown_seconds,
            },
        )
        task = asyncio.create_task(
            self._recover_missing_market_data_subscriptions(deployment_id),
            name=f"strategy-spec-subscription-recovery-{deployment_id}",
        )
        self._subscription_recovery_tasks[deployment_id] = task

        def _forget_completed_subscription_recovery(completed: asyncio.Task[None]) -> None:
            if self._subscription_recovery_tasks.get(deployment_id) is completed:
                self._subscription_recovery_tasks.pop(deployment_id, None)

        task.add_done_callback(_forget_completed_subscription_recovery)
        return _SUBSCRIPTION_RECOVERY_QUEUED

    @classmethod
    def _market_data_subscription_recovery_interval_seconds(
        cls,
        deployment: Mapping[str, Any],
    ) -> float:
        intervals: list[float] = []
        for binding in list(deployment.get("subscription_bindings") or []):
            if not isinstance(binding, Mapping):
                continue
            if str(binding.get("stream") or "").strip().lower() != "bars":
                continue
            seconds = cls._subscription_timeframe_seconds(
                str(binding.get("timeframe") or "").strip()
            )
            if seconds is not None:
                intervals.append(seconds)
        if not intervals:
            return _MARKET_DATA_SUBSCRIPTION_REENSURE_INTERVAL_SECONDS
        return max(
            _MARKET_DATA_SUBSCRIPTION_RECOVERY_MIN_SECONDS,
            min(
                _MARKET_DATA_SUBSCRIPTION_RECOVERY_MAX_SECONDS,
                min(intervals) * _MARKET_DATA_SUBSCRIPTION_RECOVERY_INTERVAL_FACTOR,
            ),
        )

    @staticmethod
    def _subscription_timeframe_seconds(value: str) -> float | None:
        token = value.strip().lower().removeprefix("bar_")
        if len(token) < 2:
            return None
        unit = token[-1]
        try:
            amount = int(token[:-1])
        except ValueError:
            return None
        if amount <= 0:
            return None
        factor = {
            "s": 1,
            "m": 60,
            "h": 3600,
            "d": 86400,
            "w": 604800,
        }.get(unit)
        if factor is None:
            return None
        return float(amount * factor)

    async def _recover_missing_market_data_subscriptions(self, deployment_id: int) -> None:
        try:
            await asyncio.sleep(0.05)
            force_existing = self._subscription_recovery_force_existing.pop(
                deployment_id,
                True,
            )
            requested_subscription_ids = self._subscription_recovery_subscription_ids.pop(
                deployment_id,
                set(),
            )
            deployment = await self.repository.get_deployment(deployment_id)
            if deployment is None:
                return
            if str(deployment.get("status") or "").strip().lower() != "running":
                return
            all_subscription_bindings = list(deployment.get("subscription_bindings") or [])
            subscription_bindings = [
                binding
                for binding in all_subscription_bindings
                if isinstance(binding, Mapping)
                and (
                    not requested_subscription_ids
                    or self._canonical_market_data_subscription_id(binding)
                    in requested_subscription_ids
                )
            ]
            subscription_ids = [
                subscription_id
                for binding in subscription_bindings
                if isinstance(binding, Mapping)
                for subscription_id in [self._canonical_market_data_subscription_id(binding)]
                if subscription_id
            ]
            previous_recovery = self._subscription_recovery_state_for_deployment(deployment)
            attempt_count = (
                self._coerce_int(previous_recovery.get("attemptCount")) or 0
            ) + 1
            base_cooldown_seconds = max(
                _MARKET_DATA_SUBSCRIPTION_RECOVERY_MIN_SECONDS,
                self._market_data_subscription_recovery_interval_seconds(deployment),
            )
            cooldown_seconds = min(
                _MARKET_DATA_SUBSCRIPTION_RECOVERY_MAX_SECONDS,
                base_cooldown_seconds * (2 ** min(attempt_count - 1, 8)),
            )
            next_allowed_at = datetime.now(timezone.utc) + timedelta(
                seconds=cooldown_seconds
            )
            deployment = await self._persist_subscription_recovery_state(
                deployment,
                self._subscription_recovery_payload(
                    status=_SUBSCRIPTION_RECOVERY_IN_PROGRESS,
                    reason="recovery_task_started",
                    subscription_ids=subscription_ids,
                    cooldown_seconds=cooldown_seconds,
                    next_allowed_at=next_allowed_at,
                    attempt_count=attempt_count,
                ),
            )
            snapshots = await self._load_market_data_subscription_snapshots_for_bindings(
                subscription_bindings,
                owner_id=self._deployment_owner_id(deployment_id),
                cache_ttl_seconds=None,
            )
            if snapshots is None:
                LOGGER.warning(
                    "Recovering Strategy Spec market-data subscriptions without snapshots because snapshot loading is unavailable",
                    extra={"deployment_id": deployment_id},
                )
                await self._ensure_market_data_subscriptions(
                    deployment,
                    raise_on_failure=True,
                    collect_history_snapshot=False,
                    force=False,
                    wait_for_history_warm=False,
                    target_subscription_ids=subscription_ids,
                )
                latest = await self.repository.get_deployment(deployment_id) or deployment
                await self._persist_subscription_recovery_state(
                    latest,
                    self._subscription_recovery_payload(
                        status=_SUBSCRIPTION_RECOVERY_IN_PROGRESS,
                        reason="forced_recovery_requested_without_snapshot",
                        subscription_ids=subscription_ids,
                        cooldown_seconds=cooldown_seconds,
                        next_allowed_at=next_allowed_at,
                        attempt_count=attempt_count,
                    ),
                )
                await self._wait_and_wake_deployment_runtime_for_pending_cached_bars(
                    latest,
                    subscription_ids=subscription_ids,
                )
                return
            history_snapshots = await self._load_cached_history_snapshots(
                deployment,
                snapshots=snapshots,
            )
            targeted_deployment = {
                **deployment,
                "subscription_bindings": subscription_bindings,
            }
            repair_range = getattr(self._market_data_client, "repair_history_cache_range", None)
            source_current = not self._recoverable_market_data_subscription_bindings(
                targeted_deployment, subscription_bindings=subscription_bindings,
                snapshots=snapshots, history_snapshots={},
            )
            if not force_existing and source_current and callable(repair_range):
                repaired = []
                now = datetime.now(timezone.utc)
                for binding in subscription_bindings:
                    sid = self._canonical_market_data_subscription_id(binding)
                    interval = self._timeframe_interval_delta(str(binding.get("timeframe") or ""))
                    calendar_binding = self._binding_with_recovery_calendar(
                        binding, self._market_data_snapshot_for_binding(binding, snapshots=snapshots),
                        owner_id=self._deployment_owner_id(deployment_id),
                    )
                    if (interval is None or interval > timedelta(hours=1)
                            or not self._history_snapshot_update_due(calendar_binding, history_snapshots.get(sid), now=now)):
                        continue
                    seconds = interval.total_seconds()
                    end_at = datetime.fromtimestamp(int(now.timestamp() // seconds) * seconds, timezone.utc)
                    await repair_range({"symbol":binding["symbol"], "timeframes":[binding["timeframe"]],
                        "start":(end_at-interval).isoformat(), "end":end_at.isoformat()})
                    repaired.append(sid)
                if repaired:
                    await self._persist_subscription_recovery_state(deployment,
                        self._subscription_recovery_payload(status=_SUBSCRIPTION_RECOVERY_IN_PROGRESS,
                            reason="history_range_repair_requested", subscription_ids=repaired,
                            cooldown_seconds=cooldown_seconds, next_allowed_at=next_allowed_at, attempt_count=attempt_count))
                    return
            if not (
                force_existing and self._recoverable_market_data_subscription_bindings(
                    targeted_deployment,
                    subscription_bindings=subscription_bindings,
                    snapshots=snapshots,
                    history_snapshots=history_snapshots,
                )
            ) and self._deployment_market_data_subscriptions_current(
                targeted_deployment,
                snapshots=snapshots,
                history_snapshots=history_snapshots,
            ):
                if not await self._ensure_workflow_history_coverage(deployment):
                    await self._persist_subscription_recovery_state(
                        deployment,
                        self._subscription_recovery_payload(
                            status=_SUBSCRIPTION_RECOVERY_IN_PROGRESS,
                            reason="feature_history_warm_requested_waiting_for_coverage",
                            subscription_ids=subscription_ids,
                            cooldown_seconds=cooldown_seconds,
                            next_allowed_at=next_allowed_at,
                            attempt_count=attempt_count,
                        ),
                    )
                    await self._wait_and_wake_deployment_runtime_for_pending_cached_bars(
                        deployment, subscription_ids=subscription_ids
                    )
                    return
                deployment = await self._mark_market_data_subscriptions_ensured(
                    deployment,
                    subscription_bindings=[
                        dict(item)
                        for item in all_subscription_bindings
                        if isinstance(item, Mapping)
                    ],
                )
                await self._persist_subscription_recovery_state(
                    deployment,
                    self._subscription_recovery_payload(
                        status=_SUBSCRIPTION_RECOVERY_RECOVERED,
                        reason="subscriptions_already_current",
                        subscription_ids=subscription_ids,
                    ),
                )
                await self._wake_deployment_runtime_for_pending_cached_bars(deployment)
                return
            deployment = await self._ensure_market_data_subscriptions(
                deployment,
                raise_on_failure=True,
                collect_history_snapshot=False,
                force=force_existing,
                wait_for_history_warm=False,
                target_subscription_ids=subscription_ids,
            )
            await self._persist_subscription_recovery_state(
                deployment,
                self._subscription_recovery_payload(
                    status=_SUBSCRIPTION_RECOVERY_IN_PROGRESS,
                    reason=(
                        "subscription_restart_requested_waiting_for_data"
                        if force_existing
                        else "missing_subscription_attach_requested_waiting_for_data"
                    ),
                    subscription_ids=subscription_ids,
                    cooldown_seconds=cooldown_seconds,
                    next_allowed_at=next_allowed_at,
                    attempt_count=attempt_count,
                ),
            )
            await self._wait_and_wake_deployment_runtime_for_pending_cached_bars(
                deployment,
                subscription_ids=subscription_ids,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            latest = await self.repository.get_deployment(deployment_id)
            if latest is not None:
                subscription_bindings = list(latest.get("subscription_bindings") or [])
                subscription_ids = [
                    subscription_id
                    for binding in subscription_bindings
                    if isinstance(binding, Mapping)
                    for subscription_id in [self._canonical_market_data_subscription_id(binding)]
                    if subscription_id
                ]
                previous_recovery = self._subscription_recovery_state_for_deployment(latest)
                previous_attempt_count = self._coerce_int(
                    previous_recovery.get("attemptCount")
                ) or 0
                attempt_count = max(1, previous_attempt_count)
                base_cooldown_seconds = max(
                    _MARKET_DATA_SUBSCRIPTION_RECOVERY_MIN_SECONDS,
                    self._market_data_subscription_recovery_interval_seconds(latest),
                )
                cooldown_seconds = min(
                    _MARKET_DATA_SUBSCRIPTION_RECOVERY_MAX_SECONDS,
                    base_cooldown_seconds * (2 ** min(attempt_count - 1, 8)),
                )
                next_allowed_at = datetime.now(timezone.utc) + timedelta(
                    seconds=cooldown_seconds
                )
                await self._persist_subscription_recovery_state(
                    latest,
                    self._subscription_recovery_payload(
                        status=_SUBSCRIPTION_RECOVERY_START_FAILED,
                        reason="recovery_task_failed",
                        subscription_ids=subscription_ids,
                        cooldown_seconds=cooldown_seconds,
                        next_allowed_at=next_allowed_at,
                        message=str(exc),
                        attempt_count=attempt_count,
                    ),
                )
                await self.repository.record_event(
                    package_id=int(latest.get("package_id") or 0),
                    version_id=int(latest.get("version_id") or 0),
                    deployment_id=deployment_id,
                    run_id=latest.get("run_id"),
                    event_scope="runtime",
                    event_type="subscription",
                    event_name="subscription.start_failed",
                    trace_type="subscription_recovery",
                    trace_id=f"{deployment_id}:subscription-recovery:failed",
                    severity="error",
                    payload={
                        "subscriptionId": subscription_ids[0] if subscription_ids else None,
                        "subscriptionIds": subscription_ids,
                        "recoveryStatus": _SUBSCRIPTION_RECOVERY_START_FAILED,
                        "message": str(exc),
                    },
                    occurred_at=datetime.now(timezone.utc).isoformat(),
                )
            LOGGER.exception(
                "Failed to recover missing Strategy Spec market-data subscriptions for deployment %s",
                deployment_id,
            )

    async def get_runtime_log_groups(
        self,
        deployment_id: int,
        *,
        limit: int = 4,
        recover_market_data: bool = False,
        load_history_snapshots: bool = True,
        compact_payload: bool = True,
    ) -> StrategySpecRuntimeLogGroupsResponse:
        normalized_limit = max(1, min(int(limit), 20))
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError(deployment_id)
        # Runtime log reads are observational. They must never start or recover
        # subscriptions, wake a workflow, or otherwise mutate runtime state.
        # Keep the legacy query argument for wire compatibility only.
        del recover_market_data
        # Subscription diagnostics are a lightweight, read-only snapshot and
        # must remain available even when callers intentionally skip Redis
        # history inspection. Conflating the two made detail/runtime-log GETs
        # report every live stream as missing.
        should_load_subscription_snapshots = (
            str(deployment.get("status") or "") == "running"
        )
        group_fetch_limit = max(normalized_limit, _RUNTIME_LOG_GROUP_FETCH_LIMIT)
        runtime_event_tasks = (
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                event_type="subscription",
                limit=group_fetch_limit,
            ),
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                event_type="deployment",
                limit=group_fetch_limit,
            ),
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                event_type="runtime",
                limit=group_fetch_limit,
            ),
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                event_type="signal",
                limit=group_fetch_limit,
            ),
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                event_type="risk",
                limit=group_fetch_limit,
            ),
            self.repository.list_runtime_events(
                deployment_id=deployment_id,
                event_type="order",
                limit=group_fetch_limit,
            ),
        )
        runtime_events_future = asyncio.gather(*runtime_event_tasks)
        loaded_subscription_snapshots = (
            await self._load_market_data_subscription_snapshots_for_bindings(
                list(deployment.get("subscription_bindings") or []),
                owner_id=self._deployment_owner_id(int(deployment.get("deployment_id") or 0)),
                cache_ttl_seconds=60.0,
            )
            if should_load_subscription_snapshots
            else {}
        )
        subscription_snapshots = loaded_subscription_snapshots or {}
        subscription_snapshots_available = loaded_subscription_snapshots is not None
        history_snapshots = (
            await self._load_cached_history_snapshots(
                deployment,
                snapshots=subscription_snapshots,
            )
            if str(deployment.get("status") or "") == "running"
            and subscription_snapshots_available
            and load_history_snapshots
            else {}
        )
        (
            subscription_rows,
            deployment_rows,
            runtime_rows,
            signal_rows,
            risk_rows,
            order_rows,
        ) = await runtime_events_future
        # Older releases stored trade-signal node outputs only as runtime
        # events. Surface those existing observations without rewriting history
        # or promoting them into executable signal.generated events.
        signal_rows = self._sort_runtime_events_desc([
            *signal_rows,
            *[
                row for row in runtime_rows
                if str(row.get("event_name") or "") == "workflow.node_completed"
                and isinstance(row.get("payload"), Mapping)
                and str(row["payload"].get("nodeType") or "") == "execution.trade_signal_batch"
            ],
        ])
        live_subscription_rows = (
            self._build_live_subscription_summaries(
                deployment,
                snapshots=subscription_snapshots,
                snapshots_available=subscription_snapshots_available,
                history_snapshots=history_snapshots,
            )
            if str(deployment.get("status") or "") == "running"
            else []
        )
        if live_subscription_rows:
            subscription_rows = self._filter_subscription_rows_shadowed_by_live_state(
                subscription_rows,
                live_rows=live_subscription_rows,
            )
            subscription_rows = self._sort_runtime_events_desc(
                [*live_subscription_rows, *subscription_rows]
            )
        subscription_rows = self._filter_subscription_failures_shadowed_by_success(
            subscription_rows
        )
        subscription_response_rows = self._limit_subscription_rows_preserving_live_state(
            subscription_rows,
            live_rows=live_subscription_rows,
            limit=normalized_limit,
        )

        processing_rows = self._sort_runtime_events_desc(
            [
                *[row for row in deployment_rows if not self._is_runtime_heartbeat_event(row)],
                *runtime_rows,
            ]
        )
        risk_rows = self._prefer_runtime_business_risk_rows(risk_rows)
        if str(deployment.get("status") or "") == "running":
            latest_heartbeat_at = self._parse_datetime(deployment.get("last_heartbeat_at"))
            if latest_heartbeat_at is not None:
                processing_rows = [
                    row
                    for row in processing_rows
                    if not (
                        str(row.get("event_name") or "").strip().lower()
                        == "strategy_spec.runtime.recoverable_error"
                        and (
                            self._parse_datetime(row.get("occurred_at"))
                            or datetime.min.replace(tzinfo=timezone.utc)
                        )
                        < latest_heartbeat_at
                    )
                ]
            latest_processing_at = None
            if processing_rows:
                latest_processing_at = self._parse_datetime(processing_rows[0].get("occurred_at"))
            if latest_heartbeat_at is not None and (
                latest_processing_at is None or latest_heartbeat_at > latest_processing_at
            ):
                running_summary = self._build_running_processing_summary(deployment)
                if running_summary is not None:
                    processing_rows = self._sort_runtime_events_desc(
                        [running_summary, *processing_rows]
                    )
        processing_rows = processing_rows[:normalized_limit]

        processing_rows = [
            self._sanitize_runtime_log_event_row(row) for row in processing_rows
        ]
        signal_rows = [
            self._sanitize_runtime_log_event_row(row) for row in signal_rows
        ]

        if compact_payload:
            subscription_response_rows = [
                self._compact_runtime_event_row(row) for row in subscription_response_rows
            ]
            processing_rows = [self._compact_runtime_event_row(row) for row in processing_rows]
            signal_rows = [self._compact_runtime_event_row(row) for row in signal_rows]
            risk_rows = [self._compact_runtime_event_row(row) for row in risk_rows]
            order_rows = [self._compact_runtime_event_row(row) for row in order_rows]

        return StrategySpecRuntimeLogGroupsResponse(
            subscription=[
                StrategySpecRuntimeEventSummary.model_validate(row)
                for row in subscription_response_rows
            ],
            processing=[
                StrategySpecRuntimeEventSummary.model_validate(row)
                for row in processing_rows
            ],
            signal=[
                StrategySpecRuntimeEventSummary.model_validate(row)
                for row in signal_rows[:normalized_limit]
            ],
            risk=[
                StrategySpecRuntimeEventSummary.model_validate(row)
                for row in risk_rows[:normalized_limit]
            ],
            order=[
                StrategySpecRuntimeEventSummary.model_validate(row)
                for row in order_rows[:normalized_limit]
            ],
        )

    @staticmethod
    def _prefer_runtime_business_risk_rows(
        rows: Sequence[Mapping[str, Any]],
    ) -> list[Mapping[str, Any]]:
        maintenance_events = {
            "spec_runtime.registered",
            "spec_runtime.unregistered",
        }
        business_rows = [
            row
            for row in rows
            if str(row.get("event_name") or "").strip().lower() not in maintenance_events
        ]
        return business_rows or list(rows)

    @classmethod
    def _compact_runtime_event_row(cls, row: Mapping[str, Any]) -> dict[str, Any]:
        compacted = dict(row)
        payload = row.get("payload")
        if isinstance(payload, Mapping):
            focused_payload = cls._focused_signal_event_payload(row, payload)
            compacted["payload"] = (
                focused_payload
                if focused_payload is not None
                else cls._compact_runtime_event_payload(
                    str(row.get("event_type") or ""),
                    payload,
                )
            )
        else:
            compacted["payload"] = {}
        return compacted

    @classmethod
    def _sanitize_runtime_log_event_row(
        cls,
        row: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        payload = row.get("payload")
        if not isinstance(payload, Mapping):
            return row
        focused_payload = cls._focused_signal_event_payload(row, payload)
        if focused_payload is None:
            return row
        sanitized = dict(row)
        sanitized["payload"] = focused_payload
        return sanitized

    @classmethod
    def _focused_signal_event_payload(
        cls,
        row: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        event_name = str(row.get("event_name") or "").strip().lower()
        node_id = str(payload.get("nodeId") or row.get("node_id") or "").strip()
        node_type = str(payload.get("nodeType") or "").strip().lower()
        is_trade_signal_node = event_name == "workflow.node_completed" and (
            node_id == "execution_trade_signal_batch"
            or node_type == "execution.trade_signal_batch"
        )
        is_not_generated = event_name == "signal.not_generated"
        if not is_trade_signal_node and not is_not_generated:
            return None

        summary = payload.get("summary")
        decision = payload.get("decision")
        sources = [
            source
            for source in (payload, summary, decision)
            if isinstance(source, Mapping)
        ]
        fields = [
            ("action", ("action",)),
            ("reason", ("reason",)),
            ("symbol", ("symbol",)),
            ("confidence", ("confidence",)),
            ("entryPrice", ("entryPrice",)),
            ("signalCount", ("signalCount", "signals")),
            (
                "nodeId" if is_trade_signal_node else "workflowId",
                ("nodeId",) if is_trade_signal_node else ("workflowId",),
            ),
            *((("nodeType", ("nodeType",)),) if is_trade_signal_node else ()),
            ("timestamp", ("timestamp",)),
            ("decisionMeta", ("decisionMeta",)),
        ]
        focused: dict[str, Any] = {}
        for output_key, aliases in fields:
            found = False
            for alias in aliases:
                for source in sources:
                    if alias not in source:
                        continue
                    value = source[alias]
                    if value is None:
                        continue
                    if (
                        output_key == "signalCount"
                        and isinstance(value, (Mapping, Sequence))
                        and not isinstance(value, (str, bytes))
                    ):
                        continue
                    focused[output_key] = dict(value) if isinstance(value, Mapping) else value
                    found = True
                    break
                if found:
                    break
        if is_trade_signal_node and "nodeId" not in focused and node_id:
            focused["nodeId"] = node_id
        return focused

    @classmethod
    def _compact_runtime_event_payload(
        cls,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        common_keys = {
            "action",
            "error",
            "eventName",
            "message",
            "reason",
            "reasons",
            "result",
            "side",
            "status",
            "statusReason",
            "status_reason",
            "symbol",
            "timeframe",
            "timestamp",
        }
        event_keys: dict[str, set[str]] = {
            "subscription": {
                "barMinutes",
                "bar_minutes",
                "historyUpdateDue",
                "history_update_due",
                "interval",
                "lastBarAt",
                "lastProcessedBarAt",
                "lastPushedAt",
                "last_bar_at",
                "last_processed_bar_at",
                "last_pushed_at",
                "processingLagSeconds",
                "processing_lag_seconds",
                "processedUpdateDue",
                "processed_update_due",
                "processingGraceActive",
                "processing_grace_active",
                "pushedAt",
                "pushed_at",
                "recoveryMessage",
                "recoveryNextAllowedAt",
                "recoveryReason",
                "recoveryStatus",
                "recoveryUpdatedAt",
                "refreshedAt",
                "refreshed_at",
                "reasonCode",
                "reason_code",
                "stalenessSeconds",
                "staleness_seconds",
                "stream",
                "subscribedAt",
                "subscribed_at",
                "subscriptionId",
                "subscription_id",
            },
            "signal": {
                "exitPolicy",
                "observationReason",
                "confidence",
                "entryPrice",
                "latestSignalAction",
                "orderSubmitted",
                "signalAction",
                "signal_action",
            },
            "risk": {
                "allow",
                "block",
                "degrade",
                "events",
                "ruleId",
                "rule_id",
                "riskDecision",
            },
            "order": {
                "filledQuantity",
                "filled_quantity",
                "intentId",
                "intentType",
                "orderStatus",
                "order_status",
                "quantity",
            },
        }
        allowed = common_keys | event_keys.get(event_type, set())
        compacted = {key: payload[key] for key in allowed if key in payload}
        for key in ("summary", "decision"):
            value = payload.get(key)
            if isinstance(value, Mapping):
                nested = cls._compact_runtime_nested_payload(value)
                if nested:
                    compacted[key] = nested
        guardrails = payload.get("guardrails")
        if isinstance(guardrails, Mapping):
            pre_entry = guardrails.get("preEntryRisk")
            if isinstance(pre_entry, Mapping):
                nested = cls._compact_runtime_nested_payload(pre_entry)
                if nested:
                    compacted["guardrails"] = {"preEntryRisk": nested}
        return compacted

    @staticmethod
    def _compact_runtime_nested_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {
            "action",
            "blockedAction",
            "blockedSide",
            "decision",
            "direction",
            "intendedAction",
            "intendedSide",
            "message",
            "reason",
            "reasons",
            "side",
            "status",
            "symbol",
            "timeframe",
        }
        return {key: payload[key] for key in allowed if key in payload}

    async def get_runtime_summary(self) -> StrategySpecRuntimeSummaryResponse:
        packages = await self.repository.list_packages()
        deployments = await self.repository.list_deployments()
        events = await self.repository.list_runtime_events(limit=20)
        active_count = sum(1 for item in deployments if str(item["status"]) == "running")
        return StrategySpecRuntimeSummaryResponse(
            activeDeploymentCount=active_count,
            deploymentCount=len(deployments),
            packageCount=len(packages),
            latestEvents=[StrategySpecRuntimeEventSummary.model_validate(item) for item in events],
        )

    async def get_performance_summary(self) -> StrategySpecPerformanceSummaryResponse:
        from .performance import load_performance_ledger
        packages = await self.repository.list_packages()
        deployments = await self.repository.list_deployments()
        versions = await asyncio.gather(*[self.repository.list_versions_for_package(int(p["id"])) for p in packages])
        ledger = await load_performance_ledger(self._orders_client, matched_reporting=True)
        owner_ids = {f"spec-deployment:{int(d['deployment_id'])}" for d in deployments}
        # Persisted opening owners survive deployment deletion.
        owner_ids.update(e["owner"] for e in ledger.events if e["owner"].startswith("spec-deployment:"))
        snapshot = ledger.snapshot(owners=owner_ids)
        m = snapshot["metrics"]
        return StrategySpecPerformanceSummaryResponse(
            packageCount=len(packages), versionCount=sum(map(len, versions)),
            deploymentCount=len(deployments), activeDeploymentCount=sum(d["status"] == "running" for d in deployments),
            totalRealizedPnl=float(m["grossRealizedPnl"]) if m["grossRealizedPnl"] is not None else None,
            totalUnrealizedPnl=None, totalTradeCount=m["tradeCount"],
            quality=snapshot["quality"], reportingScope=snapshot.get("reportingScope"),
        )

    async def list_deployment_performance(self, *, start_time: str | None = None,
                                         end_time: str | None = None, scope_kind: str = "deployment") -> StrategySpecDeploymentPerformanceListResponse:
        from .performance import load_performance_ledger
        from ati_shared_sdk.common.accounting.performance import timestamp
        deployments = await self.repository.list_deployments()
        ledger = await load_performance_ledger(self._orders_client, matched_reporting=True)
        if scope_kind == "package":
            packages = await self.repository.list_packages()
            entities = [(p, None) for p in packages]
        else:
            entities = [(None, d) for d in deployments]
        details = await asyncio.gather(*[self._build_performance_detail(
            scope=scope_kind, deployment=d, package=p, start_time=start_time, end_time=end_time,
            include_recent_orders=False, include_position_groups=False, performance_ledger=ledger,
        ) for p, d in entities])
        items = []
        for (package, deployment), detail in zip(entities, details):
            current = deployment or {}
            package_deployments = [d for d in deployments if int(d["package_id"]) == detail.package_id]
            items.append(StrategySpecDeploymentPerformanceSummary(
                deploymentId=int(current.get("deployment_id") or -detail.package_id), packageId=detail.package_id,
                versionId=int(current.get("version_id") or 0), packageKey=detail.package_key or "", packageName=detail.package_name or "",
                versionLabel=str(current.get("version_label") or f"{len(package_deployments)} deployments"),
                status=str(current.get("status") or f"{sum(d['status'] == 'running' for d in package_deployments)}/{len(package_deployments)} running"),
                symbol=current.get("symbol_override"), runId=current.get("run_id"),
                netPnl=detail.net_pnl, realizedPnl=detail.realized_pnl, unrealizedPnl=None, commission=detail.commission,
                tradeCount=detail.trade_count, filledOrderCount=detail.filled_order_count, winRate=detail.win_rate,
                profitFactor=detail.profit_factor, maxDrawdown=detail.max_drawdown, sharpe=detail.sharpe,
                openPositionGroupCount=0, closedPositionGroupCount=detail.trade_count,
                updatedAt=detail.updated_at, ledgerRevision=detail.ledger_revision,
                calculationVersion=detail.calculation_version, quality=detail.quality,
                reportingScope=detail.reporting_scope,
            ))
        owners = {e["owner"] for e in ledger.events if e["owner"].startswith("spec-deployment:")}
        snapshot = ledger.snapshot(start=timestamp(start_time), end=timestamp(end_time), owners=owners)
        metrics = snapshot["metrics"]
        def money(key):
            return float(metrics[key]) if metrics[key] is not None else None
        return StrategySpecDeploymentPerformanceListResponse(items=items, summary=StrategySpecDeploymentPerformanceRangeSummary(
            deploymentCount=len(deployments), activeDeploymentCount=sum(d["status"] == "running" for d in deployments),
            totalNetPnl=money("netRealizedPnl"), totalRealizedPnl=money("grossRealizedPnl"), totalUnrealizedPnl=None,
            totalCommission=money("fees"), totalTradeCount=metrics["tradeCount"], totalFilledOrderCount=metrics["filledOrderCount"],
            quality=snapshot["quality"], reportingScope=snapshot.get("reportingScope"),
        ))

    async def get_package_performance(
        self,
        package_id: int,
        *,
        start_time: str | None = None,
        end_time: str | None = None,
        orders_page: int = 1,
        orders_page_size: int = 20,
    ) -> StrategySpecPerformanceDetailResponse:
        package = await self.repository.get_package(package_id)
        if package is None:
            raise KeyError("package not found")
        return await self._build_performance_detail(
            scope="package",
            deployment=None,
            package=package,
            start_time=start_time,
            end_time=end_time,
            orders_page=orders_page,
            orders_page_size=orders_page_size,
        )

    async def get_deployment_performance(
        self,
        deployment_id: int,
        *,
        start_time: str | None = None,
        end_time: str | None = None,
        orders_page: int = 1,
        orders_page_size: int = 20,
        include_all_versions: bool = False,
    ) -> StrategySpecPerformanceDetailResponse:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        return await self._build_performance_detail(
            scope="deployment",
            deployment=deployment,
            package=None,
            start_time=start_time,
            end_time=end_time,
            orders_page=orders_page,
            orders_page_size=orders_page_size,
            include_all_deployment_versions=include_all_versions,
        )

    async def get_deployment_configuration_view(self, deployment_id: int) -> dict[str, Any]:
        """Query projection for configuration; do not read performance or execution files."""
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        # Read once, including invalid stored bundles. Validation and display
        # projection are CPU-only and must not block the service event loop.
        raw = await self.repository.get_version_bundle_payload(int(deployment["version_id"]))
        if raw is None:
            raise KeyError("version not found")
        return await asyncio.to_thread(self._project_deployment_configuration_view, deployment, raw)

    def _project_deployment_configuration_view(
        self, deployment: dict[str, Any], raw: dict[str, Any]
    ) -> dict[str, Any]:
        """Pure request-local projection; no repository or runtime mutation."""
        try:
            bundle = StrategyPackageBundle.model_validate(raw)
        except ValidationError as exc:
            summary = self._build_invalid_stored_spec_summary(deployment, exc.errors(), raw)
            compact_bundle = self._build_invalid_stored_spec_bundle(raw)
        else:
            compact_bundle = self._build_deployment_detail_bundle(bundle)
            try:
                summary = self._build_effective_risk_ee_summary(deployment, bundle)
            except ValueError as exc:
                summary = self._build_invalid_stored_spec_summary(
                    deployment, [{"loc": ("normalizedSpec",), "msg": str(exc)}],
                    bundle.model_dump(by_alias=True, mode="json"),
                )
        return {
            "deployment": StrategySpecDeploymentSummary.model_validate(deployment).model_dump(by_alias=True, mode="json"),
            "riskEESummary": summary.model_dump(by_alias=True, mode="json"),
            "bundle": compact_bundle.model_dump(by_alias=True, mode="json"),
        }

    async def get_deployment_detail(
        self,
        deployment_id: int,
        *,
        start_time: str | None = None,
        end_time: str | None = None,
        orders_page: int = 1,
        orders_page_size: int = 20,
        runtime_log_limit: int = 4,
    ) -> StrategySpecDeploymentDetailResponse:
        deployment = await self.repository.get_deployment(deployment_id)
        if deployment is None:
            raise KeyError("deployment not found")
        invalid_bundle_errors: list[dict[str, Any]] | None = None
        raw_bundle: dict[str, Any] | None = None
        try:
            bundle = await self._get_version_bundle_or_raise(int(deployment["version_id"]))
        except ValidationError as exc:
            invalid_bundle_errors = exc.errors()
            raw_bundle = await self.repository.get_version_bundle_payload(int(deployment["version_id"]))
            if raw_bundle is None:
                raise KeyError("version not found") from exc
            bundle = None
        runtime_log_groups: StrategySpecRuntimeLogGroupsResponse | None = None
        if str(deployment.get("status") or "").strip().lower() == "running" and not list(
            deployment.get("subscription_bindings") or []
        ):
            runtime_log_groups = await self.get_runtime_log_groups(
                deployment_id,
                limit=runtime_log_limit,
                load_history_snapshots=False,
                compact_payload=False,
            )
            deployment = await self.repository.get_deployment(deployment_id) or deployment
        # Reading a stored deployment must remain possible when current runtime
        # semantics require an upgrade. Keep activation/edit validation strict,
        # but report incompatibility instead of failing the whole detail view.
        detail = StrategySpecDeploymentSummary.model_validate(deployment)
        if bundle is None:
            risk_ee_summary = self._build_invalid_stored_spec_summary(
                deployment, invalid_bundle_errors or [], raw_bundle or {}
            )
        else:
            try:
                risk_ee_summary = self._build_effective_risk_ee_summary(deployment, bundle)
            except ValueError as exc:
                risk_ee_summary = self._build_invalid_stored_spec_summary(
                    deployment,
                    [{"loc": ("normalizedSpec",), "msg": str(exc)}],
                    bundle.model_dump(by_alias=True, mode="json"),
                )
        performance, by_day_performance = await asyncio.gather(
            self._build_performance_detail(
                scope="deployment",
                deployment=deployment,
                package=None,
                start_time=start_time,
                end_time=end_time,
                orders_page=orders_page,
                orders_page_size=orders_page_size,
            ),
            self._build_performance_detail(
                scope="deployment",
                deployment=deployment,
                package=None,
                orders_page=1,
                orders_page_size=1,
                include_recent_orders=False,
                include_position_groups=False,
            ),
        )
        if runtime_log_groups is None:
            runtime_log_groups = await self.get_runtime_log_groups(
                deployment_id,
                limit=runtime_log_limit,
                load_history_snapshots=True,
                compact_payload=False,
            )
        return StrategySpecDeploymentDetailResponse(
            deployment=detail,
            runtimeLogGroups=runtime_log_groups,
            performance=performance,
            byDayPerformance=by_day_performance,
            riskEESummary=risk_ee_summary,
            bundle=(
                self._build_deployment_detail_bundle(bundle)
                if bundle is not None
                else self._build_invalid_stored_spec_bundle(raw_bundle or {})
            ),
        )

    def _normalize_order_row(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = decode_json(row.get("raw_payload"))
        raw_payload = payload if isinstance(payload, dict) else {}
        raw_metadata = raw_payload.get("metadata")
        metadata_payload = raw_metadata if isinstance(raw_metadata, dict) else {}
        def pick(*keys: str) -> Any:
            for key in keys:
                if row.get(key) is not None:
                    return row.get(key)
                if raw_payload.get(key) is not None:
                    return raw_payload.get(key)
                if metadata_payload.get(key) is not None:
                    return metadata_payload.get(key)
            return None

        notes = self._string_or_none(pick("notes", "submission_notes", "submissionNotes"))
        order_runner = pick(
            "order_runner",
            "orderRunner",
            "order_runner_exit_protection",
            "orderRunnerExitProtection",
        )
        runtime_v2_identity = pick("runtime_v2_identity", "runtimeV2Identity")
        entry_order_links = decode_json(pick("entry_order_links", "entryOrderLinks"))
        return {
            "orderId": int(row.get("id") or 0),
            "commandId": self._string_or_none(pick("command_id", "commandId")),
            "clientOrderId": self._string_or_none(pick("client_order_id", "clientOrderId")),
            "adapterOrderId": self._string_or_none(pick("adapter_order_id", "adapterOrderId")),
            "packageVersionId": self._coerce_int(
                pick("package_version_id", "packageVersionId", "version_id", "versionId")
            ),
            "positionGroupId": self._coerce_int(pick("position_group_id")),
            "symbol": str(pick("symbol") or ""),
            "side": self._string_or_none(pick("side", "action")),
            "status": self._string_or_none(pick("status")),
            "rejectionReason": self._string_or_none(
                pick("rejection_reason", "rejectionReason")
            ),
            "quantity": self._coerce_float(pick("quantity")),
            "filledQuantity": self._coerce_float(pick("filled_quantity", "filledQuantity")),
            "avgFillPrice": self._coerce_float(pick("avg_fill_price", "fill_price")),
            "multiplier": pick("multiplier", "price_multiplier", "point_value", "pointValue"),
            "sec_type": pick("sec_type", "secType"),
            "adapter_metadata": decode_json(pick("adapter_metadata")),
            "realizedPnl": self._coerce_float(pick("realized_pnl", "pnl")),
            "unrealizedPnl": self._coerce_float(pick("unrealized_pnl")),
            "commission": self._coerce_float(pick("commission")),
            "intentType": self._string_or_none(pick("intent_type")),
            "positionEffect": self._string_or_none(pick("position_effect", "positionEffect")),
            "routeKey": self._string_or_none(pick("route_key", "routeKey")),
            "routeEpisodeId": self._string_or_none(
                pick("route_episode_id", "routeEpisodeId")
            ),
            "producerNodeId": self._string_or_none(
                pick("producer_node_id", "producerNodeId")
            ),
            "intentId": self._string_or_none(pick("intent_id", "intentId")),
            "signalNodeId": self._string_or_none(pick("signal_node_id", "signalNodeId")),
            "eeRuleId": self._string_or_none(pick("ee_rule_id", "rule_id", "ruleId")),
            "correlationId": self._string_or_none(pick("correlation_id", "decision_trace_id", "correlationId")),
            "runtimeV2Identity": (
                dict(runtime_v2_identity)
                if isinstance(runtime_v2_identity, Mapping)
                else None
            ),
            "runtimeExitTriggerType": self._string_or_none(
                pick("runtime_exit_trigger_type", "runtimeExitTriggerType")
            ),
            "runtimeExitTriggerId": self._string_or_none(
                pick("runtime_exit_trigger_id", "runtimeExitTriggerId")
            ),
            "entryOrderLinks": (
                list(entry_order_links)
                if isinstance(entry_order_links, Sequence)
                and not isinstance(entry_order_links, (str, bytes, bytearray))
                else None
            ),
            "executedAt": self._string_or_none(pick("executed_at", "updated_at", "created_at")),
            "orderTimestamp": self._string_or_none(
                pick("order_timestamp", "orderTimestamp", "created_at")
            ),
            "updatedAt": self._string_or_none(pick("updated_at", "created_at")),
            "metadata": {
                "strategy": self._string_or_none(pick("strategy")),
                "strategyName": self._string_or_none(pick("strategy_name", "strategyName")),
                "decisionTraceId": self._string_or_none(pick("decision_trace_id")),
                "simRunId": self._string_or_none(pick("sim_run_id")),
                "execPlanId": self._string_or_none(pick("exec_plan_id")),
                "notes": notes,
                "positionEffect": self._string_or_none(pick("position_effect", "positionEffect")),
                "eeRuleId": self._string_or_none(pick("ee_rule_id", "rule_id", "ruleId")),
                "orderSpecId": self._string_or_none(pick("order_spec_id", "orderSpecId")),
                "orderType": self._string_or_none(pick("order_type", "orderType")),
                "limitPrice": self._coerce_float(pick("limit_price", "limitPrice")),
                "orderRunnerExitProtection": order_runner if isinstance(order_runner, dict) else None,
            },
        }

    async def _list_all_orders_for_spec(
        self,
        *,
        package_id: int,
        version_id: int | None,
        deployment_id: int | None,
        start_time: str | None,
        end_time: str | None,
        filled_only: bool = False,
        batch_size: int = 1000,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        normalized_batch_size = max(1, int(batch_size))
        while True:
            batch = await self.repository.list_orders_for_spec(
                package_id=package_id,
                version_id=version_id,
                deployment_id=deployment_id,
                start_time=start_time,
                end_time=end_time,
                filled_only=filled_only,
                limit=normalized_batch_size,
                offset=offset,
            )
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < normalized_batch_size:
                break
            offset += normalized_batch_size
        return rows

    async def _list_orders_for_performance_scope(
        self,
        *,
        package_id: int,
        version_id: int | None,
        deployment_id: int | None,
        start_time: str | None,
        end_time: str | None,
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """Load unique orders plus every deployment owner in the strategy scope."""
        owner_ids: set[str] = set()
        if deployment_id is not None:
            owner_ids.add(f"spec-deployment:{deployment_id}")
            rows = await self._list_all_orders_for_spec(
                package_id=package_id,
                version_id=version_id,
                deployment_id=deployment_id,
                start_time=start_time,
                end_time=end_time,
            )
            return rows, owner_ids

        deployments = await self.repository.list_deployments()
        package_deployments = [
            item
            for item in deployments
            if int(item.get("package_id") or 0) == package_id
        ]
        owner_ids.update(
            f"spec-deployment:{int(item['deployment_id'])}"
            for item in package_deployments
            if int(item.get("deployment_id") or 0) > 0
        )
        batches = await asyncio.gather(
            self._list_all_orders_for_spec(
                package_id=package_id,
                version_id=version_id,
                deployment_id=None,
                start_time=start_time,
                end_time=end_time,
            ),
            *[
                self._list_all_orders_for_spec(
                    package_id=package_id,
                    version_id=version_id,
                    deployment_id=int(item["deployment_id"]),
                    start_time=start_time,
                    end_time=end_time,
                )
                for item in package_deployments
            ],
        )
        unique: dict[int, dict[str, Any]] = {}
        for batch in batches:
            for row in batch:
                order_id = int(row.get("id") or 0)
                if order_id > 0:
                    unique[order_id] = row
        return list(unique.values()), owner_ids

    @classmethod
    def _allocate_order_to_performance_owners(
        cls, order: dict[str, Any], owner_ids: set[str],
        entries: Mapping[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        allocated = allocate_order(order, owner_ids, entries or {})
        if allocated is None or allocated is order:
            return allocated
        result = dict(order)
        for source, target in (
            ("realized_pnl", "realizedPnl"), ("unrealized_pnl", "unrealizedPnl"),
            ("filled_quantity", "filledQuantity"), ("quantity", "quantity"),
            ("commission", "commission"),
        ):
            result[target] = allocated[source]
        return result

    async def _build_performance_detail(
        self,
        *,
        scope: str,
        deployment: dict[str, Any] | None,
        package: dict[str, Any] | None,
        start_time: str | None = None,
        end_time: str | None = None,
        orders_page: int = 1,
        orders_page_size: int = 20,
        include_recent_orders: bool = True,
        include_position_groups: bool = True,
        include_all_deployment_versions: bool = False,
        performance_ledger: Any | None = None,
    ) -> StrategySpecPerformanceDetailResponse:
        from .performance import load_performance_ledger
        package_id = int(package["id"]) if package is not None else int(deployment["package_id"])
        package_row = package or await self.repository.get_package(package_id)
        deployment_id = int(deployment["deployment_id"]) if deployment is not None else None
        # Historical versions remain attributed to their opening lots, even when
        # a running deployment has since switched to a newer strategy version.
        from ati_shared_sdk.common.accounting.performance import timestamp
        ledger = performance_ledger or await load_performance_ledger(self._orders_client, matched_reporting=True)
        snapshot = ledger.snapshot(start=timestamp(start_time), end=timestamp(end_time),
                                   owners={f"spec-deployment:{deployment_id}"} if deployment_id else None,
                                   package_id=None if deployment_id else package_id)
        snapshot["scope"] = {"asOf": datetime.now(timezone.utc).isoformat()}
        metrics = snapshot["metrics"]
        def monetary(key):
            raw = metrics.get(key)
            return float(raw) if raw is not None else None
        events = snapshot["events"]
        recent = []
        order_ids = list(dict.fromkeys(e["orderId"] for e in reversed(events) if e["orderId"]))
        page = max(1, orders_page)
        page_size = max(1, min(orders_page_size, 200))
        if include_recent_orders:
            for identifier in order_ids[(page-1)*page_size:page*page_size]:
                items = [e for e in events if e["orderId"] == identifier]
                last = items[-1]
                gross = None if any(e["gross"] is None for e in items) else sum(e["gross"] for e in items)
                fee = None if any(e["fee"] is None for e in items) else sum(e["fee"] for e in items)
                recent.append(StrategySpecPerformanceOrderSummary(
                    orderId=int(identifier), symbol=last["symbol"], side=last["side"],
                    status="filled", filledQuantity=float(sum(e["qty"] for e in items)),
                    avgFillPrice=float(sum(e["price"] * e["qty"] for e in items) / sum(e["qty"] for e in items)), realizedPnl=float(gross) if gross is not None else None,
                    commission=float(fee) if fee is not None else None,
                    executedAt=last["at"].isoformat(), packageVersionId=last["versionId"],
                    metadata={"calculationVersion": snapshot["calculationVersion"], "ledgerRevision": snapshot["ledgerRevision"]},
                ))
        position_groups = await self.repository.list_position_groups(
            package_id=package_id, deployment_id=deployment_id,
            version_id=None, limit=200,
        ) if include_position_groups else []
        from .current_positions import read_current_positions
        current_positions, current_positions_quality = await read_current_positions(
            self._orders_client, deployment, position_groups, snapshot["ledgerRevision"],
        ) if include_position_groups else (None, {"status": "UNAVAILABLE", "code": "NOT_REQUESTED"})
        return StrategySpecPerformanceDetailResponse(
            scope=scope, packageId=package_id,
            versionId=int(deployment["version_id"]) if deployment else None,
            deploymentId=deployment_id, packageKey=str((package_row or {}).get("package_key") or ""),
            packageName=str((package_row or {}).get("name") or (deployment or {}).get("package_name") or ""),
            versionLabel=str(deployment.get("version_label") or "") if deployment else None,
            deploymentStatus=str(deployment.get("status") or "") if deployment else None,
            realizedPnl=monetary("grossRealizedPnl"), unrealizedPnl=None,
            commission=monetary("fees"), netPnl=monetary("netRealizedPnl"),
            tradeCount=metrics["tradeCount"], filledOrderCount=metrics["filledOrderCount"],
            winRate=metrics["winRate"], profitFactor=metrics["profitFactor"],
            maxDrawdown=monetary("maxDrawdown"), sharpe=None,
            byDay=[StrategySpecPerformanceDayPoint(
                date=d["date"], realizedPnl=float(d["grossRealizedPnl"]) if d["grossRealizedPnl"] is not None else None,
                netPnl=float(d["netRealizedPnl"]) if d["netRealizedPnl"] is not None else None,
                unrealizedPnl=None, tradeCount=d["tradeCount"],
            ) for d in snapshot["byDay"]],
            recentOrders=recent, positionGroups=position_groups,
            currentPositions=current_positions, currentPositionsQuality=current_positions_quality,
            openPositionGroupCount=sum(1 for g in position_groups if g["status"] == "open"),
            closedPositionGroupCount=sum(1 for g in position_groups if g["status"] != "open"),
            rangeStart=start_time, rangeEnd=end_time, ordersPage=page, ordersPageSize=page_size,
            ordersTotal=len(order_ids), updatedAt=snapshot["scope"]["asOf"],
            ledgerRevision=snapshot["ledgerRevision"], calculationVersion=snapshot["calculationVersion"],
            quality=snapshot["quality"], reportingScope=snapshot.get("reportingScope"),
        )

    @classmethod
    def _range_day_keys(cls, start_time: str | None, end_time: str | None) -> list[str]:
        start = cls._parse_datetime(start_time)
        end = cls._parse_datetime(end_time)
        if start is None or end is None:
            return []
        start_date = start.date()
        end_date = end.date()
        if end_date < start_date:
            return []
        day_count = (end_date - start_date).days + 1
        if day_count > 366:
            return []
        return [
            (start_date + timedelta(days=offset)).isoformat()
            for offset in range(day_count)
        ]

    @staticmethod
    def _compute_daily_sharpe(daily_returns: list[float]) -> float | None:
        values = [float(item) for item in daily_returns if math.isfinite(float(item))]
        if len(values) < 2:
            return None
        mean_return = sum(values) / len(values)
        variance = sum((value - mean_return) ** 2 for value in values) / (len(values) - 1)
        if variance <= 0:
            return None
        return mean_return / math.sqrt(variance) * math.sqrt(252.0)

    @staticmethod
    def _finite_or_none(value: float | None) -> float | None:
        if value is None:
            return None
        numeric = float(value)
        return numeric if math.isfinite(numeric) else None

    @staticmethod
    def _coerce_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _coerce_int(value: Any) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _string_or_none(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _stable_strategy_spec_hash(spec: StrategySpecDocument) -> str:
        payload = spec.model_dump(by_alias=True, exclude_none=True, mode="json")
        payload.pop("specHash", None)
        metadata = payload.get("metadata")
        if isinstance(metadata, dict):
            metadata.pop("generatedAt", None)
            metadata.pop("name", None)
            metadata.pop("tags", None)
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def list_cloud_workflows(
        self,
        cloud_base_url: str | None = None,
        cloud_request_headers: Mapping[str, str] | None = None,
    ) -> StrategySpecCloudWorkflowListResponse:
        base_url = self._resolve_cloud_base_url(cloud_base_url)
        async with httpx.AsyncClient(
            timeout=self._request_timeout,
            headers=self._cloud_authorization_headers_for_request(cloud_request_headers),
        ) as client:
            payload = await self._fetch_json(
                client,
                f"{base_url}/strategy-studio/workflows",
                error_prefix="cloud workflow list request failed",
            )
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            raise RuntimeError("cloud workflow list payload is invalid")
        items: list[StrategySpecCloudWorkflowSummary] = []
        adapter_id: str | None = None
        capabilities: Mapping[str, Any] | None = None
        if self._broker_capability_provider is not None:
            adapter_id, capabilities = await self._broker_capability_provider()
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            try:
                item = StrategySpecCloudWorkflowSummary.model_validate(raw_item)
                if adapter_id and capabilities is not None:
                    item.adapter_compatibility = self._build_broker_compatibility(
                        adapter_id=adapter_id,
                        capabilities=capabilities,
                        requested_asset_classes=item.requested_asset_classes,
                        requested_symbols=item.requested_symbols,
                    )
                items.append(item)
            except ValidationError:
                continue
        return StrategySpecCloudWorkflowListResponse(items=items)

    async def import_cloud_workflow(
        self,
        request: StrategySpecCloudWorkflowImportRequest,
        cloud_base_url: str | None = None,
        cloud_request_headers: Mapping[str, str] | None = None,
    ) -> StrategySpecBundleSaveResponse:
        base_url = self._resolve_cloud_base_url(cloud_base_url)
        workflow_id = request.workflow_id.strip()
        if not workflow_id:
            raise ValueError("workflowId is required")
        async with httpx.AsyncClient(
            timeout=self._request_timeout,
            headers=self._cloud_authorization_headers_for_request(cloud_request_headers),
        ) as client:
            detail_payload = await self._fetch_json(
                client,
                f"{base_url}/strategy-studio/workflows/{workflow_id}",
                error_prefix="cloud workflow detail request failed",
            )
            workflow_payload = detail_payload.get("workflow")
            if not isinstance(workflow_payload, dict):
                raise RuntimeError("cloud workflow detail payload is invalid")
            if self._is_research_only_audit_metadata(workflow_payload.get("metadata")):
                raise ValueError(RESEARCH_ONLY_AUDIT_IMPORT_ERROR)
            remote_workflow_version = (
                self._coerce_int(detail_payload.get("activeVersionNumber"))
                or self._coerce_int(detail_payload.get("versionNumber"))
                or self._coerce_int(detail_payload.get("latestVersionNumber"))
            )
            if remote_workflow_version is None or remote_workflow_version < 1:
                raise RuntimeError("cloud workflow detail payload is missing active version")
            spec_payload = await self._fetch_json(
                client,
                f"{base_url}/strategy-studio/spec?{urlencode({'workflow_id': workflow_id, 'version': remote_workflow_version})}",
                error_prefix="cloud workflow spec request failed",
            )
            runtime_baseline = await self._fetch_remote_workflow_runtime_baseline(
                client=client,
                cloud_base_url=base_url,
                workflow_id=workflow_id,
                version=remote_workflow_version,
            )

        normalized_spec = StrategySpecDocument.model_validate(spec_payload)
        remote_workflow = StrategySpecCloudWorkflowSummary.model_validate(
            {
                **workflow_payload,
                "workflowId": workflow_id,
            }
        )
        # Cloud workflow publish/deployment records are retired.  The imported
        # package's provenance must instead be the authoritative workflow id
        # plus the exact active workflow version used to fetch the SPEC.
        remote_import_package_key = workflow_id
        remote_version_label = self._workflow_version_label(remote_workflow_version)
        release_notes = self._string_or_none(detail_payload.get("changeNote"))
        package_key = self._normalize_package_key(remote_import_package_key, workflow_id)
        if not request.overwrite_existing:
            package_key = await self._allocate_unique_import_package_key(f"{package_key}-{remote_version_label}")

        version_label = remote_version_label
        create_request = StrategySpecCreateFromSpecRequest(
            packageKey=package_key,
            versionLabel=version_label,
            name=remote_workflow.name,
            description=remote_workflow.description,
            tags=remote_workflow.tags,
            releaseNotes=release_notes,
            normalizedSpec=normalized_spec,
            runtimeBaseline=runtime_baseline,
            overwriteExisting=request.overwrite_existing,
        )
        bundle = self._build_bundle_from_spec(create_request)
        import_request = StrategySpecImportRequest(
            bundle=bundle,
            source="cloud_release",
            overwriteExisting=request.overwrite_existing,
        )
        import_result = await self.import_bundle(
            import_request,
            remote_workflow_id=workflow_id,
            remote_package_key=remote_import_package_key,
            remote_version_label=version_label,
        )
        if not import_result.accepted:
            raise ValueError("cloud workflow import failed validation")
        return await self._build_bundle_save_response(
            package_key=bundle.release_metadata.package_key,
            version_label=import_result.summary.version_label,
            import_result=import_result,
        )

    async def _allocate_unique_import_package_key(self, preferred_key: str) -> str:
        base_key = self._normalize_package_key(preferred_key, "spec-package")
        candidate = base_key
        for suffix in range(2, 1001):
            if await self.repository.get_package_by_key(candidate) is None:
                return candidate
            candidate = self._normalize_package_key(
                f"{base_key}-{suffix}",
                f"spec-package-{suffix}",
            )
        return self._normalize_package_key(f"{base_key}-{uuid.uuid4().hex[:8]}", "spec-package")

    async def _build_bundle_save_response(
        self,
        *,
        package_key: str,
        version_label: str,
        import_result: StrategySpecImportResponse,
    ) -> StrategySpecBundleSaveResponse:
        package = await self.repository.get_package_by_key(package_key)
        if package is None:
            raise RuntimeError("package not found after save")
        version = await self.repository.get_version_by_label(int(package["id"]), version_label)
        if version is None:
            raise RuntimeError("version not found after save")
        return StrategySpecBundleSaveResponse(
            ok=True,
            package=StrategySpecPackageSummary.model_validate(package),
            version=StrategySpecVersionSummary.model_validate(version),
            importResult=import_result,
        )

    def _build_bundle_from_spec(
        self,
        request: StrategySpecCreateFromSpecRequest,
        *, local_user: bool = False,
    ) -> StrategyPackageBundle:
        self._require_trading_execution_capabilities(request.normalized_spec, storing_package=True)
        spec = request.normalized_spec.model_copy(deep=True)
        spec.metadata.name = request.name.strip() or spec.metadata.name
        spec.metadata.tags = [str(item).strip() for item in request.tags if str(item).strip()]
        spec.spec_hash = compute_strategy_spec_hash(spec)
        package_key = self._normalize_package_key(request.package_key, spec.metadata.workflow_id)
        exported_at = datetime.now(timezone.utc).isoformat()
        release_metadata = StrategySpecReleaseMetadata(
            packageKey=package_key,
            versionLabel=request.version_label.strip(),
            specHash=spec.spec_hash,
            compilerVersion="strategy-spec-service",
            exportedAt=exported_at,
            exportedBy="strategy-spec-service",
            releaseNotes=request.release_notes,
        )
        if not local_user:
            release_metadata.signature = sign_release_metadata(
                release_metadata,
                key_id=self._bundle_signature_key_id,
                secret=self._bundle_signature_secret,
            )
        runtime_baseline = (
            dict(request.runtime_baseline)
            if isinstance(request.runtime_baseline, Mapping)
            else None
        )
        metrics_spec: dict[str, Any] = {}
        if runtime_baseline is not None:
            metrics_spec["runtimeBaseline"] = runtime_baseline
        return StrategyPackageBundle(
            manifest=StrategyPackageManifest(
                metadata={
                    "name": request.name.strip(),
                    "description": request.description,
                    "workflowId": spec.metadata.workflow_id,
                    "workflowName": spec.metadata.name,
                    "tags": spec.metadata.tags,
                },
                workflowConfig={},
                dataSubscriptionSpec=spec.data_subscription_spec.model_dump(by_alias=True, mode="json"),
                signalGraph=spec.stage_graph_spec.model_dump(by_alias=True, mode="json"),
                runtimeSpecs={
                    "riskSpec": spec.risk_management_spec.model_dump(
                        by_alias=True,
                        exclude_none=True,
                        mode="json",
                    ),
                    "eeSpec": (
                        spec.exit_engine_spec.model_dump(
                            by_alias=True,
                            exclude_none=True,
                            mode="json",
                        )
                        if spec.exit_engine_spec is not None
                        else {}
                    ),
                },
                metricsSpec=metrics_spec,
                runtimeBindings=spec.execution_wiring_spec.model_dump(by_alias=True, mode="json"),
                uiLayout=request.ui_layout,
            ),
            normalizedSpec=spec,
            compiledSpec=request.compiled_spec or {
                "workflowId": spec.metadata.workflow_id,
                "specHash": spec.spec_hash,
            },
            uiLayout=request.ui_layout,
            compileDiagnostics=request.compile_diagnostics,
            simulationSummary=request.simulation_summary,
            runtimeBaseline=runtime_baseline,
            releaseMetadata=release_metadata,
            compatibilityReports=[
                StrategySpecCompatibilityReport(
                    runtimeFamily="algo-trader-local",
                    runtimeVersion="default",
                    compatible=spec.crypto_market is None or bool(spec.stage_graph_spec.output_node_id),
                    issues=(["crypto_strategy_requires_an_executable_signal_graph"]
                            if spec.crypto_market is not None and not spec.stage_graph_spec.output_node_id else []),
                    warnings=[],
                )
            ],
        )

    @staticmethod
    def _normalize_package_key(raw_value: str, fallback: str) -> str:
        candidate = (raw_value or "").strip() or fallback
        normalized = re.sub(r"[^a-zA-Z0-9._-]+", "-", candidate).strip("-_.").lower()
        return normalized or "spec-package"

    @staticmethod
    def _workflow_version_label(version: int | None) -> str | None:
        if version is None or version < 1:
            return None
        return f"v{version}"

    @staticmethod
    def _parse_workflow_version_label(version_label: str | None) -> int | None:
        text = str(version_label or "").strip()
        if not text:
            return None
        match = re.fullmatch(r"[vV](\d+)", text)
        if match:
            return int(match.group(1))
        try:
            parsed = int(text)
        except (TypeError, ValueError):
            return None
        return parsed if parsed >= 1 else None

    async def _resolve_remote_workflow_identity(
        self,
        *,
        package: Mapping[str, Any],
        latest_version: Mapping[str, Any] | None,
    ) -> tuple[str, str] | str:
        latest_version_id = self._coerce_int(package.get("latest_version_id"))
        if latest_version_id is None:
            return "local package has no installed version"
        workflow_id = str((latest_version or {}).get("remote_workflow_id") or "").strip()
        if not workflow_id:
            return "local cloud workflow link is missing; re-import the workflow from Cloud Specs"
        remote_package_key = str(
            (latest_version or {}).get("remote_package_key")
            or package.get("package_key")
            or workflow_id
        ).strip()
        remote_tracking_key = remote_package_key or workflow_id
        return workflow_id, remote_tracking_key

    async def _fetch_remote_workflow_versions(
        self,
        *,
        client: httpx.AsyncClient,
        cloud_base_url: str,
        workflow_id: str,
    ) -> list[dict[str, Any]] | str:
        base = cloud_base_url.rstrip("/")
        try:
            response = await client.get(
                f"{base}/strategy-studio/workflows/{workflow_id}/versions?{urlencode({'page': 1, 'page_size': 100})}"
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            return str(exc)
        try:
            payload = response.json()
        except ValueError as exc:
            return f"invalid remote workflow versions payload: {exc}"
        if not isinstance(payload, dict):
            return "remote workflow versions payload must be a JSON object"
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            return "remote workflow versions payload is missing items"
        items: list[dict[str, Any]] = []
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            version = self._coerce_int(raw_item.get("version"))
            if version is None:
                continue
            items.append(
                {
                    "version": version,
                    "updatedAt": self._string_or_none(raw_item.get("updatedAt")),
                    "isActiveVersion": bool(raw_item.get("isActiveVersion")),
                    "isLatestVersion": bool(raw_item.get("isLatestVersion")),
                    "changeNote": self._string_or_none(raw_item.get("changeNote")),
                }
            )
        items.sort(
            key=lambda item: (
                not (bool(item.get("isActiveVersion")) or bool(item.get("isLatestVersion"))),
                -int(item["version"]),
            )
        )
        return items

    async def _fetch_remote_workflow_active_version(
        self,
        *,
        client: httpx.AsyncClient,
        cloud_base_url: str,
        workflow_id: str,
    ) -> dict[str, Any] | str | None:
        base = cloud_base_url.rstrip("/")
        try:
            payload = await self._fetch_json(
                client,
                f"{base}/strategy-studio/workflows/{workflow_id}",
                error_prefix="cloud workflow detail request failed",
            )
        except (CloudAuthorizationRequiredError, CloudAuthorizationForbiddenError):
            raise
        except RuntimeError as exc:
            return str(exc)
        # The Studio detail API exposes the authoritative active pointer as
        # an integer. Neither a detail revision nor the newest history entry
        # proves which version is active.
        version = payload.get("activeVersionNumber")
        if type(version) is not int or version < 1:
            return "cloud workflow detail payload is missing or has an invalid active version"
        active_version = {
            "version": version,
            "updatedAt": self._string_or_none(payload.get("updatedAt")),
            "isActiveVersion": bool(payload.get("isActiveVersion", True)),
            "isLatestVersion": bool(payload.get("isLatestVersion", True)),
            "changeNote": self._string_or_none(payload.get("changeNote")),
        }
        remote_versions = await self._fetch_remote_workflow_versions(
            client=client,
            cloud_base_url=cloud_base_url,
            workflow_id=workflow_id,
        )
        if not isinstance(remote_versions, str):
            version_metadata = next(
                (item for item in remote_versions if item["version"] == version),
                None,
            )
            if version_metadata is not None:
                active_version.update(
                    {
                        "updatedAt": self._string_or_none(version_metadata.get("updatedAt"))
                        or active_version["updatedAt"],
                        "isActiveVersion": bool(version_metadata.get("isActiveVersion")),
                        "isLatestVersion": bool(version_metadata.get("isLatestVersion")),
                        "changeNote": self._string_or_none(version_metadata.get("changeNote"))
                        or active_version["changeNote"],
                    }
                )
        return active_version

    async def _fetch_remote_workflow_version_spec(
        self,
        *,
        client: httpx.AsyncClient,
        cloud_base_url: str,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategySpecCloudWorkflowSummary, StrategySpecDocument] | SpecUpgradeGuidance | str:
        base = cloud_base_url.rstrip("/")
        try:
            detail_payload = await self._fetch_json(
                client,
                f"{base}/strategy-studio/workflows/{workflow_id}/versions/{version}",
                error_prefix="cloud workflow version detail request failed",
            )
            workflow_payload = detail_payload.get("workflow")
            if not isinstance(workflow_payload, dict):
                return "cloud workflow version detail payload is invalid"
            if self._is_research_only_audit_metadata(workflow_payload.get("metadata")):
                return RESEARCH_ONLY_AUDIT_IMPORT_ERROR
            spec_payload = await self._fetch_json(
                client,
                f"{base}/strategy-studio/spec?{urlencode({'workflow_id': workflow_id, 'version': version})}",
                error_prefix="cloud workflow version spec request failed",
            )
        except (CloudAuthorizationRequiredError, CloudAuthorizationForbiddenError):
            raise
        except SpecUpgradeRequiredError as exc:
            return exc.guidance
        except RuntimeError as exc:
            return str(exc)
        try:
            remote_workflow = StrategySpecCloudWorkflowSummary.model_validate(
                {
                    **workflow_payload,
                    "workflowId": workflow_id,
                }
            )
            normalized_spec = StrategySpecDocument.model_validate(spec_payload)
        except ValidationError as exc:
            return f"cloud workflow version payload validation failed: {exc}"
        return remote_workflow, normalized_spec

    @staticmethod
    def _is_research_only_audit_metadata(metadata: Any) -> bool:
        provenance = metadata.get("auditProvenance") if isinstance(metadata, Mapping) else None
        return isinstance(provenance, Mapping) and (
            provenance.get("researchValidationStatus") == "UNVERIFIED"
            or provenance.get("sourceKind") == "BRANCH_STRATEGY_DEFINITION"
        )

    async def _fetch_remote_workflow_runtime_baseline(
        self,
        *,
        client: httpx.AsyncClient,
        cloud_base_url: str,
        workflow_id: str,
        version: int | None,
    ) -> dict[str, Any] | None:
        query: dict[str, Any] = {
            "workflow_id": workflow_id,
        }
        if version is not None:
            query["version"] = version
        payload = await self._fetch_json(
            client,
            f"{cloud_base_url.rstrip('/')}/strategy-studio/spec/runtime-baseline?{urlencode(query)}",
            error_prefix="cloud workflow runtime baseline request failed",
        )
        runtime_baseline = payload.get("runtimeBaseline")
        if runtime_baseline is None:
            return None
        if not isinstance(runtime_baseline, dict):
            raise RuntimeError("cloud workflow runtime baseline payload is invalid")
        return runtime_baseline

    def _require_cloud_base_url(self) -> str:
        if not self._cloud_base_url:
            raise RuntimeError("Strategy Spec Studio base URL is not configured")
        return self._cloud_base_url

    def _resolve_cloud_base_url(self, explicit_value: str | None) -> str:
        del explicit_value
        return self._cloud_base_url

    @staticmethod
    def _normalize_cloud_gateway_base_url(value: str) -> str:
        return value.strip().rstrip("/") or default_cloud_gateway_url()

    def _cloud_authorization_headers(self) -> dict[str, str]:
        context = LocalLicenseManager.default().cloud_authorization_context()
        headers = context.get("headers")
        return dict(headers) if isinstance(headers, Mapping) else {}

    def _cloud_authorization_headers_for_request(
        self,
        request_headers: Mapping[str, str] | None,
    ) -> dict[str, str]:
        """Use the caller's bound Cloud session when this request carries one.

        The local API gateway forwards the session in private headers.  Reading
        only the service process's default license state loses that credential
        when Strategy Spec runs as an independent service, producing a false
        cloud_auth_required response immediately after a successful bind.
        """
        if request_headers:
            authorization = str(
                request_headers.get("x-ati-cloud-authorization") or ""
            ).strip()
            if authorization:
                return {"authorization": authorization}
            session_token = str(request_headers.get("x-ati-cloud-session-token") or "").strip()
            if session_token:
                cookie_name = str(
                    request_headers.get("x-ati-cloud-session-cookie-name")
                    or "ati_cloud_session"
                ).strip()
                return {"cookie": f"{cookie_name}={session_token}"}
        return self._cloud_authorization_headers()

    async def _fetch_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        error_prefix: str,
    ) -> dict[str, object]:
        try:
            response = await client.get(url)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code == 401:
                raise CloudAuthorizationRequiredError("cloud_auth_required") from exc
            if status_code == 403:
                raise CloudAuthorizationForbiddenError("cloud_auth_forbidden") from exc
            if status_code == 409:
                try:
                    error_payload = exc.response.json()
                    detail = error_payload.get("detail") if isinstance(error_payload, dict) else None
                    if isinstance(detail, dict) and detail.get("code") == "spec_upgrade_required":
                        raise SpecUpgradeRequiredError(
                            SpecUpgradeGuidance.model_validate(detail)
                        ) from exc
                except SpecUpgradeRequiredError:
                    raise
                except (TypeError, ValueError):
                    pass
            raise RuntimeError(f"{error_prefix}: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"{error_prefix}: {exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"{error_prefix}: invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"{error_prefix}: payload must be a JSON object")
        return payload

    async def _fetch_optional_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        error_prefix: str,
        allowed_status_codes: set[int],
    ) -> dict[str, object] | None:
        try:
            response = await client.get(url)
            if response.status_code in allowed_status_codes:
                return None
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code == 401:
                raise CloudAuthorizationRequiredError("cloud_auth_required") from exc
            if status_code == 403:
                raise CloudAuthorizationForbiddenError("cloud_auth_forbidden") from exc
            raise RuntimeError(f"{error_prefix}: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"{error_prefix}: {exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"{error_prefix}: invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"{error_prefix}: payload must be a JSON object")
        return payload

