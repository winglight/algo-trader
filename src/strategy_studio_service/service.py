"""Core orchestration logic for Strategy Studio."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import sqrt
from statistics import mean, pstdev
from typing import Any, Mapping, Sequence
from uuid import uuid4

import httpx

from src.common.audit import AuditEventReporter
from src.common.market_data.api import MarketDataBarPayload, MarketDataServiceClient
from src.llm import LlmService

from .repository import StrategyStudioWorkspaceStore
from .schemas import (
    StrategyStudioBinding,
    StrategyStudioBlueprintResponse,
    StrategyStudioNodeRunState,
    StrategyStudioOptionsCapabilityResponse,
    StrategyStudioSignalPublishRequest,
    StrategyStudioSignalPublishResponse,
    StrategyStudioStageDescriptor,
    StrategyStudioStageRunRequest,
    StrategyStudioStageRunResponse,
    StrategyStudioStrategyDraftResponse,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkspace,
    StrategyStudioWorkspaceListResponse,
    StrategyStudioWorkspaceResponse,
)

try:  # pragma: no cover - typing only at runtime
    from src.redis_client.pubsub import PubSubChannel
except Exception:  # pragma: no cover
    PubSubChannel = Any  # type: ignore[misc,assignment]

_STAGE_TO_LLM_MODULE = {
    "screener": "strategy_studio_screener",
    "technical": "strategy_studio_technical",
    "options": "strategy_studio_options",
    "signal": "strategy_studio_signal",
}

_WORKFLOW_SUMMARY = [
    "Step 1: 在候选股票池中做选标，先准备结构化市场数据，再由 AI 输出候选标的。",
    "Step 2: 对候选标的计算技术指标，再由 AI 做技术面排序与 thesis。",
    "Step 3: 对目标标的准备期权与标的数据上下文，再由 AI 输出定价与风控。",
    "Step 4: 将最终定价结果整理为可执行的交易信号。",
]

_FLOW_FIELD_KEYS = (
    "roc_pct",
    "flow_premium",
    "iv_rank",
    "flow_direction",
    "relative_volume",
)


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("%", "")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _coerce_int(value: Any, *, default: int) -> int:
    parsed = _coerce_float(value)
    if parsed is None:
        return default
    return max(1, int(parsed))


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered:
            return default
        return lowered in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _normalize_symbol(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    return text or None


def _dedupe_symbols(values: Sequence[Any]) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for value in values:
        symbol = _normalize_symbol(value)
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        items.append(symbol)
    return items


def _bars_to_dicts(items: Sequence[MarketDataBarPayload]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in items]


def _sma(values: Sequence[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    window = values[-period:]
    return sum(window) / float(period)


def _ema_series(values: Sequence[float], period: int) -> list[float]:
    if period <= 0 or not values:
        return []
    multiplier = 2.0 / (period + 1.0)
    result: list[float] = []
    ema: float | None = None
    for value in values:
        if ema is None:
            ema = float(value)
        else:
            ema = (float(value) - ema) * multiplier + ema
        result.append(ema)
    return result


def _rsi(values: Sequence[float], period: int = 14) -> float | None:
    if period <= 0 or len(values) <= period:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(values[:-1], values[1:]):
        delta = float(current) - float(previous)
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((avg_gain * (period - 1)) + gain) / float(period)
        avg_loss = ((avg_loss * (period - 1)) + loss) / float(period)
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _bollinger(values: Sequence[float], period: int = 20, std_dev: float = 2.0) -> dict[str, float | None]:
    if period <= 0 or len(values) < period:
        return {"basis": None, "upper": None, "lower": None, "position": None}
    window = list(values[-period:])
    basis = sum(window) / float(period)
    deviation = pstdev(window) if len(window) > 1 else 0.0
    upper = basis + (deviation * std_dev)
    lower = basis - (deviation * std_dev)
    last = float(values[-1])
    position = None
    if upper != lower:
        position = (last - lower) / (upper - lower)
    return {"basis": basis, "upper": upper, "lower": lower, "position": position}


def _atr(bars: Sequence[Mapping[str, Any]], period: int = 14) -> float | None:
    if period <= 0 or len(bars) <= period:
        return None
    true_ranges: list[float] = []
    previous_close: float | None = None
    for bar in bars:
        high = _coerce_float(bar.get("high"))
        low = _coerce_float(bar.get("low"))
        close = _coerce_float(bar.get("close"))
        if high is None or low is None or close is None:
            continue
        if previous_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - previous_close), abs(low - previous_close))
        previous_close = close
        true_ranges.append(tr)
    if len(true_ranges) < period:
        return None
    return sum(true_ranges[-period:]) / float(period)


def _realized_volatility(values: Sequence[float], *, annualization: int = 252) -> float | None:
    if len(values) < 3:
        return None
    returns: list[float] = []
    for previous, current in zip(values[:-1], values[1:]):
        if previous <= 0 or current <= 0:
            continue
        returns.append((float(current) / float(previous)) - 1.0)
    if len(returns) < 2:
        return None
    deviation = pstdev(returns)
    return deviation * sqrt(float(annualization))


def _extract_candidate_symbols(payload: Any) -> list[str]:
    if not isinstance(payload, Mapping):
        return []
    direct_symbol = _normalize_symbol(payload.get("symbol"))
    if direct_symbol:
        return [direct_symbol]

    symbols: list[str] = []
    for key in ("candidates", "ranked_candidates", "opportunities"):
        raw_items = payload.get(key)
        if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
            continue
        for item in raw_items:
            if isinstance(item, Mapping):
                symbol = _normalize_symbol(item.get("symbol"))
                if symbol:
                    symbols.append(symbol)
    selected = payload.get("selected")
    if isinstance(selected, Mapping):
        symbol = _normalize_symbol(selected.get("symbol"))
        if symbol:
            symbols.append(symbol)
    return _dedupe_symbols(symbols)


def _extract_symbol_snapshot_map(config: Mapping[str, Any], *keys: str) -> dict[str, dict[str, Any]]:
    for key in keys:
        raw = config.get(key)
        if isinstance(raw, Mapping):
            result: dict[str, dict[str, Any]] = {}
            for symbol, payload in raw.items():
                normalized_symbol = _normalize_symbol(symbol)
                if normalized_symbol and isinstance(payload, Mapping):
                    result[normalized_symbol] = dict(payload)
            if result:
                return result
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            result = {}
            for entry in raw:
                if not isinstance(entry, Mapping):
                    continue
                symbol = _normalize_symbol(entry.get("symbol"))
                if not symbol:
                    continue
                result[symbol] = dict(entry)
            if result:
                return result
    return {}


def _option_snapshot_contracts(chain_payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = chain_payload.get("contracts")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _option_mid_price(snapshot: Mapping[str, Any]) -> float | None:
    for key in ("markPrice", "midpoint", "last", "close"):
        value = _coerce_float(snapshot.get(key))
        if value is not None:
            return value
    bid = _coerce_float(snapshot.get("bid"))
    ask = _coerce_float(snapshot.get("ask"))
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    return bid or ask


class StrategyStudioService:
    def __init__(
        self,
        *,
        workspace_store: StrategyStudioWorkspaceStore,
        signal_channel: str,
        market_data_service_url: str | None,
        market_data_request_timeout: float,
        publisher: PubSubChannel | None = None,
        llm_service: LlmService | None = None,
        audit_reporter: AuditEventReporter | None = None,
        market_data_client: MarketDataServiceClient | None = None,
    ) -> None:
        self._workspace_store = workspace_store
        self._signal_channel = signal_channel.strip() or "strategy_studio.trade_signals"
        self._market_data_service_url = (
            market_data_service_url.strip().rstrip("/") if isinstance(market_data_service_url, str) else None
        )
        self._market_data_request_timeout = max(1.0, float(market_data_request_timeout))
        self._publisher = publisher
        self._llm_service = llm_service
        self._audit_reporter = audit_reporter
        self._market_data_client = market_data_client

    def list_workspaces(self) -> StrategyStudioWorkspaceListResponse:
        return self._workspace_store.list_workspaces()

    def get_workspace(self, workspace_id: str | None = None) -> StrategyStudioWorkspaceResponse:
        return StrategyStudioWorkspaceResponse(
            workspace=self._workspace_store.get_workspace(workspace_id),
            updated_at=self._workspace_store.updated_at,
        )

    async def create_workspace(
        self,
        *,
        name: str | None = None,
        strategy_name: str | None = None,
    ) -> StrategyStudioWorkspaceResponse:
        created = await self._workspace_store.create_workspace(name=name, strategy_name=strategy_name)
        self._emit_audit_event(
            "strategy_studio.workspace.created",
            strategy_id=created.workspace.workspace_id,
            params={"workspace_id": created.workspace.workspace_id, "strategy_name": created.workspace.strategy_name},
        )
        return created

    async def select_workspace(self, workspace_id: str) -> StrategyStudioWorkspaceResponse:
        selected = await self._workspace_store.select_workspace(workspace_id)
        self._emit_audit_event(
            "strategy_studio.workspace.selected",
            strategy_id=workspace_id,
            params={"workspace_id": workspace_id},
        )
        return selected

    async def save_workspace(
        self,
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioWorkspaceResponse:
        saved = await self._workspace_store.save_workspace(workspace)
        self._emit_audit_event(
            "strategy_studio.workspace.saved",
            strategy_id=workspace.workspace_id,
            params={
                "workspace_id": workspace.workspace_id,
                "strategy_name": workspace.strategy_name,
                "watchlist_size": len(workspace.watchlist_symbols),
            },
        )
        return saved

    async def delete_workspace(self, workspace_id: str) -> bool:
        deleted = await self._workspace_store.delete_workspace(workspace_id)
        if deleted:
            self._emit_audit_event(
                "strategy_studio.workspace.deleted",
                strategy_id=workspace_id,
                params={"workspace_id": workspace_id},
            )
        return deleted

    async def update_binding(
        self,
        workspace_id: str,
        binding: StrategyStudioBinding,
    ) -> StrategyStudioWorkspaceResponse:
        workspace = self._workspace_store.get_workspace(workspace_id)
        workspace.binding = binding
        saved = await self._workspace_store.save_workspace(workspace)
        self._emit_audit_event(
            "strategy_studio.binding.updated",
            strategy_id=workspace.workspace_id,
            params={
                "workspace_id": workspace.workspace_id,
                "bound_strategy_id": binding.strategy_id,
                "online": binding.online,
            },
        )
        return saved

    def get_blueprint(self) -> StrategyStudioBlueprintResponse:
        return StrategyStudioBlueprintResponse(
            sourcePromptSummary=list(_WORKFLOW_SUMMARY),
            stages=[
                StrategyStudioStageDescriptor(
                    id="screener",
                    title="选标的",
                    objective="先准备股票与期权流量上下文，再由 AI 输出候选标的。",
                    llmModule="strategy_studio_screener",
                    auditStage="strategy_studio.screener",
                    inputs=["IB/market 数据", "候选池", "期权流量快照", "节点配置"],
                    outputs=["候选标的列表", "筛选理由与排序"],
                    timeframeRule="筛选观察窗口要和后续技术面与持仓周期一致。",
                ),
                StrategyStudioStageDescriptor(
                    id="technical",
                    title="技术面分析",
                    objective="先计算技术指标，再由 AI 对候选标的做技术面排序。",
                    llmModule="strategy_studio_technical",
                    auditStage="strategy_studio.technical",
                    inputs=["历史 K 线", "MA/RSI/MACD/Bollinger/ATR", "前序候选结果"],
                    outputs=["排序结果", "技术 thesis 与关键价位"],
                    timeframeRule="分析周期、执行周期和计划持仓天数需要对齐。",
                ),
                StrategyStudioStageDescriptor(
                    id="options",
                    title="定价",
                    objective="先准备标的与期权上下文，再由 AI 输出 entry、TP、SL。",
                    llmModule="strategy_studio_options",
                    auditStage="strategy_studio.options",
                    inputs=["期权链/Greeks/OI/Volume", "标的波动与关键价位", "前序技术结论"],
                    outputs=["定价结果", "entry / target / stop / rationale"],
                    timeframeRule="定价用到的 DTE、分析周期和计划持仓周期必须一致。",
                ),
                StrategyStudioStageDescriptor(
                    id="signal",
                    title="交易信号",
                    objective="将前序分析结果整理成标准化交易信号。",
                    llmModule="strategy_studio_signal",
                    auditStage="strategy_studio.signal",
                    inputs=["最终定价结果", "绑定策略", "数量与模式配置"],
                    outputs=["标准化交易信号", "发布前预览"],
                    timeframeRule="信号只表达 setup，不直接越过 strategy_service 触达 orders。",
                ),
            ],
        )

    async def check_options_capability(self) -> StrategyStudioOptionsCapabilityResponse:
        base_url = self._market_data_service_url
        if not base_url:
            return StrategyStudioOptionsCapabilityResponse(
                available=False,
                marketDataUrl=None,
                contractSupport=False,
                optionChainSupport=False,
                greeksSnapshotSupport=False,
                readiness="blocked",
                missingCapabilities=["market_data_service_url"],
                notes=["未配置 market_data 服务地址，无法进行期权能力验证。"],
                raw={},
            )

        try:
            async with httpx.AsyncClient(timeout=self._market_data_request_timeout) as client:
                response = await client.get(f"{base_url}/market/options/capabilities")
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            return StrategyStudioOptionsCapabilityResponse(
                available=False,
                marketDataUrl=base_url,
                contractSupport=False,
                optionChainSupport=False,
                greeksSnapshotSupport=False,
                readiness="blocked",
                missingCapabilities=["market_data_connectivity"],
                notes=[f"调用 market_data 期权能力接口失败: {exc}"],
                raw={},
            )

        missing = payload.get("missing_capabilities")
        notes = payload.get("notes")
        return StrategyStudioOptionsCapabilityResponse(
            available=bool(payload.get("available")),
            marketDataUrl=base_url,
            contractSupport=bool(payload.get("contract_support")),
            optionChainSupport=bool(payload.get("option_chain_support")),
            greeksSnapshotSupport=bool(payload.get("greeks_snapshot_support")),
            readiness=str(payload.get("readiness") or "blocked"),
            missingCapabilities=list(missing) if isinstance(missing, list) else [],
            notes=list(notes) if isinstance(notes, list) else [],
            raw=dict(payload) if isinstance(payload, Mapping) else {},
        )

    def build_strategy_draft(
        self,
        symbol: str | None = None,
        *,
        workspace_id: str | None = None,
    ) -> StrategyStudioStrategyDraftResponse:
        workspace = self._workspace_store.get_workspace(workspace_id)
        selected_symbol = self._resolve_primary_symbol(workspace, symbol)
        parameters = [
            {"name": "workflow_id", "type": "str", "value": workspace.workspace_id},
            {"name": "signal_source", "type": "str", "value": "strategy_studio"},
            {"name": "default_quantity", "type": "int", "value": workspace.signal.default_quantity},
            {"name": "holding_period_days", "type": "int", "value": workspace.technical.holding_period_days},
            {"name": "execution_interval", "type": "str", "value": workspace.technical.execution_interval},
            {"name": "analysis_interval", "type": "str", "value": workspace.technical.primary_interval},
            {
                "name": "symbol_whitelist",
                "type": "list",
                "value": list(dict.fromkeys(workspace.watchlist_symbols)),
            },
        ]
        payload = {
            "name": workspace.strategy_name,
            "symbol": selected_symbol or "",
            "mode": workspace.signal.mode,
            "templateId": workspace.signal.strategy_template,
            "description": "Strategy Studio workflow execution strategy.",
            "enabled": True,
            "active": False,
            "tags": ["strategy-studio", "ai", "workflow"],
            "parameters": parameters,
        }
        notes: list[str] = []
        if not selected_symbol:
            notes.append("当前工作台未指定默认 symbol，创建策略前建议先在 watchlist 中指定主交易标的。")
        if workspace.binding.strategy_id:
            notes.append(f"当前工作台已绑定策略 {workspace.binding.strategy_id}。")
        notes.append("该策略实例只消费 Strategy Studio 信号，不会绕过 strategy_service 直接访问 orders。")
        return StrategyStudioStrategyDraftResponse(strategyPayload=payload, notes=notes)

    async def publish_signal(
        self,
        request: StrategyStudioSignalPublishRequest,
    ) -> StrategyStudioSignalPublishResponse:
        if self._publisher is None:
            raise RuntimeError("Redis publisher is not configured")
        workspace = self._workspace_store.get_workspace()
        payload = {
            "id": f"studio-signal-{uuid4().hex[:12]}",
            "created_at": datetime.now(UTC).isoformat(),
            "type": "news_signal",
            "stream": "news_signal",
            "signal_source": "strategy_studio",
            "workflow_id": workspace.workspace_id,
            "strategy": request.strategy_name or workspace.strategy_name,
            "strategy_name": request.strategy_name or workspace.strategy_name,
            "strategy_id": request.strategy_id or workspace.binding.strategy_id,
            "symbol": request.symbol.strip().upper(),
            "action": request.action,
            "quantity": int(max(request.quantity, 1)),
            "reason": request.reason,
            "entry_price": request.entry_price,
            "take_profit": request.take_profit,
            "stop_loss": request.stop_loss,
            "metadata": {
                "workspace_id": workspace.workspace_id,
                "analysis_interval": workspace.technical.primary_interval,
                "execution_interval": workspace.technical.execution_interval,
                "holding_period_days": workspace.technical.holding_period_days,
                **dict(request.metadata),
            },
        }
        await self._publisher.publish(self._signal_channel, payload)
        self._emit_audit_event(
            "strategy_studio.signal.published",
            strategy_id=workspace.workspace_id,
            symbols=[payload["symbol"]],
            params={
                "workspace_id": workspace.workspace_id,
                "target_strategy_id": payload["strategy_id"],
                "channel": self._signal_channel,
                "strategy_name": payload["strategy_name"],
                "action": payload["action"],
                "quantity": payload["quantity"],
            },
        )
        return StrategyStudioSignalPublishResponse(
            published=True,
            channel=self._signal_channel,
            payload=payload,
        )

    async def run_stage(
        self,
        request: StrategyStudioStageRunRequest,
    ) -> StrategyStudioStageRunResponse:
        llm_service = self._llm_service
        if llm_service is None:
            return StrategyStudioStageRunResponse(
                ok=False,
                stageId=request.stage_id,
                llmModule=_STAGE_TO_LLM_MODULE[request.stage_id],
                error="LLM service is not configured",
                dataContext={},
            )

        workspace = request.workspace or self._workspace_store.get_workspace()
        node, node_index = self._resolve_requested_node(workspace, request)
        node_id = node.node_id if node is not None else str(request.variables.get("nodeId") or request.stage_id).strip()
        previous_stage_results = self._collect_previous_stage_results(workspace, until_index=node_index)
        data_context: dict[str, Any] = {}

        try:
            data_context = await self._build_stage_data_context(
                workspace=workspace,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
            variables = self._build_stage_variables(
                workspace=workspace,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
                data_context=data_context,
            )
            result = await llm_service.run(
                module=_STAGE_TO_LLM_MODULE[request.stage_id],
                variables=variables,
                template_id=request.template_id or variables.get("prompt_template_id"),
                request_id=f"strategy-studio-{workspace.workspace_id}-{node_id}-{uuid4().hex[:8]}",
            )
            error_message = result.error
            ok = result.ok
            text = result.text
            json_payload = result.json_payload
            duration_ms = result.duration_ms
            model = result.model
            log_id = result.log_id
        except Exception as exc:
            ok = False
            text = None
            json_payload = None
            error_message = str(exc)
            duration_ms = None
            model = None
            log_id = None

        audit_event_id = self._emit_audit_event(
            "strategy_studio.stage.ran",
            strategy_id=workspace.workspace_id,
            level="info" if ok else "error",
            params={
                "workspace_id": workspace.workspace_id,
                "node_id": node_id,
                "stage_id": request.stage_id,
                "ok": ok,
                "model": model,
                "duration_ms": duration_ms,
                "log_id": log_id,
                "error": error_message,
                "data_context_keys": sorted(data_context.keys()),
            },
        )
        if node_id:
            updated_workspace = workspace.model_copy(deep=True)
            stage_runs = dict(updated_workspace.stage_runs)
            stage_runs[node_id] = StrategyStudioNodeRunState(
                nodeId=node_id,
                stageId=request.stage_id,
                ok=ok,
                updatedAt=datetime.now(UTC).isoformat(),
                jsonPayload=json_payload,
                dataContext=data_context,
                text=text,
                error=error_message,
                durationMs=duration_ms,
                model=model,
                logId=log_id,
                auditEventId=audit_event_id,
            )
            updated_workspace.stage_runs = stage_runs
            await self._workspace_store.save_workspace(updated_workspace)
        return StrategyStudioStageRunResponse(
            ok=ok,
            stageId=request.stage_id,
            llmModule=_STAGE_TO_LLM_MODULE[request.stage_id],
            text=text,
            jsonPayload=json_payload,
            dataContext=data_context,
            error=error_message,
            durationMs=duration_ms,
            model=model,
            logId=log_id,
        )

    def _resolve_requested_node(
        self,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
    ) -> tuple[StrategyStudioWorkflowNode | None, int]:
        requested_node_id = str(request.variables.get("nodeId") or "").strip()
        for index, node in enumerate(workspace.workflow_nodes):
            if requested_node_id and node.node_id == requested_node_id:
                return node, index
        for index, node in enumerate(workspace.workflow_nodes):
            if node.stage_id == request.stage_id:
                return node, index
        return None, len(workspace.workflow_nodes)

    def _collect_previous_stage_results(
        self,
        workspace: StrategyStudioWorkspace,
        *,
        until_index: int,
    ) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for index, node in enumerate(workspace.workflow_nodes):
            if index >= until_index:
                break
            state = workspace.stage_runs.get(node.node_id)
            if state is None:
                continue
            items[node.node_id] = {
                "nodeId": node.node_id,
                "stageId": node.stage_id,
                "title": node.title,
                "ok": state.ok,
                "updatedAt": state.updated_at,
                "jsonPayload": state.json_payload,
                "dataContext": state.data_context,
                "text": state.text,
                "error": state.error,
                "durationMs": state.duration_ms,
                "model": state.model,
                "logId": state.log_id,
                "auditEventId": state.audit_event_id,
            }
        return items

    async def _build_stage_data_context(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        if request.stage_id == "screener":
            return await self._build_screener_data_context(
                workspace=workspace,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        if request.stage_id == "technical":
            return await self._build_technical_data_context(
                workspace=workspace,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        if request.stage_id == "options":
            return await self._build_options_data_context(
                workspace=workspace,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        return self._build_signal_data_context(
            workspace=workspace,
            request=request,
            previous_stage_results=previous_stage_results,
        )

    async def _build_screener_data_context(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        node: StrategyStudioWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        top_candidates = _coerce_int(
            node_config.get("top_candidates", workspace.screener.top_candidates),
            default=workspace.screener.top_candidates,
        )
        shortlist_size = _coerce_int(
            node_config.get("shortlist_size", workspace.screener.shortlist_size),
            default=workspace.screener.shortlist_size,
        )
        threshold = _coerce_float(
            node_config.get("monthly_change_threshold_pct", workspace.screener.monthly_change_threshold_pct)
        )
        monthly_threshold = threshold if threshold is not None else workspace.screener.monthly_change_threshold_pct
        watchlist = _dedupe_symbols(workspace.watchlist_symbols)[: max(top_candidates, 1)]
        flow_snapshots = _extract_symbol_snapshot_map(
            node_config,
            "optionFlowSnapshots",
            "option_flow_snapshots",
            "optionFlowData",
            "option_flow_data",
        )
        notes: list[str] = []
        if not flow_snapshots:
            notes.append("当前节点未提供期权流量快照，Flow Premium / IV Rank / Flow Direction 将保持为空。")

        scanner_results: list[dict[str, Any]] = []
        scanner_subscription = node_config.get("scannerSubscription", node_config.get("scanner_subscription"))
        scanner_filters = node_config.get("scannerFilters", node_config.get("scanner_filters"))
        if self._market_data_client is not None and isinstance(scanner_subscription, Mapping):
            try:
                results = await self._market_data_client.run_scanner(
                    dict(scanner_subscription),
                    list(scanner_filters) if isinstance(scanner_filters, list) else None,
                )
                scanner_results = [dict(item) for item in results if isinstance(item, Mapping)]
            except Exception as exc:
                notes.append(f"IB scanner 查询失败，已回退到 watchlist 历史数据模式: {exc}")

        scanner_symbols = _dedupe_symbols(
            [
                item.get("symbol")
                for item in scanner_results
                if isinstance(item, Mapping)
            ]
        )
        symbols_to_measure = scanner_symbols or watchlist
        metrics: list[dict[str, Any]] = []
        notes.append("IV Rank 当前使用 IB 近端期权链的横截面 IV 百分位代理值，不是严格的 52 周 IV Rank。")
        for symbol in symbols_to_measure[:top_candidates]:
            bars = await self._fetch_symbol_bars(symbol, timeframe=workspace.technical.primary_interval, lookback_days=90)
            option_chain_summary = await self._fetch_option_chain_summary(
                symbol,
                target_dte_days=workspace.options.target_dte_days,
                min_dte_days=max(0, workspace.options.target_dte_days - 4),
                max_dte_days=max(workspace.options.max_dte_days, workspace.options.target_dte_days + 4),
                strike_count=2,
            )
            metrics.append(
                self._build_screener_symbol_snapshot(
                    symbol=symbol,
                    bars=bars,
                    flow_snapshot=flow_snapshots.get(symbol),
                    option_chain_summary=option_chain_summary,
                    monthly_threshold=monthly_threshold,
                )
            )
        eligible = [item for item in metrics if item.get("passes_momentum_filter") is True]
        eligible.sort(
            key=lambda item: (
                _coerce_float(item.get("monthly_roc_pct")) or float("-inf"),
                _coerce_float(item.get("relative_volume")) or float("-inf"),
            ),
            reverse=True,
        )
        return {
            "stage": "screener",
            "workflowIntent": "prepare_data_then_ai_analysis",
            "watchlistSymbols": watchlist,
            "scannerResults": scanner_results[:top_candidates],
            "symbolsMeasured": symbols_to_measure[:top_candidates],
            "monthlyChangeThresholdPct": monthly_threshold,
            "shortlistSize": shortlist_size,
            "expectedOptionFlowFields": list(_FLOW_FIELD_KEYS),
            "marketSnapshots": metrics,
            "eligibleSymbols": eligible[:shortlist_size],
            "previousStageResults": dict(previous_stage_results),
            "notes": notes,
        }

    async def _build_technical_data_context(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        explicit_symbol = _normalize_symbol(request.symbol)
        candidate_symbols = (
            [explicit_symbol]
            if explicit_symbol
            else self._resolve_symbols_from_previous_results(previous_stage_results)
        )
        if not candidate_symbols:
            candidate_symbols = _dedupe_symbols(workspace.watchlist_symbols)[:10]
        top_ranked = _coerce_int(
            node_config.get("top_ranked", workspace.screener.shortlist_size),
            default=workspace.screener.shortlist_size,
        )
        metrics: list[dict[str, Any]] = []
        for symbol in candidate_symbols[:10]:
            bars = await self._fetch_symbol_bars(symbol, timeframe=workspace.technical.primary_interval, lookback_days=220)
            metrics.append(self._build_technical_snapshot(symbol, bars))
        return {
            "stage": "technical",
            "workflowIntent": "calculate_indicators_then_ai_analysis",
            "analysisInterval": workspace.technical.primary_interval,
            "executionInterval": workspace.technical.execution_interval,
            "holdingPeriodDays": workspace.technical.holding_period_days,
            "requestedTopRanked": top_ranked,
            "candidateSymbols": candidate_symbols[:10],
            "technicalSnapshots": metrics,
            "previousStageResults": dict(previous_stage_results),
            "notes": [],
        }

    async def _build_options_data_context(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        explicit_symbol = _normalize_symbol(request.symbol)
        symbols = [explicit_symbol] if explicit_symbol else self._resolve_symbols_from_previous_results(previous_stage_results)
        if not symbols:
            symbols = _dedupe_symbols(workspace.watchlist_symbols)[:3]
        symbols = symbols[:3]
        capability = await self.check_options_capability()
        chain_snapshots = _extract_symbol_snapshot_map(
            node_config,
            "optionChainSnapshots",
            "option_chain_snapshots",
            "optionChainData",
            "option_chain_data",
        )
        notes = list(capability.notes)
        if capability.option_chain_support is False and not chain_snapshots:
            notes.append("当前系统尚未提供标准化期权链查询；可先通过节点配置注入 option chain snapshot 进行验证。")
        underlyings: list[dict[str, Any]] = []
        option_chains: list[dict[str, Any]] = []
        for symbol in symbols:
            bars = await self._fetch_symbol_bars(symbol, timeframe=workspace.technical.primary_interval, lookback_days=120)
            underlyings.append(self._build_underlying_snapshot(symbol, bars))
            chain_payload = chain_snapshots.get(symbol)
            if chain_payload is None:
                fetched_chain = await self._fetch_option_chain_summary(
                    symbol,
                    target_dte_days=workspace.options.target_dte_days,
                    min_dte_days=max(0, workspace.options.target_dte_days - 3),
                    max_dte_days=max(workspace.options.max_dte_days, workspace.options.target_dte_days + 5),
                    strike_count=3,
                )
                chain_payload = dict(fetched_chain) if fetched_chain else None
            option_chains.append(
                {
                    "symbol": symbol,
                    "available": isinstance(chain_payload, Mapping),
                    "contracts": self._normalize_option_chain_snapshot(chain_payload),
                }
            )
        return {
            "stage": "options",
            "workflowIntent": "prepare_options_context_then_ai_analysis",
            "targetDteDays": workspace.options.target_dte_days,
            "maxDteDays": workspace.options.max_dte_days,
            "capability": capability.model_dump(by_alias=True),
            "symbols": symbols,
            "underlyingSnapshots": underlyings,
            "optionChains": option_chains,
            "previousStageResults": dict(previous_stage_results),
            "notes": notes,
        }

    def _build_signal_data_context(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        selected_setup = self._extract_selected_setup(previous_stage_results)
        explicit_symbol = _normalize_symbol(request.symbol)
        return {
            "stage": "signal",
            "workflowIntent": "normalize_setup_into_trade_signal",
            "symbol": explicit_symbol or _normalize_symbol(selected_setup.get("symbol")) or self._resolve_primary_symbol(workspace, None),
            "selectedSetup": selected_setup,
            "binding": workspace.binding.model_dump(by_alias=True),
            "defaultQuantity": workspace.signal.default_quantity,
            "signalChannel": workspace.signal.channel,
            "mode": workspace.signal.mode,
            "previousStageResults": dict(previous_stage_results),
            "notes": [],
        }

    def _build_stage_variables(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
        data_context: Mapping[str, Any],
    ) -> dict[str, Any]:
        base = {
            "workspace": workspace.model_dump(by_alias=True),
            "watchlist_symbols": workspace.watchlist_symbols,
            "holding_period_days": workspace.technical.holding_period_days,
            "analysis_interval": workspace.technical.primary_interval,
            "execution_interval": workspace.technical.execution_interval,
            "target_dte_days": workspace.options.target_dte_days,
            "source_prompt_summary": list(_WORKFLOW_SUMMARY),
            "workflow_summary": list(_WORKFLOW_SUMMARY),
            "workflow_nodes": [workflow_node.model_dump(by_alias=True) for workflow_node in workspace.workflow_nodes],
            "previous_stage_results": dict(previous_stage_results),
            "data_context": dict(data_context),
            **dict(request.variables),
        }
        if node is not None:
            base.setdefault("node_config", dict(node.config))
            base.setdefault("node_title", node.title)
            if request.template_id is None and node.prompt_template_id:
                base.setdefault("prompt_template_id", node.prompt_template_id)
        if request.symbol:
            base["symbol"] = request.symbol.strip().upper()
        elif request.stage_id == "signal":
            signal_symbol = _normalize_symbol(data_context.get("symbol"))
            if signal_symbol:
                base["symbol"] = signal_symbol
        else:
            symbols = self._resolve_symbols_from_data_context(data_context)
            if symbols:
                base["symbol"] = symbols[0]
        return base

    async def _fetch_symbol_bars(
        self,
        symbol: str,
        *,
        timeframe: str,
        lookback_days: int,
    ) -> list[dict[str, Any]]:
        client = self._market_data_client
        if client is None:
            raise RuntimeError("Market data client is not configured")
        try:
            response = await client.fetch_historical(
                symbol=symbol,
                timeframe=timeframe,
                start=datetime.now(UTC) - timedelta(days=max(lookback_days, 5)),
                end=datetime.now(UTC),
                source="ib",
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to load historical bars for {symbol} ({timeframe}): {exc}"
            ) from exc
        if not response.items:
            raise RuntimeError(f"No historical bars returned for {symbol} ({timeframe})")
        return _bars_to_dicts(response.items)

    async def _fetch_option_chain_summary(
        self,
        symbol: str,
        *,
        target_dte_days: int,
        min_dte_days: int,
        max_dte_days: int,
        strike_count: int,
    ) -> dict[str, Any] | None:
        client = self._market_data_client
        if client is None:
            raise RuntimeError("Market data client is not configured")
        try:
            payload = await client.fetch_option_chain(
                symbol=symbol,
                target_dte_days=target_dte_days,
                min_dte_days=min_dte_days,
                max_dte_days=max_dte_days,
                strike_count=strike_count,
                include_quotes=True,
            )
        except Exception as exc:
            raise RuntimeError(f"Failed to load option chain for {symbol}: {exc}") from exc
        payload_dict = payload.model_dump(mode="json")
        raw_contracts = payload_dict.get("contracts")
        if not isinstance(raw_contracts, Sequence) or isinstance(raw_contracts, (str, bytes)) or not raw_contracts:
            raise RuntimeError(f"Option chain for {symbol} returned no contracts")
        return payload_dict

    def _build_screener_symbol_snapshot(
        self,
        *,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
        flow_snapshot: Mapping[str, Any] | None,
        option_chain_summary: Mapping[str, Any] | None,
        monthly_threshold: float,
    ) -> dict[str, Any]:
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        volumes = [_coerce_float(bar.get("volume")) for bar in bars]
        close_values = [value for value in closes if value is not None]
        volume_values = [value for value in volumes if value is not None]
        last_close = close_values[-1] if close_values else None
        monthly_roc = None
        if len(close_values) >= 22 and close_values[-22] not in (None, 0):
            monthly_roc = ((close_values[-1] / close_values[-22]) - 1.0) * 100.0
        average_volume_20 = mean(volume_values[-20:]) if len(volume_values) >= 20 else None
        latest_volume = volume_values[-1] if volume_values else None
        relative_volume = None
        if average_volume_20 not in (None, 0) and latest_volume is not None:
            relative_volume = latest_volume / average_volume_20
        snapshot = dict(flow_snapshot or {})
        contracts = _option_snapshot_contracts(option_chain_summary or {})
        call_premium = 0.0
        put_premium = 0.0
        iv_values: list[float] = []
        for item in contracts:
            chain_snapshot = item.get("snapshot")
            if not isinstance(chain_snapshot, Mapping):
                continue
            volume = _coerce_float(chain_snapshot.get("volume")) or 0.0
            mid_price = _option_mid_price(chain_snapshot) or 0.0
            premium = mid_price * volume * 100.0
            right = str(item.get("right") or "").strip().upper()
            if right == "P":
                put_premium += premium
            else:
                call_premium += premium
            model_greeks = chain_snapshot.get("modelGreeks")
            if isinstance(model_greeks, Mapping):
                iv = _coerce_float(model_greeks.get("impliedVol"))
                if iv is not None:
                    iv_values.append(iv)
            implied = _coerce_float(chain_snapshot.get("impliedVolatility"))
            if implied is not None:
                iv_values.append(implied)
        derived_flow_premium = call_premium + put_premium
        derived_flow_direction = "BALANCED"
        if call_premium > put_premium * 1.2:
            derived_flow_direction = "CALL_HEAVY"
        elif put_premium > call_premium * 1.2:
            derived_flow_direction = "PUT_HEAVY"
        iv_rank_proxy = None
        if iv_values:
            sorted_ivs = sorted(iv_values)
            median_iv = sorted_ivs[len(sorted_ivs) // 2]
            low = sorted_ivs[0]
            high = sorted_ivs[-1]
            if high > low:
                iv_rank_proxy = ((median_iv - low) / (high - low)) * 100.0
        flow_direction = str(snapshot.get("flow_direction")).strip().upper() if snapshot.get("flow_direction") else None
        abnormal_options_activity = snapshot.get("abnormal_options_activity")
        if abnormal_options_activity is None:
            abnormal_options_activity = snapshot.get("abnormalOptionsActivity")
        if abnormal_options_activity is None and derived_flow_premium > 0:
            abnormal_options_activity = True
        passes_momentum_filter = monthly_roc is not None and monthly_roc >= monthly_threshold
        return {
            "symbol": symbol,
            "close": last_close,
            "monthly_roc_pct": monthly_roc,
            "average_volume_20d": average_volume_20,
            "latest_volume": latest_volume,
            "relative_volume": _coerce_float(snapshot.get("relative_volume")) or _coerce_float(snapshot.get("relativeVolume")) or relative_volume,
            "flow_premium": _coerce_float(snapshot.get("flow_premium")) or _coerce_float(snapshot.get("flowPremium")) or derived_flow_premium,
            "iv_rank": _coerce_float(snapshot.get("iv_rank")) or _coerce_float(snapshot.get("ivRank")) or iv_rank_proxy,
            "flow_direction": flow_direction or derived_flow_direction,
            "abnormal_options_activity": abnormal_options_activity,
            "passes_momentum_filter": passes_momentum_filter,
            "market_data_points": len(bars),
            "option_chain_summary": dict(option_chain_summary or {}),
            "data_status": "partial" if not flow_snapshot else "ready",
        }

    def _build_technical_snapshot(
        self,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        values = [value for value in closes if value is not None]
        volumes = [_coerce_float(bar.get("volume")) for bar in bars]
        volume_values = [value for value in volumes if value is not None]
        ema12 = _ema_series(values, 12)
        ema26 = _ema_series(values, 26)
        macd_line = None
        macd_signal = None
        macd_hist = None
        if ema12 and ema26 and len(ema12) == len(ema26):
            macd_series = [fast - slow for fast, slow in zip(ema12, ema26)]
            signal_series = _ema_series(macd_series, 9)
            if macd_series:
                macd_line = macd_series[-1]
            if signal_series:
                macd_signal = signal_series[-1]
            if macd_line is not None and macd_signal is not None:
                macd_hist = macd_line - macd_signal
        bollinger = _bollinger(values, 20)
        average_volume_20 = mean(volume_values[-20:]) if len(volume_values) >= 20 else None
        latest_volume = volume_values[-1] if volume_values else None
        relative_volume = None
        if average_volume_20 not in (None, 0) and latest_volume is not None:
            relative_volume = latest_volume / average_volume_20
        return {
            "symbol": symbol,
            "close": values[-1] if values else None,
            "sma20": _sma(values, 20),
            "sma50": _sma(values, 50),
            "sma200": _sma(values, 200),
            "rsi14": _rsi(values, 14),
            "macd": {
                "line": macd_line,
                "signal": macd_signal,
                "histogram": macd_hist,
            },
            "bollinger": bollinger,
            "atr14": _atr(bars, 14),
            "monthly_roc_pct": ((values[-1] / values[-22]) - 1.0) * 100.0 if len(values) >= 22 and values[-22] not in (None, 0) else None,
            "realized_volatility_20d": _realized_volatility(values[-21:]) if len(values) >= 21 else None,
            "relative_volume": relative_volume,
            "average_volume_20d": average_volume_20,
            "latest_volume": latest_volume,
            "recent_high_20d": max(values[-20:]) if len(values) >= 20 else None,
            "recent_low_20d": min(values[-20:]) if len(values) >= 20 else None,
            "bars": len(values),
        }

    def _build_underlying_snapshot(
        self,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        values = [value for value in closes if value is not None]
        return {
            "symbol": symbol,
            "close": values[-1] if values else None,
            "atr14": _atr(bars, 14),
            "realized_volatility_20d": _realized_volatility(values[-21:]) if len(values) >= 21 else None,
            "recent_high_20d": max(values[-20:]) if len(values) >= 20 else None,
            "recent_low_20d": min(values[-20:]) if len(values) >= 20 else None,
            "monthly_roc_pct": ((values[-1] / values[-22]) - 1.0) * 100.0 if len(values) >= 22 and values[-22] not in (None, 0) else None,
            "bars": len(values),
        }

    def _normalize_option_chain_snapshot(
        self,
        payload: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        if not isinstance(payload, Mapping):
            return []
        raw_contracts = payload.get("contracts", payload.get("items", payload.get("options")))
        if not isinstance(raw_contracts, Sequence) or isinstance(raw_contracts, (str, bytes)):
            return []
        contracts: list[dict[str, Any]] = []
        for item in raw_contracts:
            if not isinstance(item, Mapping):
                continue
            snapshot = item.get("snapshot")
            snapshot_mapping = snapshot if isinstance(snapshot, Mapping) else {}
            model_greeks = snapshot_mapping.get("modelGreeks")
            model_greeks_mapping = model_greeks if isinstance(model_greeks, Mapping) else {}
            contracts.append(
                {
                    "contract": item.get("localSymbol")
                    or (item.get("contract").get("localSymbol") if isinstance(item.get("contract"), Mapping) else None)
                    or item.get("contract"),
                    "expiry": item.get("expiry")
                    or (item.get("contract").get("lastTradeDateOrContractMonth") if isinstance(item.get("contract"), Mapping) else None)
                    or item.get("lastTradeDateOrContractMonth"),
                    "dte_days": _coerce_float(item.get("dte_days") or item.get("dteDays")),
                    "strike": _coerce_float(item.get("strike")),
                    "right": item.get("right")
                    or (item.get("contract").get("right") if isinstance(item.get("contract"), Mapping) else None),
                    "bid": _coerce_float(snapshot_mapping.get("bid")),
                    "ask": _coerce_float(snapshot_mapping.get("ask")),
                    "mid": _option_mid_price(snapshot_mapping),
                    "last": _coerce_float(snapshot_mapping.get("last")),
                    "delta": _coerce_float(model_greeks_mapping.get("delta")),
                    "gamma": _coerce_float(model_greeks_mapping.get("gamma")),
                    "theta": _coerce_float(model_greeks_mapping.get("theta")),
                    "vega": _coerce_float(model_greeks_mapping.get("vega")),
                    "iv": _coerce_float(model_greeks_mapping.get("impliedVol"))
                    or _coerce_float(snapshot_mapping.get("impliedVolatility")),
                    "open_interest": _coerce_float(snapshot_mapping.get("callOpenInterest"))
                    or _coerce_float(snapshot_mapping.get("putOpenInterest"))
                    or _coerce_float(item.get("open_interest") or item.get("openInterest")),
                    "volume": _coerce_float(snapshot_mapping.get("volume")) or _coerce_float(item.get("volume")),
                }
            )
        return contracts

    def _resolve_symbols_from_previous_results(
        self,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> list[str]:
        symbols: list[str] = []
        for state in previous_stage_results.values():
            payload = state.get("jsonPayload")
            symbols.extend(_extract_candidate_symbols(payload))
        return _dedupe_symbols(symbols)

    def _resolve_symbols_from_data_context(self, data_context: Mapping[str, Any]) -> list[str]:
        collected: list[str] = []
        for key in ("symbols", "candidateSymbols", "watchlistSymbols"):
            raw = data_context.get(key)
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                collected.extend(raw)
        eligible = data_context.get("eligibleSymbols")
        if isinstance(eligible, Sequence) and not isinstance(eligible, (str, bytes)):
            for item in eligible:
                if isinstance(item, Mapping):
                    collected.append(item.get("symbol"))
        return _dedupe_symbols(collected)

    def _extract_selected_setup(
        self,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        for state in reversed(list(previous_stage_results.values())):
            payload = state.get("jsonPayload")
            if not isinstance(payload, Mapping):
                continue
            selected = payload.get("selected")
            if isinstance(selected, Mapping):
                return dict(selected)
            opportunities = payload.get("opportunities")
            if isinstance(opportunities, Sequence) and opportunities and isinstance(opportunities[0], Mapping):
                return dict(opportunities[0])
            if payload.get("action") and payload.get("symbol"):
                return dict(payload)
        return {}

    @staticmethod
    def _resolve_primary_symbol(
        workspace: StrategyStudioWorkspace,
        preferred: str | None,
    ) -> str | None:
        if isinstance(preferred, str) and preferred.strip():
            return preferred.strip().upper()
        for symbol in workspace.watchlist_symbols:
            if isinstance(symbol, str) and symbol.strip():
                return symbol.strip().upper()
        return None

    def _emit_audit_event(
        self,
        event_name: str,
        *,
        strategy_id: str | None = None,
        symbols: list[str] | None = None,
        params: Mapping[str, Any] | None = None,
        level: str = "info",
    ) -> str | None:
        reporter = self._audit_reporter
        if reporter is None:
            return None
        return reporter.emit_nowait(
            event_name=event_name,
            stage="strategy_studio_pipeline",
            level=level,
            strategy_id=strategy_id,
            symbols=symbols or [],
            params=params or {},
        )
