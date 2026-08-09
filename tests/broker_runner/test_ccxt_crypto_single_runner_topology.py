from pathlib import Path

from src.broker_runner.application import _profile_private_reads_enabled


ROOT = Path(__file__).resolve().parents[2]


def test_ccxt_crypto_reuses_the_existing_broker_runner_topology() -> None:
    compose = (ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    backend_script = (ROOT / "scripts" / "run" / "backend.sh").read_text(
        encoding="utf-8"
    )
    watchdog = (ROOT / "config" / "service_watchdog.env.example").read_text(
        encoding="utf-8"
    )

    assert "  broker-runner-service:" in compose
    assert "broker-runner-crypto-paper" not in compose
    assert "broker_runner_crypto" not in backend_script
    assert "broker-runner-crypto-paper" not in watchdog
    assert not (ROOT / "config" / "broker_runner_crypto_paper.env.example").exists()


def test_existing_runner_exposes_ccxt_as_an_inactive_optional_profile() -> None:
    config = (ROOT / "config" / "broker_runner_service.env.example").read_text(
        encoding="utf-8"
    )

    assert 'BROKER_RUNNER_ENABLED_ADAPTERS="sim,ccxt_crypto"' in config
    assert 'BROKER_RUNNER_DEFAULT_ADAPTER_ID="sim"' in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_PUBLIC_DATA_ENABLED=false" in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_PRIVATE_READ_ENABLED=false" in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_TRADING_ENABLED=false" in config


def test_profile_validation_skips_private_probe_only_when_explicitly_disabled() -> None:
    assert not _profile_private_reads_enabled(
        {"capabilities": {"native": {"privateReadEnabled": False}}}
    )
    assert _profile_private_reads_enabled(
        {"capabilities": {"native": {"privateReadEnabled": True}}}
    )
    assert _profile_private_reads_enabled({"capabilities": {}})
