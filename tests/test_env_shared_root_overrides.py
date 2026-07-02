from scripts.env import _env_shared


def test_apply_root_env_overrides_applies_root_and_process_values(monkeypatch) -> None:
    target = {"BROKER_RUNNER_IB_CLIENT_ID": "10", "LOG_LEVEL": "INFO"}

    monkeypatch.setattr(
        _env_shared,
        "_load_env_file",
        lambda *_args, **_kwargs: {
            "BROKER_RUNNER_IB_CLIENT_ID": "99",
            "LOG_LEVEL": "DEBUG",
        },
    )
    monkeypatch.setattr(
        _env_shared,
        "_value_from_environ",
        lambda key: {"BROKER_RUNNER_IB_CLIENT_ID": "88"}.get(key),
    )

    _env_shared.apply_root_env_overrides(target)

    assert target["BROKER_RUNNER_IB_CLIENT_ID"] == "88"
    assert target["LOG_LEVEL"] == "DEBUG"


def test_apply_root_env_overrides_maps_ib_gateway_host_in_docker(monkeypatch) -> None:
    target = {"IB_GATEWAY_HOST": "127.0.0.1"}

    monkeypatch.setattr(
        _env_shared,
        "_load_env_file",
        lambda *_args, **_kwargs: {"IB_GATEWAY_HOST": "127.0.0.1"},
    )
    monkeypatch.setattr(_env_shared, "_value_from_environ", lambda _key: None)
    monkeypatch.setattr(_env_shared, "_is_docker_runtime", lambda: True)

    _env_shared.apply_root_env_overrides(target)

    assert target["IB_GATEWAY_HOST"] == "ib-gateway"


def test_load_shared_env_values_maps_ib_gateway_host_in_docker(monkeypatch) -> None:
    monkeypatch.setattr(
        _env_shared,
        "_load_env_file",
        lambda *_args, **_kwargs: {"IB_GATEWAY_HOST": "localhost"},
    )
    monkeypatch.setattr(_env_shared, "_value_from_environ", lambda _key: None)
    monkeypatch.setattr(_env_shared, "_is_docker_runtime", lambda: True)
    monkeypatch.setattr(_env_shared, "_resolve_registry_shared_env", lambda *args, **kwargs: {})

    resolved = _env_shared.load_shared_env_values(("IB_GATEWAY_HOST",), keep_quotes=True)

    assert resolved["IB_GATEWAY_HOST"] == "ib-gateway"
