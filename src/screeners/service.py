"""Application service and dependency/readiness lifecycle."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Protocol
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.market_hours import is_us_equity_trading_day
from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from ati_shared_sdk.common.broker.errors import BrokerError

from .repository import ScreenersRepository
from .broker_runner_client import ScreenersBrokerRunnerClient
from .data_source import cache_namespace
from .capabilities import ScreenerCapabilityProfile, project_screener_capability
from .catalog_sync import CatalogCoordinator, CatalogSyncResult
from .compiler import (
    CompiledScreenerPlan,
    ScreenerDefinition,
    ScreenersCompiler,
)
from .report_archive_schema import is_schema_unavailable
from .schemas import DependencyStatus, ReadinessResponse, RetentionResponse
from .settings import ScreenersSettings
from .preview import (
    DraftPreviewRequest,
    PreviewAccepted,
    PreviewCoordinator,
    PreviewRequest,
    TransientPreviewRepository,
)
from .presets import SmallCapHodPresetRequest, build_small_cap_hod_preset
from .runtime_coordinator import RuntimeCoordinator
from .actions import ScreenerActionCoordinator
from .asset_fields import merge_missing_reference_fields
from .classification import normalize_ib_classification
from .dashboard_snapshot import DashboardSnapshotPublisher, latest_candidate_page


LOGGER = logging.getLogger(__name__)


def _adjacent_trading_date(anchor: date, *, direction: int) -> date:
    if direction not in {-1, 1}:
        raise ValueError("screener_candidate_date_direction_invalid")
    candidate = anchor + timedelta(days=direction)
    while not is_us_equity_trading_day(candidate):
        candidate += timedelta(days=direction)
    return candidate


def _stored_definition(record: dict[str, Any]) -> ScreenerDefinition:
    """Read legacy persisted definitions without relaxing write validation."""
    payload = record.get("definition")
    if not isinstance(payload, dict):
        raise RuntimeError("screener_definition_invalid")
    normalized = dict(payload)
    sources = normalized.get("discoverySources")
    if isinstance(sources, list) and len(sources) > 1:
        LOGGER.warning(
            "Migrating legacy multi-source Screener definition in memory",
            extra={
                "screener_id": normalized.get("id"),
                "source_count": len(sources),
                "primary_source": (sources[0] or {}).get("catalogKey")
                if isinstance(sources[0], dict)
                else None,
            },
        )
        normalized["discoverySources"] = sources[:1]
    try:
        return ScreenerDefinition.model_validate(normalized)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("screener_definition_invalid") from exc


class RedisPing(Protocol):
    async def ping(self) -> Any: ...


class ScreenersService:
    def __init__(
        self,
        *,
        settings: ScreenersSettings,
        repository: ScreenersRepository | None,
        redis_client: RedisPing | None,
        broker_runner_resolver: ServiceConfigResolver,
        strategy_spec_resolver: ServiceConfigResolver,
        broker_runner_client: ScreenersBrokerRunnerClient | None = None,
        catalog_coordinator: CatalogCoordinator | None = None,
        preview_coordinator: PreviewCoordinator | None = None,
        runtime_coordinator: RuntimeCoordinator | None = None,
        action_coordinator: ScreenerActionCoordinator | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.redis_client = redis_client
        self.broker_runner_resolver = broker_runner_resolver
        self.strategy_spec_resolver = strategy_spec_resolver
        self.broker_runner_client = broker_runner_client
        self.catalog_coordinator = catalog_coordinator
        self.preview_coordinator = preview_coordinator
        self.runtime_coordinator = runtime_coordinator
        self.action_coordinator = action_coordinator
        self.compiler = ScreenersCompiler()
        self.registry_ready = not settings.service_registry_enabled
        self._retention_stop = asyncio.Event()
        self._retention_task: asyncio.Task[None] | None = None
        self._draft_preview_coordinators: dict[str, PreviewCoordinator] = {}
        self._draft_preview_repositories: dict[str, TransientPreviewRepository] = {}
        self._draft_preview_cleanup_tasks: set[asyncio.Task[None]] = set()
        self._display_enrichment_tasks: set[asyncio.Task[None]] = set()
        self._display_enrichment_keys: set[tuple[str, str]] = set()
        self._display_enrichment_by_key: dict[
            tuple[str, str], asyncio.Task[None]
        ] = {}
        self._display_enrichment_semaphore = asyncio.Semaphore(
            settings.preview_symbol_concurrency
        )
        runtime_redis = getattr(runtime_coordinator, "redis", None)
        self.dashboard_snapshots = DashboardSnapshotPublisher(
            self._dashboard_snapshot_item, getattr(runtime_redis, "publish", None)
        )
        if runtime_coordinator is not None:
            runtime_coordinator.dashboard_snapshots = self.dashboard_snapshots

    def start_background_tasks(self) -> None:
        self.start_retention()
        if self.catalog_coordinator is not None:
            self.catalog_coordinator.start()

    def start_retention(self) -> None:
        if not self.settings.retention_cleanup_enabled or self.repository is None:
            return
        if self._retention_task is None or self._retention_task.done():
            self._retention_stop.clear()
            self._retention_task = asyncio.create_task(
                self._retention_loop(), name="screeners-retention"
            )

    async def stop(self) -> None:
        self._retention_stop.set()
        task = self._retention_task
        self._retention_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self.runtime_coordinator is not None:
            await self.runtime_coordinator.close()
        await self.dashboard_snapshots.close()
        if self.action_coordinator is not None:
            await self.action_coordinator.close()
        if self.catalog_coordinator is not None:
            await self.catalog_coordinator.stop()
        if self.preview_coordinator is not None:
            await self.preview_coordinator.stop()
        cleanup_tasks = tuple(self._draft_preview_cleanup_tasks)
        self._draft_preview_cleanup_tasks.clear()
        for task in cleanup_tasks:
            task.cancel()
        for task in cleanup_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        coordinators = tuple(self._draft_preview_coordinators.values())
        self._draft_preview_coordinators.clear()
        self._draft_preview_repositories.clear()
        for coordinator in coordinators:
            await coordinator.stop()
        display_tasks = tuple(self._display_enrichment_tasks)
        self._display_enrichment_tasks.clear()
        self._display_enrichment_keys.clear()
        self._display_enrichment_by_key.clear()
        for task in display_tasks:
            task.cancel()
        for task in display_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self.broker_runner_client is not None:
            await self.broker_runner_client.close()

    async def adapter_capability(self) -> ScreenerCapabilityProfile:
        if self.broker_runner_client is None:
            raise RuntimeError("screeners_broker_runner_unavailable")
        try:
            async with asyncio.timeout(self.settings.dependency_timeout_seconds):
                manifest = await self.broker_runner_client.manifest()
        except TimeoutError as exc:
            raise RuntimeError("screeners_broker_runner_unavailable") from exc
        profile = project_screener_capability(manifest)
        catalog_versions: dict[str, str] = {}
        if self.repository is not None and profile.adapter.provider != "unknown":
            active_loader = getattr(self.repository, "active_catalog", None)
            if callable(active_loader):
                active = await active_loader(profile.adapter.provider)
                if active is not None:
                    catalog_versions["active"] = str(active["version"])
        if catalog_versions:
            profile = project_screener_capability(
                manifest, catalog_versions=catalog_versions
            )
        if self.repository is not None:
            saver = getattr(self.repository, "save_capability_snapshot", None)
            if callable(saver):
                await saver(profile.model_dump(mode="json"))
        return profile

    async def catalog_status(self) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        active = await self.repository.active_catalog("ib")
        if active is None:
            return {
                "status": "NOT_SYNCED",
                "provider": "ib",
                "version": None,
                "sourceSha256": None,
                "fetchedAt": None,
                "lastCheckedAt": None,
                "staleAfterHours": self.settings.catalog_stale_after_hours,
                "lastSync": await self._latest_catalog_sync(),
            }
        checked_at = _as_utc(active.get("last_checked_at"))
        stale = checked_at is None or datetime.now(timezone.utc) - checked_at > timedelta(
            hours=self.settings.catalog_stale_after_hours
        )
        return {
            "status": "STALE" if stale else "ACTIVE",
            "provider": "ib",
            "version": active.get("version"),
            "sourceSha256": active.get("source_hash"),
            "fetchedAt": _iso(active.get("fetched_at")),
            "lastCheckedAt": _iso(active.get("last_checked_at")),
            "staleAfterHours": self.settings.catalog_stale_after_hours,
            "lastSync": await self._latest_catalog_sync(),
        }

    async def _latest_catalog_sync(self) -> dict[str, Any] | None:
        if self.repository is None:
            return None
        loader = getattr(self.repository, "latest_catalog_sync", None)
        if not callable(loader):
            return None
        return await loader("ib")

    async def search_catalog(
        self, *, query: str, kind: str | None, limit: int
    ) -> list[dict[str, Any]]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        if await self.repository.active_catalog("ib") is None:
            raise RuntimeError("screener_catalog_unavailable")
        return await self.repository.search_catalog_items(
            provider="ib", query=query, kind=kind, limit=limit
        )

    async def browse_catalog(self, *, kind: str, limit: int) -> list[dict[str, Any]]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        if await self.repository.active_catalog("ib") is None:
            raise RuntimeError("screener_catalog_unavailable")
        return await self.repository.browse_catalog_items(
            provider="ib", kind=kind, limit=limit
        )

    async def sync_catalog(self, *, idempotency_key: str) -> CatalogSyncResult:
        if self.catalog_coordinator is None:
            raise RuntimeError("screener_catalog_sync_unavailable")
        try:
            return await self.catalog_coordinator.sync(
                idempotency_key=idempotency_key
            )
        except BrokerError as exc:
            raise RuntimeError(exc.code) from exc

    async def catalog_overrides(self, *, provider: str) -> list[dict[str, Any]]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.catalog_overrides(provider)

    async def create_catalog_override(
        self, payload: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.create_catalog_override(
            **payload, actor=actor
        )

    async def update_catalog_override(
        self,
        *,
        provider: str,
        kind: str,
        item_key: str,
        payload: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.update_catalog_override(
            provider=provider,
            kind=kind,
            item_key=item_key,
            **payload,
            actor=actor,
        )

    async def disable_catalog_override(
        self,
        *,
        provider: str,
        kind: str,
        item_key: str,
        actor: str,
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.disable_catalog_override(
            provider=provider,
            kind=kind,
            item_key=item_key,
            actor=actor,
        )

    async def create_definition(
        self, definition: ScreenerDefinition, *, actor: str
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        if definition.revision != 1:
            raise ValueError("screener_initial_revision_invalid")
        exists = getattr(self.repository, "definition_exists", None)
        if callable(exists) and await exists(definition.id):
            raise RuntimeError("screener_definition_exists")
        result = await self.repository.create_definition(definition, actor=actor)
        self.dashboard_snapshots.notify(definition.id)
        return result

    async def create_small_cap_hod_preset(
        self,
        request: SmallCapHodPresetRequest,
        *,
        actor: str,
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        catalog_status = await self.catalog_status()
        # Creating this preset needs a Catalog version to record as authoring
        # provenance, but a stale last-known-good snapshot remains usable.
        if catalog_status["status"] == "NOT_SYNCED":
            raise RuntimeError("screener_catalog_unavailable")
        capability = await self.adapter_capability()
        active_version, _items = await self.repository.active_catalog_items(
            capability.adapter.provider
        )
        definition = build_small_cap_hod_preset(
            request,
            capability=capability,
            catalog_version=active_version,
        )
        exists = getattr(self.repository, "definition_exists", None)
        if callable(exists) and await exists(definition.id):
            raise RuntimeError("screener_definition_exists")
        plan = self.compiler.compile(
            definition,
            capability=capability,
            for_start=False,
        )
        await self.repository.create_definition(definition, actor=actor)
        await self.repository.save_compiled_plan(
            definition.id,
            revision=definition.revision,
            plan=plan,
        )
        result = await self.repository.get_definition(definition.id)
        self.dashboard_snapshots.notify(definition.id)
        return result

    async def update_definition(
        self,
        definition: ScreenerDefinition,
        *,
        expected_revision: int,
        actor: str,
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        if definition.revision != expected_revision:
            raise RuntimeError("screener_revision_conflict")
        current = await self.repository.get_definition(definition.id)
        current_payload = current.get("definition")
        if not isinstance(current_payload, dict):
            raise RuntimeError("screener_definition_invalid")
        result = await self.repository.update_definition(
            definition,
            expected_revision=expected_revision,
            actor=actor,
        )
        self.dashboard_snapshots.notify(definition.id)
        return result

    async def definition(self, screener_id: str) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.get_definition(screener_id)

    async def definitions(self) -> list[dict[str, Any]]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.list_definitions()

    async def compile_definition(
        self, screener_id: str, *, for_start: bool = False
    ) -> CompiledScreenerPlan:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        record = await self.repository.get_definition(screener_id)
        definition = _stored_definition(record)
        capability = await self.adapter_capability()
        plan = self.compiler.compile(
            definition,
            capability=capability,
            for_start=for_start,
        )
        await self.repository.save_compiled_plan(
            screener_id, revision=definition.revision, plan=plan
        )
        return plan

    async def create_preview(
        self, screener_id: str, request: PreviewRequest
    ) -> PreviewAccepted:
        if self.repository is None or self.preview_coordinator is None:
            raise RuntimeError("screener_preview_unavailable")
        record = await self.repository.get_definition(screener_id)
        definition = _stored_definition(record)
        plan = await self.compile_definition(screener_id, for_start=False)
        return await self.preview_coordinator.submit(
            definition=definition,
            plan=plan,
            request=request,
        )

    async def preview_draft(self, request: DraftPreviewRequest) -> PreviewAccepted:
        if self.repository is None or self.preview_coordinator is None:
            raise RuntimeError("screener_preview_unavailable")
        definition = request.definition
        capability = await self.adapter_capability()
        plan = self.compiler.compile(
            definition,
            capability=capability,
            for_start=False,
        )
        transient = TransientPreviewRepository()
        coordinator = PreviewCoordinator(
            repository=transient,  # type: ignore[arg-type]
            broker_runner=self.preview_coordinator.broker_runner,
            redis=self.preview_coordinator.redis,
            stage_timeout_seconds=self.preview_coordinator.stage_timeout_seconds,
            field_timeout_seconds=self.preview_coordinator.field_timeout_seconds,
            symbol_concurrency=self.preview_coordinator.symbol_concurrency,
            field_cache_repository=self.repository,
            enrichment_semaphore=self.preview_coordinator.enrichment_semaphore,
        )
        preview_request = PreviewRequest(
            throughStage=request.throughStage,
            maxSymbols=request.maxSymbols,
        )
        accepted = await coordinator.submit(
            definition=definition, plan=plan, request=preview_request
        )
        self._draft_preview_coordinators[accepted.runId] = coordinator
        self._draft_preview_repositories[accepted.runId] = transient

        async def cleanup() -> None:
            try:
                await transient.finished.wait()
                await coordinator.wait_for_completion(accepted.runId)
                await coordinator.wait_for_enrichment()
            finally:
                await coordinator.stop()
                self._draft_preview_coordinators.pop(accepted.runId, None)
                # Keep the completed draft trace available long enough for the
                # modal to recover from a missed realtime event or reconnect.
                await asyncio.sleep(600)
                self._draft_preview_repositories.pop(accepted.runId, None)

        cleanup_task = asyncio.create_task(
            cleanup(), name=f"screener-draft-preview-cleanup:{accepted.runId}"
        )
        self._draft_preview_cleanup_tasks.add(cleanup_task)
        cleanup_task.add_done_callback(self._draft_preview_cleanup_tasks.discard)
        return accepted

    async def preview(
        self, run_id: str, *, wait_seconds: float = 0
    ) -> dict[str, Any]:
        transient = self._draft_preview_repositories.get(run_id)
        if transient is not None:
            if wait_seconds > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        transient.finished.wait(), timeout=wait_seconds
                    )
            return await transient.get_preview_run(run_id)
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.get_preview_run(run_id)

    async def cancel_preview(self, run_id: str) -> dict[str, Any]:
        draft = self._draft_preview_coordinators.get(run_id)
        if draft is not None:
            return await draft.cancel(run_id)
        transient = self._draft_preview_repositories.get(run_id)
        if transient is not None:
            current = await transient.get_preview_run(run_id)
            return {
                "runId": run_id,
                "status": current.get("status"),
                "previewCancelled": False,
                "enrichmentTasksCancelled": 0,
                "alreadyTerminal": current.get("status")
                in {"COMPLETED", "FAILED", "CANCELLED"},
            }
        coordinator_result: dict[str, Any] = {}
        if self.preview_coordinator is not None:
            coordinator_result = await self.preview_coordinator.cancel(run_id)
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        current = await self.repository.get_preview_run(run_id)
        if coordinator_result.get("previewCancelled") or coordinator_result.get(
            "enrichmentTasksCancelled"
        ):
            return {**coordinator_result, "status": current.get("status")}
        if current.get("status") in {"COMPLETED", "FAILED", "CANCELLED"}:
            return {
                "runId": run_id,
                "status": current.get("status"),
                "previewCancelled": False,
                "enrichmentTasksCancelled": 0,
                "alreadyTerminal": True,
            }
        return await self.repository.request_preview_cancel(run_id)

    async def preview_stage_symbols(
        self, run_id: str, stage_key: str, *, offset: int, limit: int
    ) -> dict[str, Any]:
        transient = self._draft_preview_repositories.get(run_id)
        if transient is not None:
            return await transient.preview_stage_symbols(
                run_id, stage_key, offset=offset, limit=limit
            )
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.preview_stage_symbols(
            run_id, stage_key, offset=offset, limit=limit
        )

    async def start_runtime(self, screener_id: str) -> dict[str, Any]:
        if self.repository is None or self.runtime_coordinator is None:
            raise RuntimeError("screener_runtime_unavailable")
        record = await self.repository.get_definition(screener_id)
        definition = _stored_definition(record)
        plan = await self.compile_definition(screener_id, for_start=True)
        result = asdict(
            await self.runtime_coordinator.start(
                definition=definition,
                plan=plan,
            )
        )
        self.dashboard_snapshots.notify(screener_id)
        return result

    async def pause_runtime(self, screener_id: str) -> dict[str, Any]:
        if self.runtime_coordinator is None:
            raise RuntimeError("screener_runtime_unavailable")
        result = asdict(await self.runtime_coordinator.pause(screener_id))
        self.dashboard_snapshots.notify(screener_id)
        return result

    async def resume_runtime(self, screener_id: str) -> dict[str, Any]:
        if self.runtime_coordinator is None:
            raise RuntimeError("screener_runtime_unavailable")
        result = asdict(await self.runtime_coordinator.resume(screener_id))
        self.dashboard_snapshots.notify(screener_id)
        return result

    async def stop_runtime(self, screener_id: str) -> dict[str, Any]:
        if self.runtime_coordinator is None:
            raise RuntimeError("screener_runtime_unavailable")
        result = asdict(await self.runtime_coordinator.stop(screener_id))
        # A persisted/stale runtime may be stopped without a live _Worker to
        # emit a summary. Other viewers still need the canonical replacement.
        self.dashboard_snapshots.notify(screener_id)
        return result

    async def runtime_state(self, screener_id: str) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        runtime = await self.repository.runtime_state(screener_id)
        latest_cycle = getattr(self.runtime_coordinator, "latest_cycle", None)
        live = latest_cycle(screener_id) if latest_cycle is not None else None
        if live is not None:
            runtime = {**runtime, "summary": {**(runtime.get("summary") or {}), "lastCycleResult": live}}
        return runtime

    async def report_scan_days(self, screener_id: str, *, definition_hash: str,
                               after: date | None = None, limit: int = 200) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.report_scan_days(
            screener_id, definition_hash=definition_hash, after=after, limit=limit)

    async def report_scan_archive(
        self, screener_id: str, *, definition_hash: str, session_date: date,
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.report_scan_archive(
            screener_id, definition_hash=definition_hash, session_date=session_date,
        )

    async def runtime_candidates(
        self,
        screener_id: str,
        *,
        lifecycle: str | None,
        session_date: date | None,
        cycle_id: str | None,
        offset: int,
        limit: int,
        enrich_display: bool = True,
        definition_record: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        if definition_record is None:
            definition_record = await self.repository.get_definition(screener_id)
        definition = ScreenerDefinition.model_validate(definition_record["definition"])
        current_date = datetime.now(timezone.utc).astimezone(
            ZoneInfo(definition.runtime.timezone)
        ).date()
        # With no explicit date, ask the repository for the most recent
        # RESULTS group that actually exists.  Defaulting to today's calendar
        # date made the panel blank before the first completed cycle and hid a
        # newly-created candidate set until the next session navigation.
        selected_date = session_date
        page = await self.repository.runtime_candidates(
            screener_id,
            lifecycle=lifecycle,
            session_date=selected_date,
            cycle_id=cycle_id,
            offset=offset,
            limit=limit,
        )
        # Historical recommendations carry only replay evidence. In the current
        # cycle the worker still owns the full live values for the same symbols.
        latest_cycle = getattr(self.runtime_coordinator, "latest_cycle", None)
        live = latest_cycle(screener_id) if latest_cycle is not None else None
        if live is not None:
            live_symbols = {item["symbolKey"]: item for item in live.get("symbols", [])}
            for candidate in page.get("items", []):
                if candidate.get("cycle_id") != live.get("cycleId"):
                    continue
                live_item = live_symbols.get(candidate["symbol_key"])
                if live_item is not None:
                    candidate["fields"] = dict(live_item["fields"])
        selected_date_value = page.get("sessionDate")
        if selected_date_value:
            selected_date = date.fromisoformat(str(selected_date_value))
            page["previousTradingDate"] = _adjacent_trading_date(
                selected_date, direction=-1
            ).isoformat()
            next_date = _adjacent_trading_date(selected_date, direction=1)
            page["nextTradingDate"] = (
                next_date.isoformat() if next_date <= current_date else None
            )
        page["timezone"] = definition.runtime.timezone
        if not enrich_display or not page.get("items"):
            return page
        items = list(page["items"])
        symbol_keys = [str(item["symbol_key"]) for item in items]
        adapter_id = await cache_namespace(self.broker_runner_client)
        display_cache: dict[str, dict[str, Any]] = {}
        preview_cache: dict[str, dict[str, Any]] = {}
        display_loader = getattr(self.repository, "symbol_display_cache", None)
        if adapter_id is not None and callable(display_loader):
            display_cache = await display_loader(
                adapter_id=adapter_id, symbol_keys=symbol_keys
            )
        preview_loader = getattr(self.repository, "preview_field_cache", None)
        if adapter_id is not None and callable(preview_loader):
            preview_cache = await preview_loader(
                adapter_id=adapter_id, symbol_keys=symbol_keys
            )
        pending_enrichment: list[asyncio.Task[None]] = []
        for candidate in items:
            symbol_key = str(candidate["symbol_key"])
            fields = dict(candidate.get("fields") or {})
            preview_item = preview_cache.get(symbol_key)
            if preview_item is not None and bool(preview_item.get("fresh")):
                fields = merge_missing_reference_fields(
                    fields, dict(preview_item.get("fields") or {})
                )
            display_item = display_cache.get(symbol_key)
            if display_item is not None and bool(display_item.get("fresh")):
                fields = merge_missing_reference_fields(
                    fields, dict(display_item.get("fields") or {})
                )
            candidate["fields"] = fields
            # Only issuer metadata is lazily filled. Dynamic values remain the
            # immutable quote snapshot captured when the candidate was created.
            if display_item is None or not bool(display_item.get("fresh")):
                task = self._queue_display_enrichment(definition, candidate)
                if task is not None:
                    pending_enrichment.append(task)
        if pending_enrichment and callable(display_loader):
            await asyncio.wait(
                set(pending_enrichment),
                timeout=min(5.0, max(1.0, self.settings.dependency_timeout_seconds)),
            )
            display_cache = await display_loader(
                adapter_id=adapter_id, symbol_keys=symbol_keys
            )
            for candidate in items:
                display_item = display_cache.get(str(candidate["symbol_key"]))
                if display_item is not None and bool(display_item.get("fresh")):
                    candidate["fields"] = merge_missing_reference_fields(
                        dict(candidate.get("fields") or {}),
                        dict(display_item.get("fields") or {}),
                    )
        page["items"] = items
        page["displayEnrichmentQueued"] = sum(
            1
            for symbol_key in symbol_keys
            if not bool((display_cache.get(symbol_key) or {}).get("fresh"))
        )
        return page

    async def _dashboard_snapshot_item(self, screener_id: str) -> dict[str, Any]:
        record = await self.definition(screener_id)
        definition = dict(record["definition"])
        async def read_runtime():
            try:
                return await self.runtime_state(screener_id)
            except KeyError as exc:
                if exc.args != ("screener_runtime_not_found",):
                    raise
                return None

        runtime, page = await asyncio.gather(
            read_runtime(),
            self.runtime_candidates(
                screener_id, lifecycle="CANDIDATE", session_date=None,
                cycle_id=None, offset=0, limit=100, enrich_display=False,
                definition_record=record,
            ),
        )
        return {
            "definition": {
                **definition,
                **{key: record[key] for key in ("status", "enabled", "updated_at") if key in record},
                "timezone": definition.get("runtime", {}).get("timezone"),
            },
            "candidateDefinition": definition,
            "runtime": runtime,
            "recentCandidates": latest_candidate_page(page),
        }

    async def dashboard_snapshot(self, screener_id: str) -> dict[str, Any]:
        return await self.dashboard_snapshots.read(screener_id)

    async def runtime_candidate_calendar(
        self,
        screener_id: str,
        *,
        month: date,
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        definition_record = await self.repository.get_definition(screener_id)
        definition = ScreenerDefinition.model_validate(definition_record["definition"])
        month_start = month.replace(day=1)
        next_month = (month_start + timedelta(days=32)).replace(day=1)
        stored = await self.repository.runtime_candidate_dates(
            screener_id,
            start_date=month_start,
            end_date=next_month,
        )
        trading_dates: list[str] = []
        cursor = month_start
        while cursor < next_month:
            if is_us_equity_trading_day(cursor):
                trading_dates.append(cursor.isoformat())
            cursor += timedelta(days=1)
        current_date = datetime.now(timezone.utc).astimezone(
            ZoneInfo(definition.runtime.timezone)
        ).date()
        return {
            "month": month_start.strftime("%Y-%m"),
            "timezone": definition.runtime.timezone,
            "currentDate": current_date.isoformat(),
            "latestCandidateDate": stored.get("latestDate"),
            "datesWithCandidates": stored.get("dates", []),
            "tradingDates": trading_dates,
        }

    def _queue_display_enrichment(
        self, definition: ScreenerDefinition, candidate: dict[str, Any]
    ) -> asyncio.Task[None] | None:
        if self.broker_runner_client is None:
            return None
        key = ("current", str(candidate["symbol_key"]))
        existing = self._display_enrichment_by_key.get(key)
        if existing is not None:
            return existing
        self._display_enrichment_keys.add(key)
        task = asyncio.create_task(
            self._enrich_display_fields(definition, candidate),
            name=f"screener-display-fields:{key[1]}",
        )
        self._display_enrichment_tasks.add(task)
        self._display_enrichment_by_key[key] = task

        def finished(done: asyncio.Task[None]) -> None:
            self._display_enrichment_tasks.discard(done)
            self._display_enrichment_keys.discard(key)
            if self._display_enrichment_by_key.get(key) is done:
                self._display_enrichment_by_key.pop(key, None)

        task.add_done_callback(finished)
        return task

    async def _enrich_display_fields(
        self, definition: ScreenerDefinition, candidate: dict[str, Any]
    ) -> None:
        if self.broker_runner_client is None or self.repository is None:
            return
        discovery = dict(candidate.get("discovery") or {})
        contract = dict(discovery.get("contract") or {})
        contract.setdefault("symbol", str(candidate.get("symbol") or ""))
        contract.setdefault("secType", "STK")
        contract.setdefault("exchange", "SMART")
        contract.setdefault("currency", "USD")
        symbol_key = str(candidate["symbol_key"])
        if symbol_key.startswith("conid:") and "conId" not in contract:
            try:
                contract["conId"] = int(symbol_key.split(":", 1)[1])
            except ValueError:
                pass
        async with self._display_enrichment_semaphore:
            try:
                details = await asyncio.wait_for(
                    self.broker_runner_client.contract_details(contract),
                    timeout=min(5.0, max(1.0, self.settings.dependency_timeout_seconds)),
                )
                fields = normalize_ib_classification(
                    details,
                    contract_id=(
                        int(contract["conId"]) if contract.get("conId") is not None else None
                    ),
                )
                now = datetime.now(timezone.utc)
                saver = getattr(self.repository, "upsert_symbol_display_cache", None)
                source = await cache_namespace(self.broker_runner_client)
                if source is not None and callable(saver):
                    await saver(
                        adapter_id=source,
                        symbol_key=symbol_key,
                        symbol=str(candidate.get("symbol") or ""),
                        fields=fields,
                        fetched_at=now,
                        # Company classification is slow-moving UI metadata.
                        expires_at=now + timedelta(days=7),
                    )
                    self.dashboard_snapshots.notify(definition.id)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception(
                    "Lazy Screener candidate display enrichment failed",
                    extra={"screener_id": definition.id, "symbol_key": symbol_key},
                )

    async def runtime_events(
        self, screener_id: str, *, offset: int, limit: int
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.runtime_events(
            screener_id, offset=offset, limit=limit
        )

    async def runtime_logs(
        self, screener_id: str, *, offset: int, limit: int
    ) -> dict[str, Any]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        return await self.repository.runtime_logs(
            screener_id, offset=offset, limit=limit
        )

    async def event_actions(self, event_id: str) -> list[dict[str, Any]]:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        await self.repository.screener_event_context(event_id)
        return await self.repository.screener_event_actions(event_id)

    async def retry_event_notifications(self, event_id: str) -> list[dict[str, Any]]:
        if self.action_coordinator is None:
            raise RuntimeError("screener_actions_unavailable")
        return await self.action_coordinator.retry_notifications(event_id)

    async def create_event_deployment(
        self, event_id: str, *, actor: str
    ) -> dict[str, Any]:
        if self.action_coordinator is None:
            raise RuntimeError("screener_actions_unavailable")
        return await self.action_coordinator.create_manual_deployment(
            event_id, actor=actor
        )

    async def recover_runtimes(self) -> dict[str, int]:
        if self.repository is None or self.runtime_coordinator is None:
            return {"recovered": 0, "failed": 0}

        async def load(
            screener_id: str,
        ) -> tuple[ScreenerDefinition, CompiledScreenerPlan]:
            record = await self.repository.get_definition(screener_id)
            definition = _stored_definition(record)
            # A running definition was compiled and validated before
            # prepare_runtime enabled it. Reuse that durable plan during
            # process recovery so a transient Broker Runner startup race does
            # not permanently turn an otherwise recoverable runtime into
            # ERROR. The worker itself owns dependency reconnect/backoff.
            stored_plan = record.get("compiledPlan")
            if not isinstance(stored_plan, dict):
                # Legacy active revisions may predate durable compiled plans.
                plan = await self.compile_definition(screener_id, for_start=True)
            else:
                try:
                    plan = CompiledScreenerPlan.model_validate(stored_plan)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError("screener_compiled_plan_invalid") from exc
                if (
                    plan.definitionId != definition.id
                    or plan.definitionRevision != definition.revision
                ):
                    raise RuntimeError("screener_compiled_plan_revision_mismatch")
            return definition, plan

        return await self.runtime_coordinator.recover(definition_loader=load)

    async def readiness(self) -> ReadinessResponse:
        dependencies = {
            "database": await self._database_status(),
            "redis": await self._redis_status(),
            "serviceRegistry": DependencyStatus(
                required=self.settings.service_registry_enabled,
                ready=self.registry_ready,
                code=(None if self.registry_ready else "screeners_registry_unavailable"),
            ),
            "brokerRunner": await self._resolver_status(
                self.broker_runner_resolver,
                code="screeners_broker_runner_unavailable",
            ),
            "strategySpec": await self._resolver_status(
                self.strategy_spec_resolver,
                code="screeners_strategy_spec_unavailable",
            ),
        }
        ready = all(not item.required or item.ready for item in dependencies.values())
        return ReadinessResponse(
            status="ready" if ready else "not_ready", dependencies=dependencies
        )

    async def retention(self, *, dry_run: bool) -> RetentionResponse:
        if self.repository is None:
            raise RuntimeError("screeners_database_unavailable")
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.settings.retention_days)
        result = (
            await self.repository.retention_plan(cutoff)
            if dry_run
            else await self.repository.cleanup_retention(cutoff)
        )
        return RetentionResponse(
            dryRun=dry_run,
            cutoff=cutoff.isoformat(),
            stageSymbolResults=int(result.get("stage_symbol_results") or 0),
            runStages=int(result.get("run_stages") or 0),
            candidates=int(result.get("candidates") or 0),
            symbolDisplayCache=int(result.get("symbol_display_cache") or 0),
        )

    async def _database_status(self) -> DependencyStatus:
        required = self.settings.database_required
        if self.repository is None:
            return DependencyStatus(
                required=required,
                ready=False,
                code="screeners_database_unavailable",
            )
        try:
            async with asyncio.timeout(self.settings.dependency_timeout_seconds):
                ready = await self.repository.ping()
        except Exception as exc:
            if is_schema_unavailable(exc):
                return DependencyStatus(required=required, ready=False,
                                        code="screeners_report_schema_unavailable")
            LOGGER.exception("Screeners database readiness check failed")
            ready = False
        return DependencyStatus(
            required=required,
            ready=ready,
            code=None if ready else "screeners_database_unavailable",
        )

    async def _redis_status(self) -> DependencyStatus:
        required = self.settings.redis_required
        if self.redis_client is None:
            return DependencyStatus(
                required=required,
                ready=False,
                code="screeners_redis_unavailable",
            )
        try:
            async with asyncio.timeout(self.settings.dependency_timeout_seconds):
                ready = bool(await self.redis_client.ping())
        except Exception:
            LOGGER.exception("Screeners Redis readiness check failed")
            ready = False
        return DependencyStatus(
            required=required,
            ready=ready,
            code=None if ready else "screeners_redis_unavailable",
        )

    async def _resolver_status(
        self, resolver: ServiceConfigResolver, *, code: str
    ) -> DependencyStatus:
        try:
            async with asyncio.timeout(self.settings.dependency_timeout_seconds):
                config = await resolver.resolve(force=True)
            ready = bool(config.base_url)
        except Exception:
            LOGGER.exception("Screeners dependency discovery failed", extra={"code": code})
            ready = False
        return DependencyStatus(required=True, ready=ready, code=None if ready else code)

    async def _retention_loop(self) -> None:
        cleanup_due = True
        while not self._retention_stop.is_set():
            changed = self.repository.retention_changes
            deadline = None
            try:
                if cleanup_due:
                    await self.retention(dry_run=False)
                    cleanup_due = False
                deadline = await self.repository.next_retention_deadline(self.settings.retention_days)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Screeners retention awaits another committed source change")
            waiters = {asyncio.create_task(changed.wait()), asyncio.create_task(self._retention_stop.wait())}
            try:
                delay = None if deadline is None else max(0, (deadline-datetime.now(timezone.utc)).total_seconds())
                await asyncio.wait(waiters, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                cleanup_due = cleanup_due or deadline is not None and datetime.now(timezone.utc) >= deadline
            finally:
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)


__all__ = ["ScreenersService"]


def _as_utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def _iso(value: object) -> str | None:
    normalized = _as_utc(value)
    return normalized.isoformat() if normalized else None
