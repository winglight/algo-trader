from __future__ import annotations

from pathlib import Path


def test_public_nginx_proxies_spec_api_routes() -> None:
    config = Path("docker/nginx.conf").read_text(encoding="utf-8")

    assert "specs" in config
    assert "spec" in config
    assert "proxy_pass $backend_origin$request_uri;" in config


def test_public_nginx_proxies_broker_runtime_control_plane() -> None:
    config = Path("docker/nginx.conf").read_text(encoding="utf-8")

    assert "|runtime)(/|$)" in config
    assert "proxy_pass $backend_origin$request_uri;" in config


def test_public_nginx_proxies_screeners_api_routes() -> None:
    config = Path("docker/nginx.conf").read_text(encoding="utf-8")

    assert "|screeners|" in config
    assert "proxy_pass $backend_origin$request_uri;" in config


def test_public_nginx_reresolves_backend_after_container_recreation() -> None:
    config = Path("docker/nginx.conf").read_text(encoding="utf-8")

    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in config
    assert "set $backend_origin http://backend:8000;" in config
    assert "rewrite ^/api/(.*)$ /$1 break;" in config
    assert "proxy_pass http://backend:8000" not in config


def test_public_frontend_build_aligns_auth_and_enables_selector() -> None:
    dockerfile = Path("docker/Dockerfile.frontend").read_text(encoding="utf-8")
    build_script = Path("scripts/deploy/build_and_push_public_images.sh").read_text(
        encoding="utf-8"
    )

    assert "ARG VITE_ALLOW_ANONYMOUS_ACCESS=false" in dockerfile
    assert "ENV VITE_ALLOW_ANONYMOUS_ACCESS=${VITE_ALLOW_ANONYMOUS_ACCESS}" in dockerfile
    assert '--build-arg "VITE_ALLOW_ANONYMOUS_ACCESS=false"' in build_script
    assert '--build-arg "VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true"' in build_script


def test_public_frontend_build_runs_natively_with_progress_heartbeat() -> None:
    dockerfile = Path("docker/Dockerfile.frontend").read_text(encoding="utf-8")

    assert "FROM --platform=$BUILDPLATFORM node:20-alpine AS build" in dockerfile
    assert "[frontend-build] still running" in dockerfile
    assert "sleep 30" in dockerfile
    assert 'exit "$build_rc"' in dockerfile


def test_common_broker_contracts_do_not_import_src_ib() -> None:
    source = Path("packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/contracts.py").read_text(encoding="utf-8")

    assert "src.ib" not in source
