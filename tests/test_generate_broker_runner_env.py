from scripts.env import generate_broker_runner_env as generator


def test_broker_runner_admin_token_comes_from_shared_root_env(monkeypatch) -> None:
    original_load = generator.load_env_file

    def fake_load(path, *, keep_quotes=False):
        if path == generator.ROOT_DIR / ".env":
            return {"BROKER_RUNNER_ADMIN_TOKEN": '"shared-internal-token"'}
        return original_load(path, keep_quotes=keep_quotes)

    monkeypatch.setattr(generator, "load_env_file", fake_load)

    assert 'BROKER_RUNNER_ADMIN_TOKEN="shared-internal-token"' in generator._default_content()
