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
from zoneinfo import ZoneInfo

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
from .classification import normalize_ib_classification
from .compiler import CompiledScreenerPlan, ScreenerDefinition
from .enrichment_fields import (
    build_formula_rows,
    float_shares_from_fundamental_report,
    float_shares_from_snapshot,
)
from .repository import ScreenersRepository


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

_PREVIEW_DISPLAY_LIMIT = 10
_US_MARKET_TIMEZONE = ZoneInfo("America/New_York")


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

    async def fundamental_report(
        self, contract: Mapping[str, Any], *, report_type: str = "ReportSnapshot"
    ) -> str: ...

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
        field_timeout_seconds: float = 60.0,
        symbol_concurrency: int = 1,
        field_cache_repository: ScreenersRepository | None = None,
        enrichment_semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.repository = repository
        self.broker_runner = broker_runner
        self.redis = redis
        self.stage_timeout_seconds = max(1.0, stage_timeout_seconds)
        self.field_timeout_seconds = max(0.01, field_timeout_seconds)
        self.symbol_concurrency = max(1, min(symbol_concurrency, 10))
        self.field_cache_repository = field_cache_repository or repository
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._enrichment_tasks: set[asyncio.Task[None]] = set()
        self._enrichment_tasks_by_run: dict[str, set[asyncio.Task[None]]] = {}
        self._enrichment_semaphore = enrichment_semaphore or asyncio.Semaphore(
            self.symbol_concurrency
        )

    @property
    def enrichment_semaphore(self) -> asyncio.Semaphore:
        return self._enrichment_semaphore

    async def recover(self) -> None:
        await self.repository.fail_interrupted_previews()

    async def stop(self) -> None:
        tasks = (*self._tasks.values(), *self._enrichment_tasks)
        self._tasks.clear()
        self._enrichment_tasks.clear()
        self._enrichment_tasks_by_run.clear()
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

    async def wait_for_enrichment(self, run_id: str | None = None) -> None:
        tasks = tuple(
            self._enrichment_tasks
            if run_id is None
            else self._enrichment_tasks_by_run.get(run_id, ())
        )
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel(self, run_id: str) -> dict[str, Any]:
        """Cancel only work owned by one Preview run.

        Values already written by completed enrichment stages remain cached.
        This never touches a live Screener runtime.
        """

        preview_task = self._tasks.get(run_id)
        preview_cancelled = bool(preview_task and not preview_task.done())
        if preview_cancelled and preview_task is not None:
            preview_task.cancel()
        enrichment_tasks = tuple(self._enrichment_tasks_by_run.get(run_id, ()))
        for task in enrichment_tasks:
            task.cancel()
        if preview_task is not None or enrichment_tasks:
            await asyncio.gather(
                *(task for task in (preview_task, *enrichment_tasks) if task is not None),
                return_exceptions=True,
            )
        self._enrichment_tasks_by_run.pop(run_id, None)
        result = {
            "runId": run_id,
            "previewCancelled": preview_cancelled,
            "enrichmentTasksCancelled": len(enrichment_tasks),
        }
        if preview_task is not None or enrichment_tasks:
            await self._publish(
                run_id, "screener.preview.enrichment.cancelled", result
            )
        return result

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
            visible_candidates = (
                candidates
                if definition.secondarySort is not None
                else candidates[:_PREVIEW_DISPLAY_LIMIT]
            )
            counts["enrichmentQueued"] = sum(
                1
                for candidate in visible_candidates
                if not candidate.discovery.get("fieldCacheFresh")
            )
            # Scanner output is the Preview result. Supplemental fields are
            # fetched by a bounded queue after the run is already terminal.
            await self._complete(run_id, counts)
            self._queue_enrichment(run_id, definition, candidates)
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
                else str(getattr(exc, "code", None) or str(exc) or "screener_preview_failed")
            )
            counts["errorCode"] = code
            if active_stage is not None:
                await self._save_failed_stage(
                    run_id, active_stage, started=active_started,
                    status="FAILED", code=code, error_type=type(exc).__name__,
                )
            await self.repository.finish_preview_run(run_id, status="FAILED", counts=counts)
            await self._publish(
                run_id, "screener.preview.failed",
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
                            if isinstance(exc, TimeoutError) and active_stage is not None
                            else {}
                        ),
                    },
                },
            )

    def _queue_enrichment(
        self,
        run_id: str,
        definition: ScreenerDefinition,
        candidates: list[_Candidate],
    ) -> None:
        # Normally Preview only enriches rendered rows. Secondary sorting is
        # the explicit exception: every row in its configured primary Top-N
        # needs the sort field before a correct local rank can be published.
        target_candidates = (
            candidates if definition.secondarySort is not None
            else candidates[:_PREVIEW_DISPLAY_LIMIT]
        )
        enrichment_tasks: list[asyncio.Task[None]] = []
        for candidate in target_candidates:
            if candidate.discovery.get("fieldCacheFresh"):
                continue
            task = asyncio.create_task(
                self._enrich_cached_symbol(run_id, definition, candidate),
                name=f"screener-preview-enrich:{candidate.symbol_key}",
            )
            self._enrichment_tasks.add(task)
            enrichment_tasks.append(task)
            run_tasks = self._enrichment_tasks_by_run.setdefault(run_id, set())
            run_tasks.add(task)

            def finished(done: asyncio.Task[None], *, owner: str = run_id) -> None:
                self._enrichment_tasks.discard(done)
                owned = self._enrichment_tasks_by_run.get(owner)
                if owned is None:
                    return
                owned.discard(done)
                if not owned:
                    self._enrichment_tasks_by_run.pop(owner, None)

            task.add_done_callback(finished)
        if definition.secondarySort is not None:
            sort_task = asyncio.create_task(
                self._publish_secondary_sort(
                    run_id, definition, candidates, tuple(enrichment_tasks)
                ),
                name=f"screener-preview-secondary-sort:{run_id}",
            )
            self._enrichment_tasks.add(sort_task)
            self._enrichment_tasks_by_run.setdefault(run_id, set()).add(sort_task)

            def sort_finished(done: asyncio.Task[None], *, owner: str = run_id) -> None:
                self._enrichment_tasks.discard(done)
                owned = self._enrichment_tasks_by_run.get(owner)
                if owned is not None:
                    owned.discard(done)
                    if not owned:
                        self._enrichment_tasks_by_run.pop(owner, None)

            sort_task.add_done_callback(sort_finished)

    async def _publish_secondary_sort(
        self,
        run_id: str,
        definition: ScreenerDefinition,
        candidates: list[_Candidate],
        enrichment_tasks: tuple[asyncio.Task[None], ...],
    ) -> None:
        if enrichment_tasks:
            await asyncio.gather(*enrichment_tasks, return_exceptions=True)
        secondary_sort = definition.secondarySort
        if secondary_sort is None:
            return

        def sort_key(candidate: _Candidate) -> tuple[bool, float, int]:
            raw = candidate.fields.get(secondary_sort.fieldKey)
            try:
                value = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                value = None
            primary_rank = int(
                (candidate.discovery.get("primaryScan") or {}).get("rank") or 0
            )
            if value is None:
                return True, 0.0, primary_rank
            return (
                False,
                -value if secondary_sort.direction == "DESC" else value,
                primary_rank,
            )

        ordered = sorted(candidates, key=sort_key)
        top = [
            {
                "symbolKey": candidate.symbol_key,
                "symbol": candidate.symbol,
                "status": "PASS",
                "primaryRank": int(
                    (candidate.discovery.get("primaryScan") or {}).get("rank") or 0
                ),
                "rank": rank,
                **candidate.discovery,
                **candidate.fields,
            }
            for rank, candidate in enumerate(ordered[:_PREVIEW_DISPLAY_LIMIT], start=1)
        ]
        await self._publish(
            run_id,
            "screener.preview.secondary-sort.updated",
            {
                "count": len(candidates),
                "evaluatedCount": len(candidates),
                "top10": top,
                "evaluated": top,
                "secondarySort": secondary_sort.model_dump(mode="json"),
                "supplemental": True,
            },
        )

    async def _enrich_cached_symbol(
        self, run_id: str, definition: ScreenerDefinition, candidate: _Candidate
    ) -> None:
        timeout = self.field_timeout_seconds
        wants_news = any(field.key == "has_news" for field in definition.fields)
        wants_float = any(field.key == "float_shares" for field in definition.fields) or any(
            any(key.startswith("floatShares") for key in source.parameters)
            for source in definition.discoverySources
        )
        provider_codes: tuple[str, ...] = ()
        errors: dict[str, dict[str, Any]] = {}
        snapshot: Mapping[str, Any] = {}

        async def save_cache(*, status: str) -> None:
            cache_repository = self.field_cache_repository
            if not hasattr(cache_repository, "upsert_preview_field_cache"):
                return
            now = datetime.now(timezone.utc)
            await cache_repository.upsert_preview_field_cache(
                adapter_id=definition.adapterBinding.adapterId,
                symbol_key=candidate.symbol_key,
                symbol=candidate.symbol,
                contract=candidate.contract,
                fields=candidate.fields,
                fetched_at=now,
                # Successful values remain useful for the UI for 24 hours.
                # PARTIAL/ERROR rows are still refreshed on the next Preview.
                expires_at=now + timedelta(hours=24),
                status=status,
                error={"stages": errors} if errors else None,
            )

        async def publish(
            stage: str,
            *,
            status: str,
            fields: Mapping[str, Any] | None = None,
            reason_code: str | None = None,
        ) -> None:
            await self._publish(
                run_id,
                "screener.preview.enrichment.updated",
                {
                    "stage": PreviewStage.FIELDS.value,
                    "enrichmentStage": stage,
                    "symbolKey": candidate.symbol_key,
                    "symbol": candidate.symbol,
                    "status": status,
                    "fields": dict(fields or {}),
                    "reasonCode": reason_code,
                    "errors": errors,
                    "supplemental": True,
                },
            )

        async def run_stage(stage: str, loader, normalize) -> None:
            try:
                result = await asyncio.wait_for(loader(), timeout=timeout)
                delta = {
                    key: value
                    for key, value in dict(normalize(result)).items()
                    if value is not None
                }
                candidate.fields.update(delta)
                await save_cache(status="PARTIAL")
                await publish(
                    stage,
                    status="PARTIAL" if errors else "LOADING",
                    fields=delta,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = (
                    "screener_preview_symbol_timeout"
                    if isinstance(exc, TimeoutError)
                    else _exception_code(exc)
                )
                errors[stage] = {
                    "code": code,
                    "type": type(exc).__name__,
                    "timeoutSeconds": timeout,
                }
                await save_cache(status="PARTIAL" if candidate.fields else "ERROR")
                await publish(
                    stage,
                    status="PARTIAL" if candidate.fields else "ERROR",
                    reason_code=code,
                )

        try:
            async with self._enrichment_semaphore:
                if wants_news:
                    with suppress(Exception):
                        provider_codes = await asyncio.wait_for(
                            self.broker_runner.news_provider_codes(), timeout=3.0
                        )
                async def load_snapshot():
                    nonlocal snapshot
                    snapshot = await self.broker_runner.market_snapshot(
                        candidate.contract,
                        generic_tick_list="233,258" if wants_float else "233",
                        snapshot_timeout=timeout,
                    )
                    return snapshot

                await run_stage(
                    "MARKET_SNAPSHOT",
                    load_snapshot,
                    lambda value: _normalize_fields(value, (), has_news=None),
                )
                if wants_float and candidate.fields.get("float_shares") is None:

                    def normalize_fundamentals(content: str) -> dict[str, Any]:
                        value = float_shares_from_fundamental_report(content)
                        if value is None:
                            raise RuntimeError("screener_float_shares_unavailable")
                        return {"float_shares": value}

                    await run_stage(
                        "FUNDAMENTALS",
                        lambda: self.broker_runner.fundamental_report(
                            candidate.contract, report_type="ReportSnapshot"
                        ),
                        normalize_fundamentals,
                    )
                await run_stage(
                    "CONTRACT_DETAILS",
                    lambda: self.broker_runner.contract_details(candidate.contract),
                    lambda value: normalize_ib_classification(
                        value, contract_id=_contract_id(candidate.contract)
                    ),
                )
                async def load_history():
                    # A 20-session RVOL baseline needs substantially more than
                    # 20 calendar days once weekends and market holidays are
                    # excluded. Keep enough history for the current session plus
                    # all 20 comparable prior sessions.
                    bars = await self.broker_runner.historical_bars(
                        candidate.contract,
                        duration="35 D",
                        bar_size="5 mins",
                        what_to_show="TRADES",
                        use_rth=False,
                    )
                    return bars

                def history_fields(bars: Sequence[HistoricalBar]) -> dict[str, Any]:
                    fields = _normalize_fields(snapshot, bars, has_news=None)
                    staged = {
                        **candidate.fields,
                        **{key: value for key, value in fields.items() if value is not None},
                    }
                    candidate.formula_rows = build_formula_rows(
                        candidate.symbol,
                        bars,
                        current_fields=staged,
                        evaluation_at=datetime.now(timezone.utc),
                    )
                    fields.update(
                        _evaluate_custom_fields(
                            definition, candidate.formula_rows, staged
                        )
                    )
                    return fields

                await run_stage("HISTORICAL_BARS", load_history, history_fields)
                if wants_news:
                    async def load_news():
                        if not provider_codes or not candidate.contract.get("conId"):
                            return []
                        end_at = datetime.now(timezone.utc)
                        return await self.broker_runner.historical_news(
                            BrokerHistoricalNewsRequest(
                                contract_id=int(candidate.contract["conId"]),
                                provider_codes=provider_codes,
                                start_at=end_at - timedelta(days=3),
                                end_at=end_at,
                                limit=100,
                            )
                        )

                    await run_stage(
                        "NEWS", load_news, lambda value: {"has_news": bool(value)}
                    )
            final_status = "READY" if not errors else "PARTIAL" if candidate.fields else "ERROR"
            await save_cache(status=final_status)
            await publish(
                "COMPLETE",
                status=final_status,
                fields=candidate.fields,
                reason_code=(next(iter(errors.values()))["code"] if errors else None),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._publish(
                run_id,
                "screener.preview.enrichment.updated",
                {
                    "stage": PreviewStage.FIELDS.value,
                    "symbolKey": candidate.symbol_key,
                    "symbol": candidate.symbol,
                    "status": "ERROR",
                    "reasonCode": _exception_code(exc),
                    "supplemental": True,
                },
            )
    async def _discovery(
        self, run_id: str, definition: ScreenerDefinition, max_symbols: int
    ) -> list[_Candidate]:
        await self._check_cancel(run_id)
        started = datetime.now(timezone.utc)
        source = definition.discoverySources[0]
        stream: AsyncIterator[ScreenerSnapshot] | None = None
        try:
            request = ScreenerDiscoveryRequest(
                source_key=source.catalogKey,
                instrument=source.instrument,
                location_code=source.locationCode,
                max_rows=min(source.maxRows, max_symbols),
                parameters=source.parameters,
            )
            finite_snapshot = getattr(self.broker_runner, "discovery_snapshot", None)
            if callable(finite_snapshot):
                # Leave margin for persistence and terminal event delivery.
                snapshot = await finite_snapshot(
                    request,
                    timeout_seconds=max(1.0, self.stage_timeout_seconds - 5.0),
                )
            else:
                stream = await self.broker_runner.stream_discovery(request)
                # The caller owns the single stage deadline. A second nested
                # wait_for used to turn cancellation/cleanup latency into an
                # indistinguishable duplicate stage timeout.
                snapshot = await anext(stream)
            rows = {_symbol_identity(row): row for row in snapshot.rows}
        finally:
            if stream is not None:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    with suppress(Exception):
                        await close()
        selected = sorted(
            rows,
            key=lambda key: rows[key].rank,
        )[:max_symbols]
        candidates: list[_Candidate] = []
        for identity in selected:
            row = rows[identity]
            contract = _contract(row)
            discovery = {
                "primaryScan": {
                    "sourceId": source.id,
                    "catalogKey": source.catalogKey,
                    "rank": row.rank,
                },
                # Native Scanner conditions were already applied by IB. The
                # threshold is evidence of the predicate, not a fabricated
                # per-symbol field value.
                "nativeFilterMatches": {
                    key: {"matched": True, "threshold": value}
                    for key, value in source.parameters.items()
                },
                "scannerFields": dict(row.native_fields),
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
        cache_repository = self.field_cache_repository
        cached: dict[str, dict[str, Any]] = {}
        if hasattr(cache_repository, "preview_field_cache"):
            cached = await cache_repository.preview_field_cache(
                adapter_id=definition.adapterBinding.adapterId,
                symbol_keys=[candidate.symbol_key for candidate in candidates],
            )
        symbols: list[dict[str, Any]] = []
        for candidate in candidates:
            cached_item = cached.get(candidate.symbol_key)
            if cached_item is not None:
                candidate.fields.update(dict(cached_item.get("fields") or {}))
                cache_ready = str(cached_item.get("status") or "READY") == "READY"
                cache_fresh = bool(cached_item.get("fresh")) and cache_ready
                candidate.discovery.update(
                    {
                        "fieldCacheHit": True,
                        "fieldCacheFresh": cache_fresh,
                        "fieldCacheFetchedAt": cached_item.get("fetchedAt"),
                        "enrichmentStatus": "READY" if cache_fresh else "REFRESHING",
                        "enrichmentErrors": cached_item.get("error") or {},
                    }
                )
            else:
                candidate.discovery.update(
                    {
                        "fieldCacheHit": False,
                        "fieldCacheFresh": False,
                        "enrichmentStatus": "QUEUED",
                    }
                )
            symbols.append(
                _symbol_trace(
                    candidate,
                    status="PASS",
                    input={"contract": candidate.contract},
                    output={**candidate.discovery, **candidate.fields},
                    reason_code=(
                        None
                        if candidate.discovery["fieldCacheFresh"]
                        else "screener_fields_refresh_queued"
                    ),
                )
            )
        await self._save_stage(
            run_id,
            stage=PreviewStage.DISCOVERY,
            started=started,
            input_count=len(rows),
            candidates=candidates,
            symbols=symbols,
            input_payload={
                "primaryScanCode": source.catalogKey,
                "nativeFilterOptions": source.parameters,
                "count": len(rows),
                "receivedAt": snapshot.received_at.isoformat(),
                "replace": snapshot.replace,
            },
        )
        return candidates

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


def _normalize_fields(
    snapshot: Mapping[str, Any],
    bars: Sequence[HistoricalBar],
    *,
    has_news: bool | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    def numeric(*keys: str) -> float | None:
        for key in keys:
            value = snapshot.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return None

    sessions = _historical_sessions(bars)
    latest_session = sessions[-1] if sessions else ()
    last_bar = latest_session[-1] if latest_session else None
    price = numeric("last", "marketPrice", "close")
    if price is None and last_bar is not None:
        price = float(last_bar.close)
    historical_previous_close = (
        float(sessions[-2][-1].close) if len(sessions) >= 2 else None
    )
    current_market_date = (now or datetime.now(timezone.utc)).astimezone(
        _US_MARKET_TIMEZONE
    ).date()
    latest_session_date = (
        _market_datetime(last_bar.time).date() if last_bar is not None else None
    )
    if latest_session_date is not None and latest_session_date < current_market_date:
        # Before today's first extended-hours bar, report the most recently
        # completed trading session's move against its preceding session.
        previous_close = historical_previous_close
        price = float(last_bar.close) if last_bar is not None else price
    else:
        # During today's pre-market/regular/after-hours session, IB's snapshot
        # close is the preferred prior regular close. Historical extended-hours
        # close is the fallback when the snapshot is unavailable.
        previous_close = numeric("close", "previousClose") or historical_previous_close
    change_pct = (
        ((price - previous_close) / previous_close) * 100
        if price is not None and previous_close not in {None, 0.0}
        else None
    )
    current_bars = list(latest_session)
    session_volume = (
        sum(float(bar.volume) for bar in current_bars) if bars else None
    )
    reported_volume = numeric("volume")
    high = numeric("high")
    if high is None and current_bars:
        high = max(float(bar.high) for bar in current_bars)
    fields = {
        "bid": numeric("bid"),
        "ask": numeric("ask"),
        "price": price,
        "close": previous_close,
        "change_pct": change_pct,
        "volume": reported_volume or session_volume,
        "sessionCumVolume": reported_volume or session_volume,
        "high_of_day": high,
        "float_shares": float_shares_from_snapshot(snapshot),
    }
    if has_news is not None:
        fields["has_news"] = has_news
    return fields


def _historical_sessions(
    bars: Sequence[HistoricalBar],
) -> list[tuple[HistoricalBar, ...]]:
    grouped: dict[str, list[HistoricalBar]] = {}
    for bar in sorted(bars, key=lambda item: _market_datetime(item.time)):
        session_id = _market_datetime(bar.time).date().isoformat()
        grouped.setdefault(session_id, []).append(bar)
    return [tuple(grouped[key]) for key in sorted(grouped)]


def _market_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_US_MARKET_TIMEZONE)


def _evaluate_custom_fields(
    definition: ScreenerDefinition,
    formula_rows: list[dict[str, Any]],
    fields: Mapping[str, Any],
) -> dict[str, Any]:
    if not definition.customFields:
        return {}
    rows = [dict(item) for item in formula_rows] or [dict(fields)]
    rows[-1].update({key: value for key, value in fields.items() if value is not None})
    context = FormulaSessionContext.from_rows(rows)
    computed = evaluate_formula_features(
        rows,
        {
            "featureOutputs": [field.key for field in definition.fields],
            "derivedFeatures": {
                item.key: item.expression for item in definition.customFields
            },
        },
        session_context=context,
    )[-1]
    return {item.key: computed.get(item.key) for item in definition.customFields}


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
