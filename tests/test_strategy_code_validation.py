from __future__ import annotations

import ast
import sys
from pathlib import Path

from src.strategy.code_validation import (
    publish_validated_strategy_source,
    validate_strategy_file,
)
from src.strategy.discovery import discover_strategy_templates


VALID_STRATEGY = """
from src.strategy.base import BaseStrategy

class ValidStrategy(BaseStrategy):
    strategy_type = "valid-test"
"""


def test_validation_rejects_syntax_import_and_constructor_failures(tmp_path: Path) -> None:
    cases = {
        "syntax.py": "def broken(:\n",
        "import_error.py": "raise RuntimeError('import exploded')\n",
        "constructor.py": """
from src.strategy.base import BaseStrategy
class BrokenStrategy(BaseStrategy):
    strategy_type = "broken-test"
    def __init__(self, *args, **kwargs):
        raise RuntimeError("constructor exploded")
""",
    }
    for filename, source in cases.items():
        path = tmp_path / filename
        path.write_text(source, encoding="utf-8")
        result = validate_strategy_file(path, f"validation_cases.{path.stem}")
        assert result.valid is False
        assert result.error_code


def test_validation_times_out_hanging_module(tmp_path: Path) -> None:
    path = tmp_path / "hang.py"
    path.write_text("while True:\n    pass\n", encoding="utf-8")

    result = validate_strategy_file(
        path,
        "validation_cases.hang",
        timeout_seconds=0.2,
    )

    assert result.valid is False
    assert result.error_code == "probe_timeout"


def test_discovery_registers_valid_template_and_skips_broken_file(
    tmp_path: Path, monkeypatch
) -> None:
    package = tmp_path / "external_strategies"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "valid.py").write_text(VALID_STRATEGY, encoding="utf-8")
    (package / "broken.py").write_text("raise RuntimeError('bad module')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    templates = discover_strategy_templates("external_strategies")

    assert [(item.__name__, item.strategy_type) for item in templates] == [
        ("ValidStrategy", "valid-test")
    ]
    for name in tuple(sys.modules):
        if name == "external_strategies" or name.startswith("external_strategies."):
            sys.modules.pop(name, None)


def test_uploaded_source_is_published_only_after_shared_validation(tmp_path: Path) -> None:
    target = tmp_path / "uploaded.py"
    target.write_text(VALID_STRATEGY, encoding="utf-8")

    rejected = publish_validated_strategy_source(
        "def invalid(:\n",
        target,
        "uploaded_strategies.uploaded",
    )
    assert rejected.valid is False
    assert target.read_text(encoding="utf-8") == VALID_STRATEGY

    replacement = VALID_STRATEGY.replace("valid-test", "replacement-test")
    accepted = publish_validated_strategy_source(
        replacement,
        target,
        "uploaded_strategies.uploaded",
    )
    assert accepted.valid is True
    assert target.read_text(encoding="utf-8") == replacement


def test_backend_startup_modules_do_not_eagerly_import_mounted_strategies() -> None:
    repository_root = Path(__file__).resolve().parents[1]
    startup_modules = (
        repository_root / "src" / "strategy" / "routes.py",
        repository_root / "src" / "strategy" / "resources.py",
        repository_root / "src" / "strategy" / "discovery.py",
        repository_root / "src" / "server" / "strategy_files.py",
    )
    violations: list[str] = []
    for path in startup_modules:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                "src.strategies"
            ):
                violations.append(f"{path.name}:{node.lineno}")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("src.strategies"):
                        violations.append(f"{path.name}:{node.lineno}")
    assert violations == []
