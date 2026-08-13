"""Asynchronous, action-free Screener preview execution."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.broker.dto import (
    BrokerHistoricalNewsRequest,
    HistoricalBar,
    ScreenerDiscoveryRequest,
    ScreenerSnapshot,
    ScreenerSymbolRow,
)
from ati_shared_sdk.common.workflow_runtime import (
    FormulaSessionContext,
    evaluate_formula_features,
)

from .broker_runner_client import ScreenersBrokerRunnerClient
from .classification import empty_classification, normalize_ib_classification
from .compiler import CompiledScreenerPlan, ScreenerDefinition
from .repository import ScreenersRepository
from .runtime import evaluate_condition


class PreviewStage(StrEnum):
    DISCOVERY = "DISCOVERY"
    FIELDS = "FIELDS"
    CUSTOM_FIELDS = "CUSTOM_FIELDS"
    FILTERS = "FILTERS"


_STAGE_ORDER = {
    PreviewStage.DISCOVERY: 1,
    PreviewStage.FIELDS: 2,
    PreviewStage.CUSTOM_FIELDS: 3,
    PreviewStage.FILTERS: 4,
}


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    throughStage: PreviewStage = PreviewStage.FILTERS
    maxSymbols: int = Field(default=10, ge=1, le=50)


class PreviewAccepted(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runId: str
    screenerId: str
    revision: int
    status: str = "QUEUED"
    throughStage: PreviewStage
    actionsDisabled: bool = True
    eventChannel: str


class DraftPreviewRequest(PreviewRequest):
    definition: ScreenerDefinition


class TransientPreviewRepository:
    """Collect preview output in memory without creating a Screener Definition."""

    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.stages: dict[str, dict[str, dict[str, Any]]] = {}
        self.finished = asyncio.Event()

    async def create_preview_run(
        self, screener_id: str, *, revision: int, through_stage: str
    ) -> dict[str, Any]:
        run_id = f"draft-preview-{uuid4().hex}"
        self.runs[run_id] = {
            "run_id": run_id,
            "screener_id": screener_id,
            "revision": revision,
            "status": "QUEUED",
            "throughStage": through_stage,
        }
        return dict(self.runs[run_id])

    async def begin_preview_run(self, run_id: str) -> None:
        self.runs[run_id]["status"] = "RUNNING"

    async def finish_preview_run(
        self, run_id: str, *, status: str, counts: dict[str, Any]
    ) -> None:
        self.runs[run_id].update(status=status, counts=counts)
        self.finished.set()

    async def save_preview_stage(self, run_id: str, **kwargs: Any) -> None:
        self.stages.setdefault(run_id, {})[str(kwargs["stage_key"])] = kwargs

    async def preview_cancel_requested(self, run_id: str) -> bool:
        return False

    async def fail_interrupted_previews(self) -> int:
        return 0

    async def get_preview_run(self, run_id: str) -> dict[str, Any]:
        if run_id not in self.runs:
            raise KeyError("screener_preview_not_found")
        payload = dict(self.runs[run_id])
        payload["stages"] = [
            {
                "stage_key": stage_key,
                "status": stage["status"],
                "input_count": stage["input_count"],
                "output_count": stage["output_count"],
                "input": stage["input_payload"],
                "output": stage["output_payload"],
                "error": stage.get("error_payload") or {},
            }
            for stage_key, stage in sorted(
                self.stages.get(run_id, {}).items(),
                key=lambda item: int(item[1]["logical_order"]),
            )
        ]
        return payload

    async def preview_stage_symbols(
        self, run_id: str, stage_key: str, *, offset: int, limit: int
    ) -> dict[str, Any]:
        stage = self.stages.get(run_id, {}).get(stage_key)
        if stage is None:
            raise KeyError("screener_preview_stage_not_found")
        rows = list(stage.get("symbols") or [])
        return {
            "items": rows[offset : offset + limit],
            "offset": offset,
            "limit": limit,
            "total": len(rows),
        }

class PreviewRedis(Protocol):
    async def publish(self, channel: str, message: str) -> Any: ...


class PreviewRepository(Protocol):
    async def create_preview_run(
        self, screener_id: str, *, revision: int, through_stage: str
    ) -> dict[str, Any]: ...

    async def begin_preview_run(self, run_id: str) -> None: ...

    async def finish_preview_run(
        self, run_id: str, *, status: str, counts: dict[str, Any]
    ) -> None: ...

    async def save_preview_stage(self, run_id: str, **kwargs: Any) -> None: ...

    async def preview_cancel_requested(self, run_id: str) -> bool: ...

    async def fail_interrupted_previews(self) -> int: ...


class PreviewBroker(Protocol):
    async def stream_discovery(
        self, request: ScreenerDiscoveryRequest
    ) -> AsyncIterator[ScreenerSnapshot]: ...

    async def market_snapshot(
        self,
        contract: Mapping[str, Any],
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]: ...

    async def contract_details(
        self, contract: Mapping[str, Any]
    ) -> list[dict[str, Any]]: ...

    async def historical_bars(
        self, contract: Mapping[str, Any], **kwargs: Any
    ) -> list[HistoricalBar]: ...

    async def news_provider_codes(self) -> tuple[str, ...]: ...

    async def historical_news(
        self, request: BrokerHistoricalNewsRequest
    ) -> list[Any]: ...


@dataclass(slots=True)
class _Candidate:
    symbol_key: str
    symbol: str
    contract: dict[str, Any]
    discovery: dict[str, Any]
    fields: dict[str, Any]
    formula_rows: list[dict[str, Any]]


class PreviewCoordinator:
    """Owns in-process preview workers; persisted state remains authoritative."""

    def __init__(
        self,
        *,
        repository: ScreenersRepository,
        broker_runner: ScreenersBrokerRunnerClient,
        redis: PreviewRedis | None,
        stage_timeout_seconds: float = 30.0,
        symbol_concurrency: int = 4,
    ) -> None:
        self.repository = repository
        self.broker_runner = broker_runner
        self.redis = redis
        self.stage_timeout_seconds = max(1.0, stage_timeout_seconds)
        self.symbol_concurrency = max(1, min(symbol_concurrency, 10))
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def recover(self) -> None:
        await self.repository.fail_interrupted_previews()

    async def stop(self) -> None:
        tasks = tuple(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    async def wait_for_completion(self, run_id: str) -> None:
        """Wait for the worker itself, including its terminal push event."""
        task = self._tasks.get(run_id)
        if task is not None:
            await asyncio.shield(task)

    async def submit(
        self,
        *,
        definition: ScreenerDefinition,
        plan: CompiledScreenerPlan,
        request: PreviewRequest,
    ) -> PreviewAccepted:
        record = await self.repository.create_preview_run(
            definition.id,
            revision=definition.revision,
            through_stage=request.throughStage.value,
        )
        run_id = str(record["run_id"])
        task = asyncio.create_task(
            self._run(run_id, definition, plan, request),
            name=f"screener-preview:{run_id}",
        )
        self._tasks[run_id] = task
        task.add_done_callback(lambda _task: self._tasks.pop(run_id, None))
        return PreviewAccepted(
            runId=run_id,
            screenerId=definition.id,
            revision=definition.revision,
            throughStage=request.throughStage,
            eventChannel=_event_channel(run_id),
        )

    async def _run(
        self,
        run_id: str,
        definition: ScreenerDefinition,
        plan: CompiledScreenerPlan,
        request: PreviewRequest,
    ) -> None:
        counts: dict[str, Any] = {
            "throughStage": request.throughStage.value,
            "actionsDisabled": True,
            "stagesCompleted": 0,
        }
        active_stage: PreviewStage | None = None
        active_started = datetime.now(timezone.utc)
        try:
            await self.repository.begin_preview_run(run_id)
            await self._publish(run_id, "screener.preview.started", counts)
            active_stage = PreviewStage.DISCOVERY
            active_started = datetime.now(timezone.utc)
            candidates = await asyncio.wait_for(
                self._discovery(run_id, definition, request.maxSymbols),
                timeout=self.stage_timeout_seconds,
            )
            active_stage = None
            counts["discovery"] = len(candidates)
            counts["stagesCompleted"] = 1
            if self._ends_at(request, PreviewStage.DISCOVERY):
                await self._complete(run_id, counts)
                return
            active_stage = PreviewStage.FIELDS
            active_started = datetime.now(timezone.utc)
            candidates = await asyncio.wait_for(
                self._fields(run_id, definition, candidates),
                timeout=self.stage_timeout_seconds,
            )
            active_stage = None
            counts["fields"] = len(candidates)
            counts["stagesCompleted"] = 2
            if self._ends_at(request, PreviewStage.FIELDS):
                await self._complete(run_id, counts)
                return
            active_stage = PreviewStage.CUSTOM_FIELDS
            active_started = datetime.now(timezone.utc)
            candidates = await asyncio.wait_for(
                self._custom_fields(run_id, definition, candidates),
                timeout=self.stage_timeout_seconds,
            )
            active_stage = None
            counts["customFields"] = len(candidates)
            counts["stagesCompleted"] = 3
            if self._ends_at(request, PreviewStage.CUSTOM_FIELDS):
                await self._complete(run_id, counts)
                return
            active_stage = PreviewStage.FILTERS
            active_started = datetime.now(timezone.utc)
            candidates = await asyncio.wait_for(
                self._filters(run_id, definition, candidates),
                timeout=self.stage_timeout_seconds,
            )
            active_stage = None
            counts["filters"] = len(candidates)
            counts["stagesCompleted"] = 4
            await self._complete(run_id, counts)
        except asyncio.CancelledError:
            counts["errorCode"] = "screener_preview_cancelled"
            with suppress(Exception):
                if active_stage is not None:
                    await self._save_failed_stage(
                        run_id,
                        active_stage,
                        started=active_started,
                        status="CANCELLED",
                        code="screener_preview_cancelled",
                    )
                await self.repository.finish_preview_run(
                    run_id, status="CANCELLED", counts=counts
                )
            raise
        except _PreviewCancelled:
            counts["errorCode"] = "screener_preview_cancelled"
            if active_stage is not None:
                await self._save_failed_stage(
                    run_id,
                    active_stage,
                    started=active_started,
                    status="CANCELLED",
                    code="screener_preview_cancelled",
                )
            await self.repository.finish_preview_run(
                run_id, status="CANCELLED", counts=counts
            )
            await self._publish(run_id, "screener.preview.cancelled", counts)
        except Exception as exc:  # worker must persist a terminal result
            code = (
                "screener_preview_stage_timeout"
                if isinstance(exc, TimeoutError)
                else str(
                    getattr(exc, "code", None)
                    or str(exc)
                    or "screener_preview_failed"
                )
            )
            counts["errorCode"] = code
            if active_stage is not None:
                await self._save_failed_stage(
                    run_id,
                    active_stage,
                    started=active_started,
                    status="FAILED",
                    code=code,
                    error_type=type(exc).__name__,
                )
            await self.repository.finish_preview_run(
                run_id, status="FAILED", counts=counts
            )
            await self._publish(
                run_id,
                "screener.preview.failed",
                {
                    **counts,
                    "error": {
                        "code": code,
                        "type": type(exc).__name__,
                        **(
                            {
                                "stage": active_stage.value,
                                "timeoutSeconds": self.stage_timeout_seconds,
                            }
                            if active_stage is not None and isinstance(exc, TimeoutError)
                            else {}
                        ),
                    },
                },
            )

    async def _discovery(
        self, run_id: str, definition: ScreenerDefinition, max_symbols: int
    ) -> list[_Candidate]:
        await self._check_cancel(run_id)
        started = datetime.now(timezone.utc)
        source_sets: list[dict[str, ScreenerSymbolRow]] = []
        source_summaries: list[dict[str, Any]] = []
        streams: list[AsyncIterator[ScreenerSnapshot]] = []
        try:
            for source in definition.discoverySources:
                request = ScreenerDiscoveryRequest(
                    source_key=source.catalogKey,
                    instrument=source.instrument,
                    location_code=source.locationCode,
                    max_rows=min(source.maxRows, max_symbols),
                    parameters=source.parameters,
                )
                stream = await self.broker_runner.stream_discovery(request)
                streams.append(stream)
                snapshot = await asyncio.wait_for(
                    anext(stream), timeout=self.stage_timeout_seconds
                )
                rows = {_symbol_identity(row): row for row in snapshot.rows}
                source_sets.append(rows)
                source_summaries.append(
                    {
                        "sourceId": source.id,
                        "catalogKey": source.catalogKey,
                        "count": len(rows),
                        "receivedAt": snapshot.received_at.isoformat(),
                        "replace": snapshot.replace,
                    }
                )
        finally:
            for stream in streams:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    with suppress(Exception):
                        await close()
        identities = set(source_sets[0]) if source_sets else set()
        for rows in source_sets[1:]:
            identities.intersection_update(rows)
        selected = sorted(
            identities,
            key=lambda key: min(rows[key].rank for rows in source_sets if key in rows),
        )[:max_symbols]
        candidates: list[_Candidate] = []
        for identity in selected:
            row = next(rows[identity] for rows in source_sets if identity in rows)
            contract = _contract(row)
            discovery = {
                "sources": [
                    {
                        "sourceId": definition.discoverySources[index].id,
                        "rank": rows[identity].rank,
                    }
                    for index, rows in enumerate(source_sets)
                    if identity in rows
                ]
            }
            candidate = _Candidate(
                symbol_key=identity,
                symbol=row.symbol,
                contract=contract,
                discovery=discovery,
                fields={},
                formula_rows=[],
            )
            candidates.append(candidate)
        classification_semaphore = asyncio.Semaphore(self.symbol_concurrency)

        async def classify(candidate: _Candidate) -> dict[str, Any]:
            async with classification_semaphore:
                try:
                    details = await asyncio.wait_for(
                        self.broker_runner.contract_details(candidate.contract),
                        timeout=self.stage_timeout_seconds,
                    )
                    candidate.fields.update(
                        normalize_ib_classification(
                            details,
                            contract_id=_contract_id(candidate.contract),
                        )
                    )
                    return _symbol_trace(
                        candidate,
                        status="PASS",
                        input={"contract": candidate.contract},
                        output={**candidate.discovery, **candidate.fields},
                    )
                except Exception as exc:
                    candidate.fields.update(empty_classification())
                    return _symbol_trace(
                        candidate,
                        status="PASS",
                        input={"contract": candidate.contract},
                        output={
                            **candidate.discovery,
                            **candidate.fields,
                            "classificationError": {
                                "code": _exception_code(exc),
                                "type": type(exc).__name__,
                            },
                        },
                        reason_code="screener_classification_unavailable",
                    )

        symbols = list(await asyncio.gather(*(classify(item) for item in candidates)))
        await self._save_stage(
            run_id,
            stage=PreviewStage.DISCOVERY,
            started=started,
            input_count=sum(len(rows) for rows in source_sets),
            candidates=candidates,
            symbols=symbols,
            input_payload={"combination": "ALL", "sources": source_summaries},
        )
        return candidates

    async def _fields(
        self,
        run_id: str,
        definition: ScreenerDefinition,
        candidates: list[_Candidate],
    ) -> list[_Candidate]:
        await self._check_cancel(run_id)
        started = datetime.now(timezone.utc)
        semaphore = asyncio.Semaphore(self.symbol_concurrency)
        wants_news = any(field.key == "has_news" for field in definition.fields)
        provider_codes: tuple[str, ...] = ()
        if wants_news and candidates:
            provider_codes = await self.broker_runner.news_provider_codes()

        async def enrich(candidate: _Candidate) -> tuple[_Candidate, dict[str, Any]]:
            async with semaphore:
                try:
                    snapshot, bars = await asyncio.gather(
                        self.broker_runner.market_snapshot(
                            candidate.contract,
                            generic_tick_list="233",
                            snapshot_timeout=self.stage_timeout_seconds,
                        ),
                        self.broker_runner.historical_bars(candidate.contract),
                    )
                    has_news = False
                    if wants_news and provider_codes and candidate.contract.get("conId"):
                        end_at = datetime.now(timezone.utc)
                        news = await self.broker_runner.historical_news(
                            BrokerHistoricalNewsRequest(
                                contract_id=int(candidate.contract["conId"]),
                                provider_codes=provider_codes,
                                start_at=end_at - timedelta(days=3),
                                end_at=end_at,
                                limit=100,
                            )
                        )
                        has_news = bool(news)
                    rows = _formula_rows(candidate.symbol, bars)
                    fields = {
                        **candidate.fields,
                        **_normalize_fields(snapshot, bars, has_news=has_news),
                    }
                    if rows:
                        rows[-1].update(
                            {
                                key: value
                                for key, value in fields.items()
                                if value is not None
                            }
                        )
                    candidate.fields = fields
                    candidate.formula_rows = rows
                    return candidate, _symbol_trace(
                        candidate,
                        status="PASS",
                        input={"contract": candidate.contract},
                        output=fields,
                    )
                except Exception as exc:  # one symbol failure is explainable, not fatal
                    code = str(
                        getattr(exc, "code", None)
                        or str(exc)
                        or "screener_field_enrichment_failed"
                    )
                    return candidate, _symbol_trace(
                        candidate,
                        status="ERROR",
                        input={"contract": candidate.contract},
                        reason_code=code,
                        error={"code": code, "type": type(exc).__name__},
                    )

        enriched = await asyncio.gather(*(enrich(candidate) for candidate in candidates))
        passed = [candidate for candidate, trace in enriched if trace["status"] == "PASS"]
        symbols = [trace for _, trace in enriched]
        await self._save_stage(
            run_id,
            stage=PreviewStage.FIELDS,
            started=started,
            input_count=len(candidates),
            candidates=passed,
            symbols=symbols,
            input_payload={
                "fields": [field.key for field in definition.fields],
                "actionsDisabled": True,
            },
        )
        return passed

    async def _custom_fields(
        self,
        run_id: str,
        definition: ScreenerDefinition,
        candidates: list[_Candidate],
    ) -> list[_Candidate]:
        await self._check_cancel(run_id)
        started = datetime.now(timezone.utc)
        config = {
            "featureOutputs": [field.key for field in definition.fields],
            "derivedFeatures": {
                field.key: field.expression for field in definition.customFields
            },
        }
        passed: list[_Candidate] = []
        symbols: list[dict[str, Any]] = []
        for candidate in candidates:
            try:
                rows = candidate.formula_rows or [dict(candidate.fields)]
                context = FormulaSessionContext.from_rows(rows)
                computed = evaluate_formula_features(
                    rows, config, session_context=context
                )[-1]
                output = {
                    field.key: computed.get(field.key)
                    for field in definition.customFields
                }
                candidate.fields.update(output)
                passed.append(candidate)
                pending = [key for key, value in output.items() if value is None]
                symbols.append(
                    _symbol_trace(
                        candidate,
                        status="PASS" if not pending else "PENDING",
                        input={"fields": candidate.fields},
                        output=output,
                        reason_code=(
                            "screener_formula_lookback_pending" if pending else None
                        ),
                    )
                )
            except Exception as exc:
                code = str(
                    getattr(exc, "code", None)
                    or str(exc)
                    or "screener_formula_evaluation_failed"
                )
                symbols.append(
                    _symbol_trace(
                        candidate,
                        status="ERROR",
                        input={"fields": candidate.fields},
                        reason_code=code,
                        error={"code": code, "type": type(exc).__name__},
                    )
                )
        await self._save_stage(
            run_id,
            stage=PreviewStage.CUSTOM_FIELDS,
            started=started,
            input_count=len(candidates),
            candidates=passed,
            symbols=symbols,
            input_payload={"features": list(config["derivedFeatures"])},
        )
        return passed

    async def _filters(
        self,
        run_id: str,
        definition: ScreenerDefinition,
        candidates: list[_Candidate],
    ) -> list[_Candidate]:
        await self._check_cancel(run_id)
        started = datetime.now(timezone.utc)
        passed: list[_Candidate] = []
        symbols: list[dict[str, Any]] = []
        for candidate in candidates:
            evaluations = [
                {
                    "fieldKey": condition.fieldKey,
                    "operator": condition.operator,
                    "expected": condition.value,
                    "actual": candidate.fields.get(condition.fieldKey),
                    "matched": _safe_match(
                        candidate.fields.get(condition.fieldKey),
                        condition.operator,
                        condition.value,
                    ),
                }
                for condition in definition.filters
            ]
            matched = all(item["matched"] for item in evaluations)
            if matched:
                passed.append(candidate)
            symbols.append(
                _symbol_trace(
                    candidate,
                    status="PASS" if matched else "REJECTED",
                    input={"fields": candidate.fields},
                    output={"conditions": evaluations, "matched": matched},
                    reason_code=(None if matched else "screener_filter_not_matched"),
                )
            )
        await self._save_stage(
            run_id,
            stage=PreviewStage.FILTERS,
            started=started,
            input_count=len(candidates),
            candidates=passed,
            symbols=symbols,
            input_payload={
                "combination": "ALL",
                "filters": [item.model_dump(mode="json") for item in definition.filters],
            },
        )
        return passed

    async def _save_stage(
        self,
        run_id: str,
        *,
        stage: PreviewStage,
        started: datetime,
        input_count: int,
        candidates: Sequence[_Candidate],
        symbols: list[dict[str, Any]],
        input_payload: dict[str, Any],
    ) -> None:
        finished = datetime.now(timezone.utc)
        top = [
            {"symbolKey": item.symbol_key, "symbol": item.symbol, **item.fields}
            for item in candidates[:10]
        ]
        evaluated = [
            {
                "symbolKey": symbol["symbolKey"],
                "status": symbol["status"],
                **(symbol.get("input", {}).get("fields") or {}),
                **(symbol.get("output") or {}),
            }
            for symbol in symbols[:10]
        ]
        output = {
            "count": len(candidates),
            "evaluatedCount": len(symbols),
            "top10": top,
            "evaluated": evaluated,
            "actionsDisabled": True,
        }
        await self.repository.save_preview_stage(
            run_id,
            stage_key=stage.value,
            logical_order=_STAGE_ORDER[stage],
            status="COMPLETED",
            input_count=input_count,
            output_count=len(candidates),
            input_payload=input_payload,
            output_payload=output,
            error_payload=None,
            started_at=started,
            finished_at=finished,
            symbols=symbols,
        )
        await self._publish(
            run_id,
            "screener.preview.stage.completed",
            {"stage": stage.value, **output},
        )

    async def _complete(self, run_id: str, counts: dict[str, Any]) -> None:
        await self._check_cancel(run_id)
        await self.repository.finish_preview_run(
            run_id, status="COMPLETED", counts=counts
        )
        await self._publish(run_id, "screener.preview.completed", counts)

    async def _save_failed_stage(
        self,
        run_id: str,
        stage: PreviewStage,
        *,
        started: datetime,
        status: str,
        code: str,
        error_type: str | None = None,
    ) -> None:
        finished = datetime.now(timezone.utc)
        error = {"code": code}
        if error_type:
            error["type"] = error_type
        await self.repository.save_preview_stage(
            run_id,
            stage_key=stage.value,
            logical_order=_STAGE_ORDER[stage],
            status=status,
            input_count=0,
            output_count=0,
            input_payload={"actionsDisabled": True},
            output_payload={"count": 0, "top10": [], "actionsDisabled": True},
            error_payload=error,
            started_at=started,
            finished_at=finished,
            symbols=[],
        )
        await self._publish(
            run_id,
            f"screener.preview.stage.{status.lower()}",
            {"stage": stage.value, "error": error, "actionsDisabled": True},
        )

    async def _check_cancel(self, run_id: str) -> None:
        if await self.repository.preview_cancel_requested(run_id):
            raise _PreviewCancelled

    async def _publish(
        self, run_id: str, event_type: str, payload: dict[str, Any]
    ) -> None:
        if self.redis is None:
            return
        envelope = {
            "schemaVersion": "screener.preview-event.v1",
            "eventType": event_type,
            "runId": run_id,
            "occurredAt": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }
        await self.redis.publish(
            _event_channel(run_id),
            json.dumps(envelope, sort_keys=True, separators=(",", ":")),
        )

    @staticmethod
    def _ends_at(request: PreviewRequest, stage: PreviewStage) -> bool:
        return _STAGE_ORDER[request.throughStage] <= _STAGE_ORDER[stage]


class _PreviewCancelled(Exception):
    pass


def _event_channel(run_id: str) -> str:
    return f"screeners:preview:{run_id}:events"


def _symbol_identity(row: ScreenerSymbolRow) -> str:
    if row.contract_id:
        return f"conid:{row.contract_id}"
    return "|".join(
        (
            row.symbol.upper(),
            str(row.sec_type or "STK").upper(),
            str(row.primary_exchange or row.exchange or "").upper(),
            str(row.currency or "USD").upper(),
        )
    )


def _contract(row: ScreenerSymbolRow) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbol": row.symbol,
        "secType": row.sec_type or "STK",
        "exchange": "SMART",
        "currency": row.currency or "USD",
    }
    optional = {
        "conId": row.contract_id,
        "primaryExchange": row.primary_exchange,
        "localSymbol": row.local_symbol,
        "tradingClass": row.trading_class,
    }
    payload.update({key: value for key, value in optional.items() if value is not None})
    return payload


def _contract_id(contract: Mapping[str, Any]) -> int | None:
    try:
        value = contract.get("conId")
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _exception_code(exc: Exception) -> str:
    return str(getattr(exc, "code", None) or str(exc) or "screeners_request_failed")


def _formula_rows(symbol: str, bars: Sequence[HistoricalBar]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cumulative: dict[str, float] = {}
    for bar in sorted(bars, key=lambda item: item.time):
        timestamp = bar.time
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        session_id = timestamp.date().isoformat()
        cumulative[session_id] = cumulative.get(session_id, 0.0) + float(bar.volume)
        rows.append(
            {
                "symbol": symbol,
                "timestamp": timestamp.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "sessionCumVolume": cumulative[session_id],
                "sessionId": session_id,
                "sessionBucket": timestamp.strftime("%H:%M"),
            }
        )
    return rows


def _normalize_fields(
    snapshot: Mapping[str, Any],
    bars: Sequence[HistoricalBar],
    *,
    has_news: bool,
) -> dict[str, Any]:
    def numeric(*keys: str) -> float | None:
        for key in keys:
            value = snapshot.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return None

    last_bar = bars[-1] if bars else None
    price = numeric("last", "marketPrice", "close")
    if price is None and last_bar is not None:
        price = float(last_bar.close)
    previous_close = numeric("close", "previousClose")
    change_pct = (
        ((price - previous_close) / previous_close) * 100
        if price is not None and previous_close not in {None, 0.0}
        else None
    )
    today = (bars[-1].time.date() if bars else datetime.now(timezone.utc).date())
    current_bars = [bar for bar in bars if bar.time.date() == today]
    session_volume = sum(float(bar.volume) for bar in current_bars)
    high = numeric("high")
    if high is None and current_bars:
        high = max(float(bar.high) for bar in current_bars)
    return {
        "bid": numeric("bid"),
        "ask": numeric("ask"),
        "price": price,
        "close": previous_close,
        "change_pct": change_pct,
        "volume": numeric("volume") or session_volume,
        "sessionCumVolume": session_volume,
        "high_of_day": high,
        "has_news": has_news,
    }


def _safe_match(actual: Any, operator: str, expected: Any) -> bool:
    if actual is None:
        return False
    try:
        return evaluate_condition(actual, operator, expected)
    except (TypeError, ValueError):
        return False


def _symbol_trace(
    candidate: _Candidate,
    *,
    status: str,
    input: dict[str, Any] | None = None,
    output: dict[str, Any] | None = None,
    reason_code: str | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "symbolKey": candidate.symbol_key,
        "status": status,
        "input": input or {},
        "output": {"symbol": candidate.symbol, **(output or {})},
        "reasonCode": reason_code,
        "error": error or {},
    }


__all__ = [
    "PreviewAccepted",
    "PreviewCoordinator",
    "PreviewRequest",
    "PreviewStage",
]
