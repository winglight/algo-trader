"""Current position read projection; legacy position_groups are history only."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from decimal import Decimal
from typing import Any


async def read_current_positions(client: Any, deployment: Mapping[str, Any] | None,
                                 groups: list[dict[str, Any]], revision: str):
    def unavailable(code):
        return None, {"status": "UNAVAILABLE", "code": code}
    reader = getattr(client, "get_current_strategy_positions", None)
    if deployment is None or not callable(reader):
        return unavailable("CURRENT_POSITION_SOURCE_UNAVAILABLE")
    symbols = {str(g.get("symbol") or "").strip().upper() for g in groups}
    symbols.add(str(deployment.get("symbol_override") or "").strip().upper())
    for binding in deployment.get("subscription_bindings") or []:
        if isinstance(binding, Mapping):
            symbols.add(str(binding.get("symbol") or "").strip().upper())
    symbols.discard("")
    if not symbols or len(symbols) > 16:
        return unavailable("CURRENT_POSITION_SYMBOL_SCOPE_UNAVAILABLE")
    tasks = []
    try:
        async with asyncio.timeout(5):
            tasks = [asyncio.create_task(reader(symbol)) for symbol in sorted(symbols)]
            packets = await asyncio.gather(*tasks)
        result = []
        owner = f"spec-deployment:{deployment['deployment_id']}"
        for symbol, packet in zip(sorted(symbols), packets):
            if (not isinstance(packet, Mapping)
                    or packet.get("schemaVersion") != "strategy-positions.v1"
                    or packet.get("ledgerRevision") != revision
                    or not isinstance(packet.get("positions"), list)):
                return unavailable("CURRENT_POSITION_REVISION_UNVERIFIED")
            for row in packet["positions"]:
                if not isinstance(row, Mapping):
                    return unavailable("CURRENT_POSITION_EVIDENCE_INCOMPLETE")
                if row.get("ownerId") != owner:
                    continue
                qty = Decimal(str(row.get("quantity")))
                cost = Decimal(str(row.get("avgCost")))
                if (row.get("deploymentId") != deployment["deployment_id"]
                        or str(row.get("symbol") or "").upper() != symbol
                        or row.get("side") not in {"LONG", "SHORT"}
                        or not qty.is_finite() or qty <= 0
                        or not cost.is_finite() or cost <= 0
                        or not row.get("positionId") or not row.get("openedAt")
                        or row.get("issues")):
                    return unavailable("CURRENT_POSITION_EVIDENCE_INCOMPLETE")
                # No account identifiers or entry links are needed by this UI.
                result.append({key: row.get(key) for key in (
                    "positionId", "ownerId", "deploymentId", "symbol", "side",
                    "quantity", "avgCost", "openedAt", "issues",
                )})
        return result, {"status": "AVAILABLE", "ledgerRevision": revision}
    except asyncio.CancelledError:
        raise
    except Exception:
        # Never present a failed/old deployment as flat or reuse legacy groups.
        return unavailable("CURRENT_POSITION_SOURCE_UNAVAILABLE")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
