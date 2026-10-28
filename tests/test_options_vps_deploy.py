import importlib.util
import json
from pathlib import Path
import subprocess

import pytest
from dotenv import dotenv_values

spec = importlib.util.spec_from_file_location('options_vps', 'scripts/deploy/options_vps.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def public_config(tmp_path):
    public = tmp_path / 'public'
    public.mkdir()
    (public / 'config').mkdir()
    (public / '.env').write_text('JWT_SECRET=existing-user-signing-secret\nMARIADB_URL=mariadb://u:p@db/trading\nREDIS_URL=redis://redis/0\nBROKER_RUNNER_IB_ACCOUNT=unchanged-account\n')
    return public, tmp_path / 'options'


def test_initialization_requires_opt_in_and_retains_credentials(tmp_path, capsys):
    public, runtime = public_config(tmp_path)
    original = (public / '.env').read_bytes()
    with pytest.raises(AssertionError, match='explicitly'):
        deploy.configure(public, runtime)
    assert (public / '.env').read_bytes() == original
    deploy.configure(public, runtime, enable=True)
    values = dotenv_values(public / '.env')
    tokens = json.loads(values['ATI_OPTIONS_SERVICE_TOKENS'])
    assert set(tokens) == set(deploy.ROLES) and len(set(tokens.values())) == 6
    assert values['BROKER_RUNNER_IB_ACCOUNT'] == 'unchanged-account'
    assert values['JWT_SECRET'] == 'existing-user-signing-secret'
    assert (runtime / 'public-config-before-options/.env').read_bytes() == original
    root_after = (public / '.env').read_bytes()
    env_after = (runtime / 'options.env').read_bytes()
    deploy.configure(public, runtime)
    assert (public / '.env').read_bytes() == root_after
    assert (runtime / 'options.env').read_bytes() == env_after
    assert dotenv_values(public / 'config/risk_service.env')['RISK_OPTIONS_GUARDIAN_ENABLED'] == 'true'
    assert dotenv_values(public / 'config/orders_service.env')['ORDERS_OPTIONS_DISPATCH_ENABLED'] == 'true'
    assert (runtime / 'options.env').stat().st_mode & 0o777 == 0o600
    assert not any(value in capsys.readouterr().out for value in tokens.values())


def test_invalid_existing_credentials_never_rotate(tmp_path):
    public, runtime = public_config(tmp_path)
    with (public / '.env').open('a') as stream:
        stream.write('ATI_OPTIONS_SERVICE_TOKENS=broken-json\n')
    before = (public / '.env').read_bytes()
    with pytest.raises(Exception):
        deploy.configure(public, runtime, enable=True)
    assert (public / '.env').read_bytes() == before


@pytest.mark.parametrize('blocked', ['runs', 'orders', 'positions'])
def test_initialization_refuses_busy_public_runtime(monkeypatch, blocked):
    def data(url):
        if '/healthz' in url:
            return {'metrics': {'active_runs': 1 if blocked == 'runs' else 0}}
        if '/orders?' in url:
            return {'total': 1 if blocked == 'orders' else 0}
        return {'positions': [{}] if blocked == 'positions' else []}
    monkeypatch.setattr(deploy, 'get_json', data)
    with pytest.raises(AssertionError):
        deploy.idle()


def test_unrelated_restarts_and_all_image_changes_are_rejected(tmp_path, monkeypatch):
    baseline = {'/algo-trader-backend': {'image': 'same', 'id': 'a', 'started': 't'},
                '/algo-trader-orders': {'image': 'orders', 'id': 'b', 'started': 't'}}
    (tmp_path / 'public-before.json').write_text(json.dumps(baseline))
    current = json.loads(json.dumps(baseline))
    monkeypatch.setattr(deploy, 'public_snapshot', lambda: current)
    current['/algo-trader-orders']['id'] = 'recreated'
    deploy.unchanged(tmp_path, True)
    with pytest.raises(AssertionError, match='Unrelated'):
        deploy.unchanged(tmp_path, False)
    current['/algo-trader-orders']['image'] = 'replacement'
    with pytest.raises(AssertionError, match='image changed'):
        deploy.unchanged(tmp_path, True)


def test_schema_rejects_non_options_destructive_statements():
    statements = list(deploy.schema_statements(Path('data/algo_trader.sql').read_text()))
    assert statements and all('DROP TABLE' not in value for value in statements)
    with pytest.raises(AssertionError):
        list(deploy.schema_statements('-- ATI_OPTIONS_V9_TEST_BEGIN\nDROP TABLE orders;\n-- ATI_OPTIONS_V9_TEST_END'))


def test_options_only_lifecycle_targets_remain_isolated():
    source = Path('scripts/deploy/deploy_options_vps.sh').read_text()
    subprocess.run(['bash', '-n', 'scripts/deploy/deploy_options_vps.sh'], check=True)
    assert 'docker system prune' not in source
    assert 'up -d --no-deps --no-build --pull never' in source
    assert 'image drift' in source
    assert 'env BUILDX_BUILDER=default' in source
    assert 'run --rm --no-deps --no-build' not in source
    assert 'config --images "$peer"' not in source
    assert 'com.docker.compose.project.config_files' in source
    main = Path('scripts/deploy/deploy_update_cloud.sh').read_text()
    normal = main[main.index('main() {'):]
    assert normal.count('deploy_options_vps\n') == 2



def test_options_logs_share_public_backend_directory_without_new_runtime():
    import yaml
    vps = yaml.safe_load(Path('docker/docker-compose.options-vps.yml').read_text())['services']['options-service']
    assert vps['environment']['LOG_DIRECTORY'] == '/app/logs'
    assert vps['environment']['LOG_MODULE_NAME'] == 'options_service'
    assert '${OPTIONS_PUBLIC_RUNTIME_DIR:?Set the public runtime directory}/logs/options_service:/app/logs/options_service' in vps['volumes']
    local = yaml.safe_load(Path('docker/docker-compose.yml').read_text())['services']['options-service']
    assert '../logs/options_service:/app/logs/options_service' in local['volumes']
    script = Path('scripts/deploy/deploy_options_vps.sh').read_text()
    assert 'export OPTIONS_PUBLIC_RUNTIME_DIR="${OPTIONS_PUBLIC_RUNTIME_DIR:-$HOME/ati-local-runtime}"' in script
