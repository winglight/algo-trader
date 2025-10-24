import textwrap

import src.optimizer_service.config as optimizer_config


def test_load_optimizer_settings_env_overrides() -> None:
    defaults = optimizer_config.OptimizerServiceSettings()
    env = {
        "OPTIMIZER_VECTOR_BATCH_TARGET_MEMORY_MB": "-5",
        "OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS": "64",
        "OPTIMIZER_TOPK_SUMMARY_LIMIT": "128",
        "OPTIMIZER_CHUNK_MAX_COMBINATIONS": "50",
        "OPTIMIZER_EXECUTION_BACKEND": " Thread ",
        "OPTIMIZER_EXECUTION_MAX_WORKERS": "-2",
        "OPTIMIZER_EXECUTION_SCHEDULER": "  tcp://127.0.0.1:8786  ",
        "OPTIMIZER_ENABLE_GPU": "true",
        "OPTIMIZER_MARKET_DATA_ROOT": "custom/data",
        "OPTIMIZER_MARKET_DATA_DOM_SUBDIR": "depth",
        "OPTIMIZER_MARKET_DATA_MIN_POINTS": "7",
    }

    settings = optimizer_config.load_optimizer_service_settings(env)

    assert settings.vector_batch_target_memory_mb == defaults.vector_batch_target_memory_mb
    assert settings.vector_batch_max_combinations == 64
    assert settings.topk_summary_limit == 50
    assert settings.execution_backend == "thread"
    assert settings.execution_max_workers == defaults.execution_max_workers
    assert settings.execution_scheduler == "tcp://127.0.0.1:8786"
    assert settings.enable_gpu is True
    assert settings.market_data_root == "custom/data"
    assert settings.market_data_dom_subdirectory == "depth"
    assert settings.market_data_min_points == 7


def test_load_optimizer_settings_defaults_include_market_data_fields() -> None:
    defaults = optimizer_config.OptimizerServiceSettings()

    settings = optimizer_config.load_optimizer_service_settings({})

    assert settings.market_data_root == defaults.market_data_root
    assert settings.market_data_dom_subdirectory == defaults.market_data_dom_subdirectory
    assert settings.market_data_min_points == defaults.market_data_min_points


def test_load_optimizer_settings_reads_dotenv(tmp_path, monkeypatch):
    dotenv_path = tmp_path / "optimizer.env"
    dotenv_path.write_text(
        textwrap.dedent(
            """
            OPTIMIZER_EXECUTION_BACKEND=dask
            OPTIMIZER_ENABLE_GPU=1
            """
        ).strip()
    )

    monkeypatch.setattr(
        optimizer_config,
        "_DOTENV_CANDIDATES",
        (dotenv_path,),
        raising=False,
    )
    monkeypatch.delenv("OPTIMIZER_EXECUTION_BACKEND", raising=False)
    monkeypatch.delenv("OPTIMIZER_ENABLE_GPU", raising=False)

    settings = optimizer_config.load_optimizer_service_settings({})

    assert settings.execution_backend == "dask"
    assert settings.enable_gpu is True
