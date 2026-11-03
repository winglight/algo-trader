"""BUG-529: real generators and launchers must deliver an unquoted DSN.

Only the final uvicorn call is replaced: the probe constructs the SDK engine
without connecting to a database or starting a trading service.
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "fixture $ # & = \\ '\" @:/?%"
DSN = "mariadb://fixture_user:" + quote(PASSWORD, safe="") + "@mariadb:3306/fixture?charset=utf8mb4"
PROCESS_DSN = DSN.replace("fixture_user:", "process_user:")
STALE = "mariadb://old_user:old_fixture@mariadb:3306/old"
REDIS_URL = "redis://fixture_user:" + quote(PASSWORD, safe="") + "@redis:6379/4?socket_timeout=2"
PROCESS_REDIS_URL = REDIS_URL.replace("fixture_user:", "process_user:")
STALE_REDIS_URL = "redis://old_user:old_fixture@redis:6379/9"


@pytest.mark.parametrize("service", ["account", "orders", "risk", "strategy_spec"])
@pytest.mark.parametrize("quote_style", ["", "'", '"'])
@pytest.mark.parametrize("existing", ["fresh", "saved", "regenerated"])
@pytest.mark.parametrize("root_present,explicit", [(True, False), (True, True), (False, True)])
def test_generator_launcher_sdk_contract(tmp_path, service, quote_style, existing, explicit, root_present):
    if service == "strategy_spec":
        major = subprocess.check_output(["bash", "-c", "echo ${BASH_VERSINFO[0]}"], text=True)
        if int(major) < 4:
            pytest.skip("managed launcher requires Bash 4+; run this matrix in its Linux image")
    for directory in ("bin", "config", "docker", "scripts/run", "scripts/env"):
        (tmp_path / directory).mkdir(parents=True, exist_ok=True)
    name = service + "_service"
    env_path = tmp_path / "config" / (name + ".env")
    (tmp_path / ".env").write_text(
        "MARIADB_URL=" + quote_style + DSN + quote_style + "\n"
        + "REDIS_URL=" + quote_style + REDIS_URL + quote_style + "\n" if root_present else "")
    shutil.copy(ROOT / "config" / (name + ".env.example"), env_path.with_suffix(".env.example"))
    if existing != "fresh":
        env_path.write_text("MARIADB_URL=" + STALE + "\nREDIS_URL=" + STALE_REDIS_URL + "\n")
    # A small driver invokes the actual generator with an isolated root, then
    # acts as the final process probe. No source function is replaced.
    driver = tmp_path / "bin" / "python"
    driver.write_text(f"#!{sys.executable}\n" + '''import hashlib, importlib, os, pathlib, sys
if sys.argv[1:2] in (['-c'], ['-'], ['-V']):
    os.execv(sys.executable, [sys.executable] + sys.argv[1:])
elif any('generate_' in arg for arg in sys.argv[1:]):
    from scripts.env import _env_shared
    module = importlib.import_module('scripts.env.' + pathlib.Path(sys.argv[1]).stem)
    root = pathlib.Path(os.environ['CONTRACT_ROOT'])
    module.ROOT_DIR = _env_shared.ROOT_DIR = root
    module.TEMPLATE_PATH = root / 'config' / (os.environ['CONTRACT_NAME'] + '.env.example')
    output = root / 'config' / (os.environ['CONTRACT_NAME'] + '.env')
    getattr(module, pathlib.Path(sys.argv[1]).stem)(output, overwrite='--overwrite' in sys.argv)
elif '--help' not in sys.argv:
    from ati_shared_sdk.database.settings import DatabaseSettings
    from ati_shared_sdk.database.engine import create_async_engine
    settings = DatabaseSettings.from_env()
    assert hashlib.sha256(settings.dsn.encode()).hexdigest() == os.environ['CONTRACT_DIGEST'], 'DSN contract mismatch'
    engine = create_async_engine(settings)
    assert engine is not None
    from sqlalchemy.engine import make_url
    db_password = make_url(settings.dsn).password
    assert hashlib.sha256(db_password.encode()).hexdigest() == os.environ['CONTRACT_DB_PASSWORD_DIGEST'], 'database password decoding mismatch'
    from redis import ConnectionPool
    redis_url = os.environ['REDIS_URL']
    assert hashlib.sha256(redis_url.encode()).hexdigest() == os.environ['CONTRACT_REDIS_DIGEST'], 'Redis URL contract mismatch'
    password = ConnectionPool.from_url(redis_url).connection_kwargs['password']
    assert hashlib.sha256(password.encode()).hexdigest() == os.environ['CONTRACT_PASSWORD_DIGEST'], 'password decoding mismatch'
    print('SDK_CONTRACT_OK')
''')
    driver.chmod(0o755)
    shutil.copy(driver, tmp_path / "bin/uvicorn")
    shutil.copy(ROOT / "scripts/run/backend.sh", tmp_path / "scripts/run/backend.sh")
    for filename in ("start_managed_service.sh", "start_strategy_spec_service.sh"):
        path = tmp_path / "docker" / filename
        path.write_text((ROOT / "docker" / filename).read_text().replace("/app", str(tmp_path)))
        path.chmod(0o755)
    # Preserve each launcher's existing precedence. Spec restores explicit
    # process values; Account/Orders/Risk load the saved service file last.
    # Their generators retain root-first connection preference, with process
    # values used when the root file has no connection URL.
    use_process = explicit and (service == "strategy_spec" or not root_present)
    expected = PROCESS_DSN if use_process else DSN
    expected_redis = PROCESS_REDIS_URL if use_process else REDIS_URL
    if existing == "saved" and not (explicit and service == "strategy_spec"):
        expected = STALE
        expected_redis = STALE_REDIS_URL
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("MARIADB_", "REDIS_", "IB_", "BACKEND_", "STRATEGY_SPEC_", "ACCOUNT_", "ORDERS_", "RISK_"))}
    env.update(PATH=str(tmp_path / "bin") + os.pathsep + env.get("PATH", ""),
               PYTHONPATH=os.pathsep.join(str(Path(path).resolve()) for path in sys.path if path),
               CONTRACT_ROOT=str(tmp_path), CONTRACT_NAME=name,
               CONTRACT_DIGEST=hashlib.sha256(expected.encode()).hexdigest(),
               CONTRACT_REDIS_DIGEST=hashlib.sha256(expected_redis.encode()).hexdigest(),
               CONTRACT_PASSWORD_DIGEST=hashlib.sha256(("old_fixture" if expected_redis == STALE_REDIS_URL else PASSWORD).encode()).hexdigest(),
               CONTRACT_DB_PASSWORD_DIGEST=hashlib.sha256(("old_fixture" if expected == STALE else PASSWORD).encode()).hexdigest(),
               BACKEND_PYTHON=str(driver),
               START_MANAGED_SERVICE_SKIP_LOCALHOST_REPLACE="1")
    env["BACKEND_" + service.upper() + "_PORT"] = "0"
    if explicit:
        env["MARIADB_URL"] = PROCESS_DSN
        env["REDIS_URL"] = PROCESS_REDIS_URL
    if existing == "regenerated":
        # Updating the generator/image alone does not overwrite a user's saved
        # configuration. Exercise explicit regeneration of an existing file.
        generator = "generate_" + (name if service == "strategy_spec" else service) + "_env.py"
        regenerated = subprocess.run([str(driver), generator, "--overwrite"], env=env,
                                     capture_output=True, text=True, timeout=25)
        assert regenerated.returncode == 0, "regeneration failed"
    command = (["bash", str(tmp_path / "scripts/run/backend.sh"), service] if service != "strategy_spec"
               else ["bash", str(tmp_path / "docker/start_strategy_spec_service.sh")])
    result = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, "launcher failed (output suppressed to protect connection values)"
    assert "SDK_CONTRACT_OK" in result.stdout
    assert DSN not in result.stdout + result.stderr
    assert PROCESS_DSN not in result.stdout + result.stderr
    assert REDIS_URL not in result.stdout + result.stderr
    assert PROCESS_REDIS_URL not in result.stdout + result.stderr
    assert PASSWORD not in result.stdout + result.stderr
    assert env_path.exists()
