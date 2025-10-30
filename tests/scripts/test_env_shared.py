"""Tests for helper functions shared by environment generation scripts."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Mapping

import pytest

from scripts import _env_shared


@pytest.fixture()
def tmp_env_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the shared helpers to a temporary directory for the test."""

    monkeypatch.delenv("MARIADB_URL", raising=False)
    monkeypatch.delenv("SERVICE_REGISTRY_URL", raising=False)
    monkeypatch.delenv("SERVICE_REGISTRY_SHARED_SETTINGS_NAME", raising=False)
    monkeypatch.delenv("SERVICE_REGISTRY_SHARED_SETTINGS_KEY", raising=False)
    monkeypatch.delenv("SERVICE_REGISTRY_SHARED_SETTINGS_TIMEOUT", raising=False)
    monkeypatch.setattr(_env_shared, "ROOT_DIR", tmp_path)
    example_file = tmp_path / ".env.example"
    example_file.write_text(
        "MARIADB_URL=mariadb://template_user:template@db.example.com:3306/template\n",
        encoding="utf-8",
    )
    return tmp_path


def test_load_shared_env_values_reads_bom_prefixed_keys(tmp_env_root: Path) -> None:
    """Ensure `.env` files saved with a UTF-8 BOM are parsed correctly."""

    env_file = tmp_env_root / ".env"
    env_file.write_text(
        "\ufeffMARIADB_URL=mariadb://custom_user:secret@db.example.com:3306/prod\n",
        encoding="utf-8",
    )

    values = _env_shared.load_shared_env_values()

    assert (
        values["MARIADB_URL"]
        == "mariadb://custom_user:secret@db.example.com:3306/prod"
    )


def test_load_shared_env_values_falls_back_to_example(tmp_env_root: Path) -> None:
    """Values default to the `.env.example` template when `.env` is absent."""

    values = _env_shared.load_shared_env_values(("MARIADB_URL",))

    assert (
        values["MARIADB_URL"]
        == "mariadb://template_user:template@db.example.com:3306/template"
    )


def test_load_shared_env_values_preserves_wrapping_quotes(tmp_env_root: Path) -> None:
    """The helper should keep quotes when requested so URLs stay intact."""

    env_file = tmp_env_root / ".env"
    env_file.write_text(
        'MARIADB_URL="mariadb://user:pass@db:3306/app?ssl=true&charset=utf8mb4"\n',
        encoding="utf-8",
    )

    values = _env_shared.load_shared_env_values(keep_quotes=True)

    assert (
        values["MARIADB_URL"]
        == '"mariadb://user:pass@db:3306/app?ssl=true&charset=utf8mb4"'
    )


@pytest.mark.parametrize(
    "line, expected",
    [
        (
            'MARIADB_URL="mariadb://user:pass@db:3306/app"  # production\n',
            "mariadb://user:pass@db:3306/app",
        ),
        (
            "MARIADB_URL=mariadb://user:pa#ss@db:3306/app\n",
            "mariadb://user:pa#ss@db:3306/app",
        ),
        (
            'MARIADB_URL="mariadb://user:pass@db:3306/app#frag"  # prod\n',
            "mariadb://user:pass@db:3306/app#frag",
        ),
    ],
)
def test_load_shared_env_values_strips_inline_comments(
    tmp_env_root: Path, line: str, expected: str
) -> None:
    """Inline comments should be removed without clobbering literal hashes."""

    env_file = tmp_env_root / ".env"
    env_file.write_text(line, encoding="utf-8")

    values = _env_shared.load_shared_env_values()

    assert values["MARIADB_URL"] == expected


def test_load_shared_env_values_can_prefer_file_over_environ(
    tmp_env_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When requested the helper should favour `.env` values over `os.environ`."""

    env_file = tmp_env_root / ".env"
    env_file.write_text(
        'MARIADB_URL="mariadb://file_user:secret@db.example.com:3306/prod"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "MARIADB_URL", "mariadb://env_user:secret@db.example.com:3306/prod"
    )

    values = _env_shared.load_shared_env_values(
        ("MARIADB_URL",), keep_quotes=True, prefer_env=False
    )

    assert (
        values["MARIADB_URL"]
        == '"mariadb://file_user:secret@db.example.com:3306/prod"'
    )


def test_load_shared_env_values_still_falls_back_to_environ(
    tmp_env_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Environment variables remain a fallback when `.env` lacks the key."""

    example_path = tmp_env_root / ".env.example"
    example_path.unlink()
    monkeypatch.setenv(
        "MARIADB_URL", "mariadb://env_user:secret@db.example.com:3306/prod"
    )

    values = _env_shared.load_shared_env_values(
        ("MARIADB_URL",), keep_quotes=True, prefer_env=False
    )

    assert values["MARIADB_URL"] == "mariadb://env_user:secret@db.example.com:3306/prod"


def test_load_shared_env_values_prefers_registry_over_env_file(
    tmp_env_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registry metadata should override `.env` values when available."""

    env_file = tmp_env_root / ".env"
    env_file.write_text("LOG_DIR=env_logs\n", encoding="utf-8")

    class DummyResolver:
        def resolve(
            self, keys: Iterable[str], *, keep_quotes: bool = False
        ) -> dict[str, str]:
            return {key: "registry_logs" for key in keys}

    def factory(
        env_values: Mapping[str, str], example_values: Mapping[str, str]
    ) -> DummyResolver:
        return DummyResolver()

    monkeypatch.setattr(_env_shared, "_SHARED_REGISTRY_RESOLVER_FACTORY", factory)

    values = _env_shared.load_shared_env_values(("LOG_DIR",))

    assert values["LOG_DIR"] == "registry_logs"


def test_load_shared_env_values_falls_back_when_registry_unavailable(
    tmp_env_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When registry resolution fails the helper should use local defaults."""

    env_file = tmp_env_root / ".env"
    env_file.write_text("LOG_DIR=env_logs\n", encoding="utf-8")

    class FailingResolver:
        def resolve(
            self, keys: Iterable[str], *, keep_quotes: bool = False
        ) -> dict[str, str]:
            raise _env_shared.RegistryResolutionError("boom")

    def factory(
        env_values: Mapping[str, str], example_values: Mapping[str, str]
    ) -> FailingResolver:
        return FailingResolver()

    monkeypatch.setattr(_env_shared, "_SHARED_REGISTRY_RESOLVER_FACTORY", factory)

    values = _env_shared.load_shared_env_values(("LOG_DIR",))

    assert values["LOG_DIR"] == "env_logs"


def test_apply_root_env_overrides_preserves_single_quotes(tmp_env_root: Path) -> None:
    """Root overrides should not duplicate wrapping quotes in rendered output."""

    env_file = tmp_env_root / ".env"
    env_file.write_text(
        "\n".join(
            (
                'REDIS_URL="redis://cache.internal:6379/0"',
                'MARIADB_URL="mariadb://user:secret@mariadb.internal:3306/app"',
                'IB_GATEWAY_URL="ib://gateway.internal:4001"',
            )
        )
        + "\n",
        encoding="utf-8",
    )

    template_path = tmp_env_root / "service.env"
    template_path.write_text(
        "\n".join(
            (
                "REDIS_URL='redis://template:6379/0'",
                "MARIADB_URL='mariadb://template_user:template@db:3306/template'",
                "IB_GATEWAY_URL='ib://template'",
            )
        )
        + "\n",
        encoding="utf-8",
    )

    target = {
        "REDIS_URL": "'redis://template:6379/0'",
        "MARIADB_URL": "'mariadb://template_user:template@db:3306/template'",
        "IB_GATEWAY_URL": "'ib://template'",
    }

    _env_shared.apply_root_env_overrides(target)

    rendered = _env_shared.render_env_template(template_path, target)

    rendered_lines = {
        key: value
        for key, value in (line.split("=", 1) for line in rendered.strip().splitlines())
    }

    for key, expected_inner in {
        "REDIS_URL": "redis://cache.internal:6379/0",
        "MARIADB_URL": "mariadb://user:secret@mariadb.internal:3306/app",
        "IB_GATEWAY_URL": "ib://gateway.internal:4001",
    }.items():
        value = rendered_lines[key]
        assert value.startswith("'") and value.endswith("'")
        assert value.count("'") == 2
        assert value.strip("'") == expected_inner
        assert '"' not in value
