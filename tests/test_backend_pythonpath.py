"""Legacy service files must not shadow current SDK and adapter sources."""

import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def test_service_env_keeps_current_sdk_and_compose_adapter_sources(tmp_path):
    script = tmp_path / "scripts/run/backend.sh"
    script.parent.mkdir(parents=True)
    source = (ROOT / "scripts/run/backend.sh").read_text().split(
        "trap 'cleanup EXIT $?' EXIT", 1
    )[0]
    sdk = tmp_path / "packages/broker-sdk/src/algo_trader_broker_sdk"
    sdk.mkdir(parents=True)
    (sdk / "__init__.py").write_text("")
    (sdk / "adapter.py").write_text("class BrokerOptionsExtension: pass\n")
    installed = tmp_path / "old_wheels/algo_trader_broker_sdk"
    installed.mkdir(parents=True)
    (installed / "__init__.py").write_text("")
    (installed / "adapter.py").write_text("# Old SDK has no options protocol.\n")
    compose_adapter = tmp_path / "compose_adapter"
    compose_adapter.mkdir()
    (compose_adapter / "options_adapter.py").write_text("OPTIONS_SUPPORTED = True\n")
    service_extra = tmp_path / "service_extra"
    service_extra.mkdir()
    (service_extra / "custom_adapter.py").write_text("ENABLED = True\n")
    service_env = tmp_path / "service.env"
    service_env.write_text(f"PYTHONPATH={service_extra}:{installed.parent}\n")
    script.write_text(source + """
BASE_ENV_PATH=""
apply_env_files broker_runner "$TEST_SERVICE_ENV"
apply_service_runtime_defaults broker_runner
"$PYTHON_BIN" - <<'PY'
import json
from algo_trader_broker_sdk.adapter import BrokerOptionsExtension
import options_adapter
import custom_adapter
print(json.dumps({"options": options_adapter.OPTIONS_SUPPORTED,
                  "custom": custom_adapter.ENABLED,
                  "sdk": BrokerOptionsExtension.__module__}))
PY
""")
    env = {**os.environ, "BACKEND_PYTHON": sys.executable,
           "PYTHONPATH": f"{compose_adapter}:{installed.parent}",
           "TEST_SERVICE_ENV": str(service_env)}
    result = subprocess.run(["bash", str(script)], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "options": True, "custom": True, "sdk": "algo_trader_broker_sdk.adapter",
    }
