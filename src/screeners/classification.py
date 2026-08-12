"""Adapter classification normalization for Screener candidate display."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


CLASSIFICATION_SCHEME_IB = "IB_CONTRACT_DETAILS"


def empty_classification(*, status: str = "UNAVAILABLE") -> dict[str, Any]:
    return {
        "sector": None,
        "industry": None,
        "subIndustry": None,
        "classificationScheme": CLASSIFICATION_SCHEME_IB,
        "classificationStatus": status,
    }


def normalize_ib_classification(
    details: Sequence[Mapping[str, Any]],
    *,
    contract_id: int | None = None,
) -> dict[str, Any]:
    """Map IB's industry/category/subcategory hierarchy to common UI names."""

    selected: Mapping[str, Any] | None = None
    if contract_id is not None:
        for item in details:
            contract = item.get("contract")
            if isinstance(contract, Mapping) and _as_int(contract.get("conId")) == contract_id:
                selected = item
                break
    if selected is None:
        selected = next(iter(details), None)
    if selected is None:
        return empty_classification()

    sector = _text(selected.get("industry"))
    industry = _text(selected.get("category"))
    sub_industry = _text(selected.get("subcategory"))
    available = sum(value is not None for value in (sector, industry, sub_industry))
    status = "AVAILABLE" if available == 3 else "PARTIAL" if available else "UNAVAILABLE"
    return {
        "sector": sector,
        "industry": industry,
        "subIndustry": sub_industry,
        "classificationScheme": CLASSIFICATION_SCHEME_IB,
        "classificationStatus": status,
    }


def _text(value: Any) -> str | None:
    normalized = str(value or "").strip()
    return normalized or None


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


__all__ = [
    "CLASSIFICATION_SCHEME_IB",
    "empty_classification",
    "normalize_ib_classification",
]
