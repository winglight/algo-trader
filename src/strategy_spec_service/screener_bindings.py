"""Version-pinned Screener strategy bindings, independent of screening evidence.

Saving bindings never creates deployments, consumes candidates or changes actions.
There is no product limit on the number of bindings per Screener.
"""
from __future__ import annotations
from uuid import uuid4
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from ati_shared_sdk.common.screener_report_replay import CONFIRMED_SELECTION_VERSION

router = APIRouter(prefix="/spec/screener-bindings", tags=["screener-bindings"])


class SaveBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    screenerId: str = Field(min_length=1, max_length=191)
    packageId: int = Field(gt=0)
    versionId: int = Field(gt=0)


class ScreenerBindings:
    def __init__(self, repository):
        self.repo = repository

    async def ensure_schema(self):
        await self.repo.execute("""CREATE TABLE IF NOT EXISTS screener_strategy_bindings (
            binding_id VARCHAR(64) PRIMARY KEY, screener_id VARCHAR(191) NOT NULL,
            package_id BIGINT UNSIGNED NOT NULL, version_id BIGINT UNSIGNED NOT NULL,
            definition_hash VARCHAR(64) NOT NULL, spec_hash VARCHAR(64) NOT NULL,
            selection_policy VARCHAR(80) NOT NULL, enabled BOOLEAN NOT NULL DEFAULT 0,
            revision BIGINT NOT NULL DEFAULT 1,
            created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
            UNIQUE KEY uq_screener_strategy_version(screener_id,package_id,version_id)
        )""")

    async def list(self, screener_id):
        rows = await self.repo.fetch_all("""SELECT b.*,p.name AS strategy_name,v.version_label
            FROM screener_strategy_bindings b JOIN strategy_packages p ON p.id=b.package_id
            JOIN strategy_package_versions v ON v.id=b.version_id
            WHERE b.screener_id=? ORDER BY b.created_at,b.binding_id""", (screener_id,))
        return [{"bindingId": r["binding_id"], "screenerId": r["screener_id"],
                 "packageId": r["package_id"], "versionId": r["version_id"],
                 "strategyName": r["strategy_name"], "versionLabel": r["version_label"],
                 "definitionHash": r["definition_hash"], "specHash": r["spec_hash"],
                 "selectionPolicy": r["selection_policy"], "enabled": bool(r["enabled"]),
                 "revision": r["revision"]} for r in rows]

    async def save(self, payload, *, definition):
        version = await self.repo.get_version(payload.versionId)
        if version is None or int(version["package_id"]) != payload.packageId:
            raise ValueError("SCREENER_STRATEGY_VERSION_MISMATCH")
        bundle = await self.repo.get_version_bundle(payload.versionId)
        metadata = bundle.normalized_spec.metadata if bundle else None
        if metadata is None or getattr(metadata, "usage", None) != "SCREENER":
            raise ValueError("SCREENER_STRATEGY_TEMPLATE_REQUIRED")
        # Immutable version bindings: later package edits cannot retarget them.
        await self.repo.execute("""INSERT INTO screener_strategy_bindings
            (binding_id,screener_id,package_id,version_id,definition_hash,spec_hash,selection_policy)
            VALUES (?,?,?,?,?,?,?) ON DUPLICATE KEY UPDATE binding_id=binding_id""",
            ("binding-" + uuid4().hex, payload.screenerId, payload.packageId, payload.versionId,
             definition["definition_hash"], version["spec_hash"], CONFIRMED_SELECTION_VERSION))
        return {"items": await self.list(payload.screenerId), "executionStarted": False}


def bindings(request):
    repo = getattr(request.app.state, "strategy_spec_repository", None)
    if repo is None:
        raise HTTPException(503, detail="Strategy repository unavailable")
    return ScreenerBindings(repo)


@router.get("")
async def list_bindings(request: Request, screenerId: str):
    return {"items": await bindings(request).list(screenerId)}


@router.post("")
async def save_binding(payload: SaveBinding, request: Request):
    from .reports_api import combinations
    try:
        definition = await combinations(request)._screeners_read("get_definition", payload.screenerId)
        return await bindings(request).save(payload, definition=definition)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
