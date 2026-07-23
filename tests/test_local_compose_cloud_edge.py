from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
LOCAL_COMPOSE_PATH = ROOT / "docker/docker-compose.yml"
CADDYFILE_PATH = ROOT / "docker/Caddyfile.local-cloud"

LOCAL_CLOUD_HOSTS = {
    "ati.broyustudio.com:172.21.0.20",
    "ati-studio.broyustudio.com:172.21.0.20",
}
LOCAL_RUNTIME_SERVICES = {
    "backend",
    "broker-runner-service",
    "account-service",
    "orders-service",
    "market-data-service",
    "risk-service",
    "simulation-service",
    "strategy-service",
    "audit-service",
    "strategy-spec-service",
    "frontend",
    "service-watchdog",
}
PYTHON_RUNTIME_SERVICES = LOCAL_RUNTIME_SERVICES - {"frontend"}


def _local_compose() -> dict:
    return yaml.safe_load(LOCAL_COMPOSE_PATH.read_text(encoding="utf-8"))


def test_source_mounted_runtime_resolves_cloud_domains_to_local_caddy_only() -> None:
    compose = _local_compose()
    services = compose["services"]

    assert set(services) == LOCAL_RUNTIME_SERVICES | {"caddy"}
    for service_name in LOCAL_RUNTIME_SERVICES:
        assert set(services[service_name]["extra_hosts"]) == LOCAL_CLOUD_HOSTS

    caddy = services["caddy"]
    assert caddy["ports"] == ["443:443"]
    assert caddy["networks"]["default"]["ipv4_address"] == "172.21.0.20"
    assert "./Caddyfile.local-cloud:/etc/caddy/Caddyfile:ro" in caddy["volumes"]
    assert "../cloud/certs:/etc/caddy/certs:ro" in caddy["volumes"]


def test_local_python_services_keep_public_ca_trust_when_using_origin_tls() -> None:
    services = _local_compose()["services"]

    for service_name in PYTHON_RUNTIME_SERVICES:
        command = services[service_name]["command"]
        assert command[:2] == [
            "/bin/sh",
            "/app/docker/run_with_local_cloud_tls.sh",
        ]

    tls_wrapper = (ROOT / "docker/run_with_local_cloud_tls.sh").read_text(
        encoding="utf-8"
    )
    assert "certifi.where()" in tls_wrapper
    assert "cloudflare-origin-rsa-root.pem" in tls_wrapper
    assert 'export SSL_CERT_FILE="$local_ca_bundle"' in tls_wrapper


def test_local_caddy_reuses_vps_tls_and_fixed_cloud_hosts() -> None:
    caddyfile = CADDYFILE_PATH.read_text(encoding="utf-8")

    assert "ati.broyustudio.com {" in caddyfile
    assert "ati-studio.broyustudio.com {" in caddyfile
    assert "tls /etc/caddy/certs/cloudflare-origin.pem" in caddyfile
    assert "reverse_proxy cloud-frontend:5273" in caddyfile
    assert "reverse_proxy cloud-frontend-studio:80" in caddyfile
