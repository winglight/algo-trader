from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_selective_service_images_include_src_package_initializer_dependencies() -> None:
    for dockerfile_path in (PROJECT_ROOT / "docker").glob("Dockerfile*"):
        dockerfile = dockerfile_path.read_text(encoding="utf-8")
        if "COPY src/__init__.py ./src/__init__.py" not in dockerfile:
            continue

        assert "COPY src/ib_log_filter.py ./src/ib_log_filter.py" in dockerfile, (
            dockerfile_path.name
        )


def test_shared_sdk_pythonpath_is_available_to_build_time_env_generators() -> None:
    generators = {
        "Dockerfile.account": "generate_account_env.py",
        "Dockerfile.orders": "generate_orders_env.py",
        "Dockerfile.market_data": "generate_market_data_env.py",
        "Dockerfile.risk": "generate_risk_env.py",
        "Dockerfile.strategy": "generate_strategy_env.py",
        "Dockerfile.sim": "generate_sim_env.py",
    }

    for dockerfile_name, generator_name in generators.items():
        dockerfile = (PROJECT_ROOT / "docker" / dockerfile_name).read_text(encoding="utf-8")
        pythonpath_position = dockerfile.index(
            "ENV PYTHONPATH=/app/packages/ati-shared-sdk/src:/app/src"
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
