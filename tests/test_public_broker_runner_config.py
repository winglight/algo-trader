from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_public_strategy_spec_uses_container_broker_runner_url() -> None:
    config = (
        PROJECT_ROOT / "public" / "config" / "strategy_spec_service.env.example"
    ).read_text(encoding="utf-8")

    assert (
        'BROKER_RUNNER_SERVICE_URL="http://broker-runner-service:8115"'
        in config
    )
    assert 'BROKER_RUNNER_SERVICE_URL="http://127.0.0.1:8115"' not in config


def test_public_sync_rewrites_broker_runner_localhost_urls() -> None:
    script = (
        PROJECT_ROOT / "scripts" / "deploy" / "update_public_files.sh"
    ).read_text(encoding="utf-8")

    assert (
        "s|localhost:8115|broker-runner-service:8115|g"
        in script
    )
    assert (
        "s|127.0.0.1:8115|broker-runner-service:8115|g"
        in script
    )
