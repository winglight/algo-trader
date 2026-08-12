from __future__ import annotations

from src.screeners.classification import (
    empty_classification,
    normalize_ib_classification,
)


def test_ib_classification_uses_common_sector_hierarchy_and_contract_match() -> None:
    result = normalize_ib_classification(
        [
            {
                "contract": {"conId": 1},
                "industry": "Financial",
                "category": "Banking",
                "subcategory": "Banks",
            },
            {
                "contract": {"conId": 2},
                "industry": "Technology",
                "category": "Computers",
                "subcategory": "Software",
            },
        ],
        contract_id=2,
    )

    assert result == {
        "sector": "Technology",
        "industry": "Computers",
        "subIndustry": "Software",
        "classificationScheme": "IB_CONTRACT_DETAILS",
        "classificationStatus": "AVAILABLE",
    }


def test_empty_classification_is_explicitly_unavailable() -> None:
    assert empty_classification() == {
        "sector": None,
        "industry": None,
        "subIndustry": None,
        "classificationScheme": "IB_CONTRACT_DETAILS",
        "classificationStatus": "UNAVAILABLE",
    }
