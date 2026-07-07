from __future__ import annotations

from pathlib import Path


def test_public_nginx_proxies_spec_api_routes() -> None:
    config = Path("docker/nginx.conf").read_text(encoding="utf-8")

    assert "specs" in config
    assert "spec" in config
    assert "proxy_pass http://backend:8000$request_uri;" in config


def test_common_broker_contracts_do_not_import_src_ib() -> None:
    source = Path("src/common/broker/contracts.py").read_text(encoding="utf-8")

    assert "src.ib" not in source
