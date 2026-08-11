from __future__ import annotations

import ast
from pathlib import Path


def test_phase2_consumer_has_no_broker_vendor_imports() -> None:
    path = Path(__file__).with_name("verify_phase2_runner_consumer.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imports.update(
        str(node.module or "")
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    )

    forbidden = ("ib_async", "ib_insync", "src.ib", "algo_trader_broker_adapter")
    assert not any(name.startswith(forbidden) for name in imports)
