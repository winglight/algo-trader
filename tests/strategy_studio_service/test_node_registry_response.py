from src.strategy_studio_service.schemas import StrategyStudioNodeDefinition
from src.strategy_studio_service.service import StrategyStudioService


def test_node_registry_item_keeps_only_designer_fields() -> None:
    definition = StrategyStudioNodeDefinition(
        nodeType="decision.example",
        title="Example",
        category="decision",
        description="Example node",
        inputKeys=["features"],
        optionalInputKeys=["context"],
        configSchema={
            "required": ["threshold", "", 123],
            "properties": {
                "threshold": {"type": "number", "minimum": 0, "maximum": 1},
                "secret": {"type": "string"},
            },
        },
        uiSchema={
            "fields": [
                {"name": "threshold", "component": "number", "label": "Threshold"},
                {"name": "mode", "component": "select", "options": ["research", "paper"]},
                {"name": "", "component": "text"},
            ]
        },
        outputSchema={"type": "object", "properties": {"secret": {"type": "string"}}},
        inputContracts={
            "features": {
                "objectType": "feature_set",
                "allowMultiple": True,
                "maxConnections": 4,
                "description": "full contract detail",
            },
            "context": {
                "objectType": "context",
                "maxConnections": 1,
            },
        },
        outputContract={
            "objectType": "decision_result",
            "primaryFromPath": "$.data.decision",
            "publishable": False,
        },
    )

    item = StrategyStudioService._to_node_registry_item(definition).model_dump(by_alias=True)

    assert item == {
        "nodeType": "decision.example",
        "title": "Example",
        "category": "decision",
        "description": "Example node",
        "inputKeys": ["features"],
        "optionalInputKeys": ["context"],
            "configSchema": {
                "required": ["threshold"],
                "properties": {
                    "threshold": {"type": "number", "minimum": 0, "maximum": 1},
                    "secret": {"type": "string"},
                },
            },
            "configUiSchema": {
                "fields": [
                    {"name": "threshold", "component": "number", "label": "Threshold"},
                    {"name": "mode", "component": "select", "options": ["research", "paper"]},
                ]
            },
            "inputContracts": {"features": {"allowMultiple": True, "maxConnections": 4}},
            "outputContract": {"primaryFromPath": "$.data.decision"},
        }
    assert "uiSchema" not in item
    assert "outputSchema" not in item
    assert "description" not in item["inputContracts"]["features"]
