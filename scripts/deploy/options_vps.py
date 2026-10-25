"""VPS Options deployment checks and config; never print credentials."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
from urllib.request import Request, urlopen

PEERS = ('broker-runner', 'account', 'market-data', 'orders', 'risk')
ROLES = ('options', 'orders', 'risk', 'account', 'market', 'broker-runner')


def configure(public, runtime, *, enable=False):
    from dotenv import dotenv_values, set_key
    from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
    public, runtime = Path(public), Path(runtime)
    root = public / '.env'
    values = dict(dotenv_values(root))
    assert all(values.get(k) for k in ('JWT_SECRET', 'MARIADB_URL', 'REDIS_URL')), 'Public storage/auth configuration missing'
    tokens = values.get('ATI_OPTIONS_SERVICE_TOKENS')
    if not tokens:
        assert enable, 'Initialize peer credentials explicitly with --enable-options-peers'
        tokens = json.dumps({role: secrets.token_hex(32) for role in ROLES}, separators=(',', ':'))
    auth = OptionServiceAuth.from_json(tokens)
    assert all(auth.outbound_token(role) for role in ROLES), 'Incomplete existing Options credentials; refusing rotation'
    runtime.mkdir(parents=True, exist_ok=True)
    runtime.chmod(0o700)
    if enable:
        backup = runtime / 'public-config-before-options'
        backup.mkdir(mode=0o700, exist_ok=True)
        for relative in ('.env', 'config/orders_service.env', 'config/risk_service.env'):
            source = public / relative
            target = backup / relative.replace('/', '_')
            if source.exists() and not target.exists():
                shutil.copyfile(source, target)
                target.chmod(0o600)
        # These are the only public settings this opt-in initialization writes.
        for key, value in {'ATI_OPTIONS_SERVICE_TOKENS': tokens,
                           'ORDERS_OPTIONS_DISPATCH_ENABLED': 'true',
                           'RISK_OPTIONS_GUARDIAN_ENABLED': 'true'}.items():
            set_key(str(root), key, value, quote_mode='always')
        root.chmod(0o600)
        for filename, key in (('orders_service.env', 'ORDERS_OPTIONS_DISPATCH_ENABLED'),
                              ('risk_service.env', 'RISK_OPTIONS_GUARDIAN_ENABLED')):
            path = public / 'config' / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            set_key(str(path), key, 'true', quote_mode='never')
            set_key(str(path), 'ATI_OPTIONS_SERVICE_TOKENS', tokens, quote_mode='always')
            path.chmod(0o600)
    path = runtime / 'options.env'
    current = dict(dotenv_values(path)) if path.exists() else {}
    current.update({k: values[k] for k in ('JWT_SECRET', 'MARIADB_URL', 'REDIS_URL')})
    current.update(ATI_OPTIONS_SERVICE_TOKENS=tokens,
                   SERVICE_REGISTRY_KEY=values.get('SERVICE_REGISTRY_KEY') or 'services:registry',
                   OPTIONS_SERVICE_ADVERTISE_URL='http://options-service:8118')
    current.setdefault('ATI_OPTIONS_NEW_ENTRY_ENABLED', 'true')
    current.setdefault('ATI_OPTIONS_ENVIRONMENT', 'PAPER')
    current.setdefault('ATI_OPTIONS_STUDIO_PUBLIC_ORIGIN', 'https://ati-studio.broyustudio.com')
    path.touch(mode=0o600)
    for key, value in current.items():
        if value is not None:
            set_key(str(path), key, value, quote_mode='always')
    path.chmod(0o600)
    print('Options config ready; shared credentials retained; secret values omitted')


def schema_statements(source):
    blocks = re.findall(r'-- ATI_OPTIONS_V9_([A-Z0-9_]+)_BEGIN\n(.*?)-- ATI_OPTIONS_V9_\1_END', source, re.S)
    assert blocks, 'Canonical Options schema blocks missing'
    for name, block in blocks:
        for statement in re.sub(r'--[^\n]*', '', block).split(';'):
            statement = statement.strip()
            if statement:
                assert statement.startswith(('CREATE TABLE IF NOT EXISTS ', 'ALTER TABLE ', 'INSERT IGNORE INTO ')), f'Unexpected Options migration: {name}'
                yield statement


async def apply_schema():
    from ati_shared_sdk.database import DatabaseSettings, create_async_engine
    statements = list(schema_statements(Path('/deploy/algo_trader.sql').read_text()))
    engine = create_async_engine(DatabaseSettings.from_env())
    try:
        async with engine.session_factory()() as session:
            # Bound metadata-lock waits prevent blocking public trading tables.
            await session.execute('SET SESSION lock_wait_timeout=5')
            for statement in statements:
                await session.execute(statement)
        print(f'Applied {len(statements)} canonical Options schema statements')
    finally:
        await engine.dispose()


def fingerprint(root, sdk, runtime, base):
    root, sdk = Path(root), Path(sdk)
    digest = hashlib.sha256()
    for prefix, repo, paths in (
        ('runtime', root, ('src/options_service', 'packages/broker-sdk', 'requirements-options.lock',
                           'docker/Dockerfile.options-service', 'docker/Dockerfile.options-service.dockerignore',
                           'docker/docker-compose.options-vps.yml', 'data/algo_trader.sql',
                           'scripts/deploy/options_vps.py', 'scripts/deploy/deploy_options_vps.sh')),
        ('frontend', root, ('frontend-options', 'docker/Dockerfile.frontend-options',
                            'docker/Dockerfile.frontend-options.dockerignore', 'docker/nginx-options.conf')),
        ('auth', root / 'frontend', ('src/utils/auth-session',)),
        ('sdk', sdk, ('src', 'pyproject.toml'))):
        tree = subprocess.check_output(['git', '-C', str(repo), 'ls-tree', '-r', 'HEAD', '--', *paths])
        assert tree, f'Missing committed {prefix} build inputs'
        digest.update(prefix.encode() + tree)
    digest.update(Path(runtime, 'options.env').read_bytes())
    digest.update(base.encode())
    return digest.hexdigest()


def health():
    for name, port, path in (('options-service', 8118, '/health'), ('frontend-options', 5175, '/healthz')):
        with urlopen(f'http://127.0.0.1:{port}{path}', timeout=8) as response:
            assert response.status == 200, f'{name} unhealthy'
    with urlopen('http://127.0.0.1:5173/options/baskets', timeout=8) as response:
        html = response.read().decode()
        assert response.status == 200 and '/options/assets/' in html and '/@vite/client' not in html, 'Options production route failed'
    print('Options backend, frontend and existing public frontend route verified')


def get_json(url):
    with urlopen(url, timeout=20) as response:
        return json.load(response)


def idle():
    active = get_json('http://backend:8000/healthz').get('metrics', {}).get('active_runs')
    assert active == 0, 'Public runtime has active or unknown strategy runs'
    orders = get_json('http://orders-service:8101/orders?page_size=1&status=PendingSubmit&status=Submitted&status=PreSubmitted&status=Unknown')
    assert orders.get('total') == 0, 'Public runtime has open or unknown orders'
    positions = get_json('http://account-service:8100/account/positions?refresh=true')
    assert 'positions' in positions, 'Public position snapshot unavailable'
    assert not positions['positions'], 'Public runtime has open positions'
    print('Public idle check passed: no active runs, open orders or positions')


def peers():
    for name, port in (('risk-service', 8103), ('orders-service', 8101)):
        payload = get_json(f'http://{name}:{port}/healthz')
        fields = ('options_guardian_workers_ready',) if name == 'risk-service' else ('options_dispatch_enabled', 'options_dispatch_workers_ready')
        assert all(payload.get(key) is True for key in fields), f'{name} Options workers not ready'
    print('Existing Risk Guardian and Orders dispatch workers ready')


def public_snapshot():
    names = subprocess.check_output(['docker', 'ps', '-a', '--format', '{{.Names}}'], text=True).splitlines()
    names = [n for n in names if n.startswith('algo-trader-') or n == 'ib-gateway']
    objects = json.loads(subprocess.check_output(['docker', 'inspect', *names]))
    return {obj['Name']: {'image': obj['Image'], 'id': obj['Id'], 'started': obj['State']['StartedAt']} for obj in objects}


def unchanged(runtime, enable):
    previous = json.loads(Path(runtime, 'public-before.json').read_text())
    current = public_snapshot()
    allowed = {'/algo-trader-' + name for name in PEERS} if enable else set()
    for name, old in previous.items():
        assert current[name]['image'] == old['image'], f'Public image changed: {name}'
        if name not in allowed:
            assert current[name] == old, f'Unrelated public container changed: {name}'
    print('Public image and unrelated-container identity checks passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('configure', 'schema', 'fingerprint', 'health', 'idle', 'peers', 'snapshot', 'unchanged'))
    parser.add_argument('--public', default='/public')
    parser.add_argument('--runtime', default='/options-runtime')
    parser.add_argument('--root')
    parser.add_argument('--sdk')
    parser.add_argument('--base')
    parser.add_argument('--enable', action='store_true')
    args = parser.parse_args()
    if args.action == 'configure':
        configure(args.public, args.runtime, enable=args.enable)
    elif args.action == 'schema':
        asyncio.run(apply_schema())
    elif args.action == 'health':
        health()
    elif args.action == 'idle':
        idle()
    elif args.action == 'peers':
        peers()
    elif args.action == 'snapshot':
        Path(args.runtime, 'public-before.json').write_text(json.dumps(public_snapshot(), indent=2))
    elif args.action == 'unchanged':
        unchanged(args.runtime, args.enable)
    else:
        print(fingerprint(args.root, args.sdk, args.runtime, args.base))
