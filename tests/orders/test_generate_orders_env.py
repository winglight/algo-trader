from __future__ import annotations

from pathlib import Path

import pytest

from scripts.generate_orders_env import generate_orders_env


def test_generate_orders_env_writes_expected_template(tmp_path: Path) -> None:
    output = tmp_path / "orders.env"
    path = generate_orders_env(output)

    assert path == output
    content = output.read_text(encoding="utf-8")
    assert "# Orders service environment configuration" in content
    assert "ORDERS_APP_NAME=" in content
    assert "IB_GATEWAY_HOST=" in content
    assert content.endswith("\n")


def test_generate_orders_env_requires_explicit_overwrite(tmp_path: Path) -> None:
    output = tmp_path / "orders.env"
    output.write_text("existing", encoding="utf-8")

    with pytest.raises(SystemExit):
        generate_orders_env(output)

    path = generate_orders_env(output, overwrite=True)
    assert path == output
    assert "Orders service environment configuration" in output.read_text(encoding="utf-8")
