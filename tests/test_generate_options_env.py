from pathlib import Path

from scripts.env import _env_shared, generate_options_env as generator


def test_options_generator_uses_shared_credentials_and_preserves_pairing(tmp_path, monkeypatch):
    template = Path(__file__).resolve().parents[1] / "config/options_service.env.example"
    (tmp_path / "config").mkdir()
    (tmp_path / "config/options_service.env.example").write_text(template.read_text())
    (tmp_path / ".env").write_text('JWT_SECRET=local-test-only\nATI_OPTIONS_SERVICE_TOKENS=\'{"options":"' + "x" * 48 + '"}\'\nATI_OPTIONS_NEW_ENTRY_ENABLED=false\nATI_OPTIONS_IMPORT_FEED=INDICATIVE\n')
    monkeypatch.setattr(generator, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(_env_shared, "ROOT_DIR", tmp_path)
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("ATI_OPTIONS_SERVICE_TOKENS", raising=False)
    monkeypatch.delenv("ATI_OPTIONS_NEW_ENTRY_ENABLED", raising=False)
    monkeypatch.delenv("ATI_OPTIONS_IMPORT_FEED", raising=False)
    output = tmp_path / "config/options_service.env"
    output.write_text("ATI_OPTIONS_EXCHANGE_SUBJECT=paired-test-subject\n")
    generator.generate_options_env(output, overwrite=True)
    values = _env_shared.load_env_file(output, keep_quotes=False)
    assert values["JWT_SECRET"] == "local-test-only"
    assert values["ATI_OPTIONS_SERVICE_TOKENS"] == '{"options":"' + "x" * 48 + '"}'
    assert values["ATI_OPTIONS_NEW_ENTRY_ENABLED"] == "false"
    assert values["ATI_OPTIONS_IMPORT_FEED"] == "INDICATIVE"
    assert values["ATI_OPTIONS_EXCHANGE_SUBJECT"] == "paired-test-subject"
    assert output.stat().st_mode & 0o777 == 0o600
