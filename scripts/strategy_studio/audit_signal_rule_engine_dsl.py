#!/usr/bin/env python3
"""Audit Strategy Studio workflows for Signal Rule Engine DSL readiness."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

if sys.version_info < (3, 11):
    raise SystemExit("audit_signal_rule_engine_dsl.py requires Python 3.11. Run with `conda activate py311`.")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_DSL_MODULE_PATH = REPO_ROOT / "src" / "common" / "strategy_semantics" / "signal_rule_engine_dsl.py"
_DSL_SPEC = importlib.util.spec_from_file_location("signal_rule_engine_dsl", _DSL_MODULE_PATH)
if _DSL_SPEC is None or _DSL_SPEC.loader is None:
    raise RuntimeError(f"Cannot load Signal Rule Engine DSL module from {_DSL_MODULE_PATH}")
_DSL_MODULE = importlib.util.module_from_spec(_DSL_SPEC)
sys.modules[_DSL_SPEC.name] = _DSL_MODULE
_DSL_SPEC.loader.exec_module(_DSL_MODULE)

SignalRuleEngineDslError = _DSL_MODULE.SignalRuleEngineDslError
compile_signal_rule_engine_config = _DSL_MODULE.compile_signal_rule_engine_config


DEFAULT_FEATURES = {
    "symbol",
    "timestamp",
    "timeframe",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "hma",
    "rsi",
    "atr",
    "adx",
    "plusDi",
    "minusDi",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", help="Workflow JSON file or directory to scan.")
    args = parser.parse_args()
    records = []
    for payload in _iter_payloads([Path(item) for item in args.paths]):
        records.extend(_audit_payload(payload))
    print(json.dumps({"items": records, "total": len(records)}, indent=2, sort_keys=True))
    return 1 if any(item["blockingErrors"] for item in records) else 0


def _iter_payloads(paths: Iterable[Path]) -> Iterable[Mapping[str, Any]]:
    for path in paths:
        if path.is_dir():
            yield from _iter_payloads(sorted(path.glob("**/*.json")))
            continue
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, Mapping):
                    yield item
            continue
        if isinstance(payload, Mapping):
            yield payload


def _audit_payload(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    workflows = payload.get("workflowDefinitions")
    if isinstance(workflows, list):
        return [record for item in workflows if isinstance(item, Mapping) for record in _audit_workflow(item)]
    if isinstance(payload.get("workflow"), Mapping):
        return _audit_workflow(payload["workflow"])
    if "nodes" in payload:
        return _audit_workflow(payload)
    return []


def _audit_workflow(workflow: Mapping[str, Any]) -> list[dict[str, Any]]:
    workflow_id = str(workflow.get("workflowId") or workflow.get("workflow_id") or "")
    workflow_version = workflow.get("version") or workflow.get("versionNumber")
    features = _available_features(workflow)
    records = []
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return records
    for node in nodes:
        if not isinstance(node, Mapping) or node.get("type") != "decision.signal_rule_engine":
            continue
        config = node.get("config") if isinstance(node.get("config"), Mapping) else {}
        errors = []
        try:
            compile_signal_rule_engine_config(config, available_features=features, node_id=str(node.get("nodeId") or ""))
        except SignalRuleEngineDslError as exc:
            errors.append(
                {
                    "code": exc.code,
                    "nodeId": exc.node_id,
                    "ruleId": exc.rule_id,
                    "path": exc.path,
                    "message": str(exc),
                }
            )
        records.append(
            {
                "workflowId": workflow_id,
                "workflowVersion": workflow_version,
                "nodeId": node.get("nodeId"),
                "hasDsl": config.get("version") == "signal_rule_engine.dsl.v1",
                "strategyType": config.get("strategyType"),
                "blockingErrors": errors,
            }
        )
    return records


def _available_features(workflow: Mapping[str, Any]) -> set[str]:
    features = set(DEFAULT_FEATURES)
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return features
    for node in nodes:
        if not isinstance(node, Mapping) or node.get("type") != "feature.indicator_pack":
            continue
        config = node.get("config") if isinstance(node.get("config"), Mapping) else {}
        for list_key in ("features", "indicators"):
            declared = config.get(list_key)
            if not isinstance(declared, list):
                continue
            for item in declared:
                if not isinstance(item, Mapping):
                    continue
                for key in ("key", "name", "id"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        features.add(value.strip())
        derived = config.get("derivedFeatures")
        if isinstance(derived, Mapping):
            features.update(str(key).strip() for key in derived if str(key).strip())
    return features


if __name__ == "__main__":
    raise SystemExit(main())
