"""Version-pinned authorization for the dedicated Screener execution owner."""

from uuid import uuid4
from datetime import UTC, datetime
from time import perf_counter
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from ati_shared_sdk.common.http_security import get_current_user
from pydantic import BaseModel, ConfigDict, Field
from ati_shared_sdk.common.screener_report_replay import CONFIRMED_SELECTION_VERSION
from ati_shared_sdk.common.screener_strategy import ScreenerStrategyContract

router = APIRouter(prefix="/spec/screener-bindings", tags=["screener-bindings"])
BINDING_SCHEMA = """CREATE TABLE IF NOT EXISTS screener_strategy_bindings (
    binding_id VARCHAR(64) PRIMARY KEY,screener_id VARCHAR(191) NOT NULL,
    package_id BIGINT UNSIGNED NOT NULL,version_id BIGINT UNSIGNED NOT NULL,
    definition_hash VARCHAR(64) NOT NULL,spec_hash VARCHAR(64) NOT NULL,
    selection_policy VARCHAR(80) NOT NULL,enabled BOOLEAN NOT NULL DEFAULT 0,
    enabled_at DATETIME(6) NULL,revision BIGINT NOT NULL DEFAULT 1,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_screener_strategy_version(screener_id,package_id,version_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""


class SaveBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    screenerId: str = Field(min_length=1, max_length=191)
    packageId: int = Field(gt=0)
    versionId: int = Field(gt=0)


class SetEnabled(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    expectedRevision: int = Field(gt=0)


class ScreenerBindings:
    def __init__(self, repository, execution=None):
        self.repo, self.execution = repository, execution

    async def ensure_schema(self):
        await self.repo.execute(BINDING_SCHEMA)
        await self.repo.execute(
            "ALTER TABLE screener_strategy_bindings ADD COLUMN IF NOT EXISTS enabled_at DATETIME(6) NULL"
        )

    async def list(self, screener_id):
        rows = await self.repo.fetch_all(
            """SELECT b.*,p.name AS strategy_name,v.version_label,x.error_code
            FROM screener_strategy_bindings b JOIN strategy_packages p ON p.id=b.package_id
            JOIN strategy_package_versions v ON v.id=b.version_id
            LEFT JOIN screener_strategy_execution x ON x.binding_id=b.binding_id
            WHERE b.screener_id=? ORDER BY b.created_at,b.binding_id""",
            (screener_id,),
        )
        return [
            {
                "bindingId": r["binding_id"],
                "screenerId": r["screener_id"],
                "packageId": r["package_id"],
                "versionId": r["version_id"],
                "strategyName": r["strategy_name"],
                "versionLabel": r["version_label"],
                "definitionHash": r["definition_hash"],
                "specHash": r["spec_hash"],
                "selectionPolicy": r["selection_policy"],
                "enabled": bool(r["enabled"]),
                "executionStatus": "HELD"
                if r.get("error_code")
                else "ARMED"
                if r["enabled"]
                else "PAUSED",
                "revision": r["revision"],
            }
            for r in rows
        ]

    def available(self):
        if self.execution is None:
            raise ValueError("SCREENER_EXECUTION_UNAVAILABLE")
        self.execution.require_available()

    async def save(self, payload, *, definition):
        self.available()
        version = await self.repo.get_version(payload.versionId)
        if version is None or int(version["package_id"]) != payload.packageId:
            raise ValueError("SCREENER_STRATEGY_VERSION_MISMATCH")
        bundle = await self.repo.get_version_bundle(payload.versionId)
        spec = bundle.normalized_spec if bundle else None
        if spec is None or getattr(spec.metadata, "usage", None) != "SCREENER":
            raise ValueError("SCREENER_STRATEGY_TEMPLATE_REQUIRED")
        ScreenerStrategyContract.model_validate(spec.screener_strategy_spec)
        if spec.spec_hash != version["spec_hash"]:
            raise ValueError("SCREENER_STRATEGY_VERSION_CHANGED")
        authorized_at = datetime.now(UTC).replace(tzinfo=None)
        async with self.repo.session_factory() as session:
            await session.execute(
                """INSERT INTO screener_strategy_bindings
                (binding_id,screener_id,package_id,version_id,definition_hash,spec_hash,selection_policy,enabled,enabled_at)
                VALUES (?,?,?,?,?,?,?,1,?) ON DUPLICATE KEY UPDATE binding_id=binding_id""",
                (
                    "binding-" + uuid4().hex,
                    payload.screenerId,
                    payload.packageId,
                    payload.versionId,
                    definition["definition_hash"],
                    version["spec_hash"],
                    CONFIRMED_SELECTION_VERSION,
                    authorized_at,
                ),
            )
            result = await session.execute(
                "SELECT * FROM screener_strategy_bindings WHERE screener_id=? AND package_id=? AND version_id=? FOR UPDATE",
                (payload.screenerId, payload.packageId, payload.versionId),
            )
            binding = (await self.repo._consume(result, many=True))[0]
            if (
                binding["definition_hash"] != definition["definition_hash"]
                or binding["spec_hash"] != version["spec_hash"]
            ):
                raise ValueError("SCREENER_BOUND_IDENTITY_CHANGED")
            if not binding["enabled"]:
                await session.execute(
                    "UPDATE screener_strategy_bindings SET enabled=1,enabled_at=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP(6) WHERE binding_id=?",
                    (authorized_at, binding["binding_id"]),
                )
            session.after_commit(
                lambda: self.execution.signals.notify("screener.bindings", binding["binding_id"])
            )
            await session.commit()
        return {
            "items": await self.list(payload.screenerId),
            "executionEnabled": True,
            "executionStarted": False,
        }

    async def set_enabled(self, binding_id, payload):
        # Resume uses the same fully validated binding POST. Pause never removes
        # protective records for surviving native lots.
        if payload.enabled:
            raise ValueError("SCREENER_RESUME_REQUIRES_BINDING_VALIDATION")
        async with self.repo.session_factory() as session:
            result = await session.execute(
                "SELECT * FROM screener_strategy_bindings WHERE binding_id=? FOR UPDATE",
                (binding_id,),
            )
            rows = await self.repo._consume(result, many=True)
            if not rows:
                raise ValueError("SCREENER_BINDING_MISSING")
            row = rows[0]
            if row["revision"] != payload.expectedRevision:
                if row["enabled"] or row["revision"] != payload.expectedRevision + 1:
                    raise ValueError("SCREENER_BINDING_REVISION_CONFLICT")
            else:
                await session.execute(
                    "UPDATE screener_strategy_bindings SET enabled=0,revision=revision+1,updated_at=CURRENT_TIMESTAMP(6) WHERE binding_id=?",
                    (binding_id,),
                )
            if self.execution is not None:
                session.after_commit(
                    lambda: self.execution.signals.notify("screener.bindings", binding_id)
                )
            await session.commit()
        return {"items": await self.list(row["screener_id"])}


def bindings(request):
    repo = getattr(request.app.state, "strategy_spec_repository", None)
    if repo is None:
        raise HTTPException(503, detail="Strategy repository unavailable")
    return ScreenerBindings(repo, getattr(request.app.state, "screener_execution", None))


@router.get("")
async def list_bindings(request: Request, response: Response, screenerId: str):
    started = perf_counter()
    items = await bindings(request).list(screenerId)
    response.headers["Server-Timing"] = f"screener_bindings;dur={(perf_counter() - started) * 1000:.2f}"
    return {"items": items}


@router.post("")
async def save_binding(payload: SaveBinding, request: Request, user=Depends(get_current_user)):
    if "admin" not in user.roles:
        raise HTTPException(403, detail="SCREENER_EXECUTION_ADMIN_REQUIRED")
    service = bindings(request)
    try:
        service.available()
        definition = await service.execution.native.definition(payload.screenerId)
        return await service.save(payload, definition=definition)
    except ValueError as exc:
        raise HTTPException(
            503 if str(exc) == "SCREENER_EXECUTION_UNAVAILABLE" else 422, detail=str(exc)
        ) from exc


@router.patch("/{binding_id}")
async def pause_binding(
    binding_id: str, payload: SetEnabled, request: Request, user=Depends(get_current_user)
):
    if "admin" not in user.roles:
        raise HTTPException(403, detail="SCREENER_EXECUTION_ADMIN_REQUIRED")
    try:
        return await bindings(request).set_enabled(binding_id, payload)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
