import json
import shutil
import subprocess

import pytest
from dotenv import dotenv_values

from scripts.env._env_shared import format_env_value, load_env_file, render_env_template


@pytest.mark.parametrize("secret", [
    "random$W3jc$DBzBCE1KTJc85J",
    "$2b$12$bcrypt-hash",
    "${UNSET_ENV_TEST_SECRET}-$$-literal",
    "dollar$with'quote\\and space #hash",
])
def test_literal_secret_survives_render_regeneration_and_compose(tmp_path, secret):
    template = tmp_path / "sample.example"
    template.write_text('BROKER_RUNNER_ADMIN_TOKEN=""\n')
    output = tmp_path / ".env"
    output.write_text(render_env_template(template, {"BROKER_RUNNER_ADMIN_TOKEN": secret}))
    assert dotenv_values(output, interpolate=False)["BROKER_RUNNER_ADMIN_TOKEN"] == secret
    assert load_env_file(output)["BROKER_RUNNER_ADMIN_TOKEN"] == secret
    first = output.read_text()
    output.write_text(render_env_template(template, load_env_file(output, keep_quotes=True)))
    assert output.read_text() == first
    if shutil.which("docker"):
        compose = tmp_path / "compose.yml"
        compose.write_text('services:\n  probe:\n    image: busybox\n    environment:\n      VALUE: ${BROKER_RUNNER_ADMIN_TOKEN}\n')
        result = subprocess.run(
            ["docker", "compose", "--env-file", str(output), "-f", str(compose), "config", "--format", "json"],
            capture_output=True, text=True, check=True,
        )
        assert result.stderr == ""
        # `compose config` escapes dollars again so its output can be reused as
        # a Compose document; the container receives each literal dollar once.
        rendered = json.loads(result.stdout)["services"]["probe"]["environment"]["VALUE"]
        assert rendered.replace("$$", "$") == secret


def test_computed_secret_overrides_template_double_quotes():
    assert format_env_value("literal$TOKEN", quote='"') == "'literal$TOKEN'"
