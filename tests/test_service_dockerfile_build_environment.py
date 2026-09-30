import os
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_account_config_import_does_not_load_account_application() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from src.account import AccountServiceSettings; "
                "assert AccountServiceSettings; "
                "assert 'src.account.application' not in sys.modules"
            ),
        ],
        cwd=PROJECT_ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                (
                    str(PROJECT_ROOT / "packages/ati-shared-sdk/src"),
                    str(PROJECT_ROOT / "packages/broker-sdk/src"),
                    str(PROJECT_ROOT),
                )
            ),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_account_watchlist_does_not_package_strategy_source() -> None:
    dockerfile = (PROJECT_ROOT / "docker/Dockerfile.account").read_text(encoding="utf-8")
    assert "COPY src/strategy ./src/strategy" not in dockerfile
    for source_path in (
        PROJECT_ROOT / "src/account/application.py",
        PROJECT_ROOT / "src/account/routes/account.py",
    ):
        assert "src.strategy" not in source_path.read_text(encoding="utf-8")


def test_legacy_watchlist_gateway_paths_use_account_handlers() -> None:
    from src.server.routes.account import router

    endpoints = {route.path: route.endpoint for route in router.routes}
    for suffix in (
        "",
        "/groups",
        "/groups/reorder",
        "/groups/{group_id:int}/items",
        "/groups/{group_id:int}",
        "/items/{item_id:int}",
        "/items/move",
    ):
        assert endpoints[f"/strategies/watchlist{suffix}"] is endpoints[f"/account/watchlist{suffix}"]


def test_images_with_current_shared_sdk_also_use_current_broker_sdk() -> None:
    dockerfile_names = (
        "Dockerfile",
        "Dockerfile.account",
        "Dockerfile.ai-model-ops",
        "Dockerfile.audit-service",
        "Dockerfile.market_data",
        "Dockerfile.news-service",
        "Dockerfile.orders",
        "Dockerfile.risk",
        "Dockerfile.strategy",
        "Dockerfile.strategy-spec-service",
    )

    for dockerfile_name in dockerfile_names:
        dockerfile = (PROJECT_ROOT / "docker" / dockerfile_name).read_text(
            encoding="utf-8"
        )
        assert "COPY packages/broker-sdk ./packages/broker-sdk" in dockerfile, (
            dockerfile_name
        )
        assert "/app/packages/broker-sdk/src" in dockerfile, dockerfile_name


def test_selective_service_images_include_src_package_initializer_dependencies() -> None:
    for dockerfile_path in (PROJECT_ROOT / "docker").glob("Dockerfile*"):
        dockerfile = dockerfile_path.read_text(encoding="utf-8")
        if "COPY src/__init__.py ./src/__init__.py" not in dockerfile:
            continue

        assert "COPY src/ib_log_filter.py ./src/ib_log_filter.py" in dockerfile, (
            dockerfile_path.name
        )


def test_backend_image_includes_indicator_library_imported_by_application() -> None:
    dockerfile = (PROJECT_ROOT / "docker/Dockerfile").read_text(encoding="utf-8")

    assert "COPY src/indicator_library ./src/indicator_library" in dockerfile


def test_images_importing_strategy_spec_llm_gateway_package_the_module() -> None:
    importers = {
        "Dockerfile.strategy": PROJECT_ROOT / "src/strategy_service/application.py",
        "Dockerfile.news-service": PROJECT_ROOT / "src/news_service/dependencies.py",
    }

    for dockerfile_name, importer_path in importers.items():
        assert (
            "from src.strategy_spec_llm_gateway import StrategySpecLlmGateway"
            in importer_path.read_text(encoding="utf-8")
        ), importer_path
        dockerfile = (PROJECT_ROOT / "docker" / dockerfile_name).read_text(
            encoding="utf-8"
        )
        assert (
            "COPY src/strategy_spec_llm_gateway.py ./src/strategy_spec_llm_gateway.py"
            in dockerfile
        ), dockerfile_name


def test_shared_sdk_pythonpath_is_available_to_build_time_env_generators() -> None:
    generators = {
        "Dockerfile.account": "generate_account_env.py",
        "Dockerfile.orders": "generate_orders_env.py",
        "Dockerfile.market_data": "generate_market_data_env.py",
        "Dockerfile.risk": "generate_risk_env.py",
        "Dockerfile.strategy": "generate_strategy_env.py",
    }

    for dockerfile_name, generator_name in generators.items():
        dockerfile = (PROJECT_ROOT / "docker" / dockerfile_name).read_text(encoding="utf-8")
        pythonpath_position = dockerfile.index(
            "ENV PYTHONPATH=/app/packages/ati-shared-sdk/src:"
            "/app/packages/broker-sdk/src:/app/src"
        )
        generator_position = dockerfile.index(f"RUN python ./scripts/env/{generator_name}")

        assert pythonpath_position < generator_position, dockerfile_name


def test_local_watchdog_does_not_package_cloud_studio_maintenance_job() -> None:
    paths = (
        PROJECT_ROOT / "docker/Dockerfile",
        PROJECT_ROOT / "config/service_watchdog.env.example",
    )

    for path in paths:
        assert "purge_old_studio_runs" not in path.read_text(encoding="utf-8")
