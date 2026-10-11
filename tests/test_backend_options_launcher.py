"""Options uses the existing launcher without joining default stock services."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("command", ["options", "options-service"])
def test_options_foreground_uses_factory_and_dedicated_environment(tmp_path, command):
    script = tmp_path / "scripts/run/backend.sh"
    script.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/run/backend.sh", script)
    base = tmp_path / "base.env"
    base.write_text("JWT_SECRET=base-test-value\n")
    dedicated = tmp_path / "options.env"
    dedicated.write_text("JWT_SECRET=options-test-value\nOPTIONS_SERVICE_ADVERTISE_URL=http://options-service:8118\n")
    capture = tmp_path / "launch.json"
    python = tmp_path / "python"
    python.write_text(f"#!{sys.executable}\n" + """import json, os, sys
if sys.argv[1:3] == ['-m', 'uvicorn'] and '--help' not in sys.argv:
    with open(os.environ['OPTIONS_TEST_CAPTURE'], 'w') as out:
        json.dump({'args':sys.argv[1:], 'jwt':os.environ.get('JWT_SECRET'),
                   'url':os.environ.get('OPTIONS_SERVICE_ADVERTISE_URL')}, out)
""")
    python.chmod(0o700)
    env = {**os.environ, "BACKEND_PYTHON": str(python), "BACKEND_BASE_ENV": str(base),
           "BACKEND_OPTIONS_ENV": str(dedicated), "BACKEND_OPTIONS_HOST": "127.0.0.1",
           "BACKEND_OPTIONS_PORT": "0", "OPTIONS_TEST_CAPTURE": str(capture)}
    result = subprocess.run(["bash", str(script), command, "--log-level", "warning"],
                            env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    actual = json.loads(capture.read_text())
    assert actual["args"] == ["-m", "uvicorn", "src.options_service.bootstrap:create_runtime",
                              "--factory", "--host", "127.0.0.1", "--port", "0", "--log-level", "warning"]
    assert actual["jwt"] == "options-test-value"
    assert actual["url"] == "http://127.0.0.1:0"


def test_options_is_explicitly_selected_and_normalized(tmp_path):
    # Run the real service-selection functions without spawning any service.
    source = (ROOT / "scripts/run/backend.sh").read_text().split("trap 'cleanup EXIT $?' EXIT", 1)[0]
    script = tmp_path / "scripts/run/backend.sh"
    script.parent.mkdir(parents=True)
    script.write_text(source + """
declare -a START_UVICORN_ARGS=()
run_service() { printf 'RUN:%s\n' "$1"; }
sleep() { :; }
echo DEFAULT
start_selected_services_in_background
echo CORE
start_main_services_in_background
echo OPTIONS
start_selected_services_in_background "$(canonical_service_key options-service)"
echo MODULE
get_service_module options
""")
    result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    default, selected = result.stdout.split("OPTIONS\n")
    assert "RUN:options" not in default
    assert selected == "RUN:options\nMODULE\nsrc.options_service.bootstrap:create_runtime\n"
