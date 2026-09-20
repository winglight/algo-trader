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
    assert "/app/adapters/packages/ccxt-crypto/src" in compose
    assert "/app/adapters/packages/alpaca-paper/src" in compose
    assert "/app/adapters/packages/ibkr-paper/src" in compose
    assert "/app/packages/broker-sdk/src:/app/src" in compose
    assert "broker_runner_crypto" not in backend_script
    assert "broker-runner-crypto-paper" not in watchdog
    assert not (ROOT / "config" / "broker_runner_crypto_paper.env.example").exists()


def test_ccxt_crypto_is_installed_from_its_isolated_wheelhouse() -> None:
    dockerfile = (ROOT / "docker" / "Dockerfile.broker_runner").read_text(
        encoding="utf-8"
    )

    assert "AS ccxt-crypto-wheel-builder" in dockerfile
    assert "ADAPTER_PIP_INDEX_URL=https://pypi.org/simple" in dockerfile
    assert "--wheel-dir /wheelhouse" in dockerfile
    assert "--no-index" in dockerfile
    assert "--find-links=/tmp/ccxt-crypto-wheelhouse" in dockerfile
    assert '"algo-trader-broker-adapter-ccxt-crypto==0.1.0"' in dockerfile
    assert "pip install --no-cache-dir ./packages/ccxt-crypto" not in dockerfile


def test_existing_runner_exposes_ccxt_as_an_optional_profile_without_feature_gates() -> None:
    config = (ROOT / "config" / "broker_runner_service.env.example").read_text(
        encoding="utf-8"
    )

    assert 'BROKER_RUNNER_ENABLED_ADAPTERS="sim,alpaca_paper,ccxt_crypto,ibkr_paper"' in config
    assert "BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true" in config
    assert 'BROKER_RUNNER_DEFAULT_ADAPTER_ID="sim"' in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_REQUEST_TIMEOUT_MS=30000" in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_PUBLIC_DATA_ENABLED" not in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_PRIVATE_READ_ENABLED" not in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_TRADING_ENABLED" not in config
    assert "BROKER_RUNNER_CCXT_CRYPTO_MARKET_ORDER_ENABLED" not in config


def test_broker_switch_gates_have_one_cross_service_source_of_truth() -> None:
    root_config = (ROOT / ".env.example").read_text(encoding="utf-8")
    service_examples = [
        ROOT / "config" / "orders_service.env.example",
        ROOT / "config" / "strategy_service.env.example",
        ROOT / "config" / "strategy_spec_service.env.example",
    ]

    assert "BROKER_ADAPTER_SWITCH_ENABLED=true" in root_config
    assert "BROKER_ADAPTER_SWITCH_GATE_ENABLED=true" in root_config
    assert "BROKER_ASSET_CAPABILITY_GATE_ENABLED=true" in root_config
    assert "VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true" in root_config
    for path in service_examples:
        assignments = {
            line.split("=", 1)[0]
            for line in path.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#") and "=" in line
        }
        assert "BROKER_ADAPTER_SWITCH_GATE_ENABLED" not in assignments
        assert "BROKER_ASSET_CAPABILITY_GATE_ENABLED" not in assignments


def test_env_generation_and_local_compose_include_the_original_runner() -> None:
    generator = (ROOT / "scripts" / "env" / "generate_broker_runner_env.py").read_text(
        encoding="utf-8"
    )
    all_generators = (ROOT / "scripts" / "env" / "generate_all_envs.sh").read_text(
        encoding="utf-8"
    )
    local_compose = (ROOT / "scripts" / "run" / "run_local_compose.sh").read_text(
        encoding="utf-8"
    )
    shared_generator = (ROOT / "scripts" / "env" / "_env_shared.py").read_text(
        encoding="utf-8"
    )

    assert "BrokerRunnerSettings.from_env(load_env_file(TEMPLATE_PATH))" in generator
    assert '"generate_broker_runner_env.py"' in all_generators
    assert '"generate_strategy_spec_service_env.py"' in all_generators
    assert 'ROOT_DIR.parent / "ati-shared-sdk" / "src"' in shared_generator
    assert "generate_broker_runner_env.py" in local_compose
    assert '"algo-trader-broker-runner" "/app/config/broker_runner_service.env"' in local_compose
    assert "sys.version_info >= (3, 11)" in local_compose
    assert "No host Python 3.11+ found" in local_compose
    assert "compose_cmd run --rm --no-deps --entrypoint python backend" in local_compose


def test_local_frontend_proxies_broker_runtime_to_backend() -> None:
    vite_config = (ROOT / "frontend" / "vite.config.ts").read_text(encoding="utf-8")

    assert "'/runtime': {" in vite_config
    assert "envDir: path.resolve(__dirname, '..')" in vite_config
    assert "loadEnv(mode, __dirname, 'VITE_DEV_PROXY_TARGET')" in vite_config
    assert "frontendEnv.VITE_DEV_PROXY_TARGET?.trim()" in vite_config
    assert "preview: {" in vite_config
    assert "proxy: frontendProxy" in vite_config


def test_profile_validation_always_checks_the_real_read_contract() -> None:
    assert _profile_private_reads_enabled({"capabilities": {}})
