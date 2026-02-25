from scripts.env import _env_shared


def test_apply_root_env_overrides_skips_ib_client_id(monkeypatch) -> None:
    target = {"IB_CLIENT_ID": "10", "LOG_LEVEL": "INFO"}

    monkeypatch.setattr(
        _env_shared,
        "_load_env_file",
        lambda *_args, **_kwargs: {"IB_CLIENT_ID": "99", "LOG_LEVEL": "DEBUG"},
    )
    monkeypatch.setattr(
        _env_shared,
        "_value_from_environ",
        lambda key: {"IB_CLIENT_ID": "88"}.get(key),
    )

    _env_shared.apply_root_env_overrides(target)

    assert target["IB_CLIENT_ID"] == "10"
    assert target["LOG_LEVEL"] == "DEBUG"
