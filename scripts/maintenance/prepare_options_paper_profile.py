"""Prepare the existing IB Paper deployment profile through the original installer.

Container-only maintenance command. Keeps existing credentials, imports legacy
profiles without changing the selected broker, and enables the existing database
registry only after the real Paper account has been verified. No orders are sent.
"""
import asyncio
import base64
import json
import os
from pathlib import Path
import secrets
import sys
import argparse
import httpx

from dotenv import dotenv_values, set_key
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.broker_runner.account_repository import BrokerAccountRepository


async def prepare():
    root = Path('/app')
    base, runner = root / '.env', root / 'config/broker_runner_service.env'
    values = {**dotenv_values(base), **dotenv_values(runner)}
    if str(values.get('BROKER_RUNNER_IB_ENVIRONMENT', 'paper')).lower() != 'paper':
        raise RuntimeError('This maintenance command is limited to the existing Paper deployment')
    for source, name in ((base, '.options-profile-root-backup.env'), (runner, '.options-profile-runner-backup.env')):
        backup = root / 'config' / name
        if not backup.exists():
            with backup.open('xb') as stream:
                backup.chmod(0o600)
                stream.write(source.read_bytes())
    updates = {name: values.get(name) or base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        for name in ('BROKER_RUNNER_CREDENTIAL_KEY', 'BROKER_RUNNER_ACCOUNT_HMAC_KEY')}
    updates['BROKER_RUNNER_ADMIN_TOKEN'] = values.get('BROKER_RUNNER_ADMIN_TOKEN') or secrets.token_urlsafe(48)
    updates['BROKER_RUNNER_IBKR_PAPER_PROVIDER'] = 'package'
    for path in (base, runner):
        for name, value in updates.items():
            set_key(path, name, value)
        path.chmod(0o600)
    values.update(updates)
    # The original binding probe uses a separate read connection, leaving the
    # selected Runner's client ID untouched in the deployment configuration.
    probe = root / 'config/.options-profile-probe.env'
    if probe.exists():
        raise RuntimeError('A profile provisioning command is already pending')
    try:
        probe.touch(mode=0o600, exist_ok=False)
        for name, value in values.items():
            if value is not None:
                set_key(probe, name, value)
        set_key(probe, 'BROKER_RUNNER_IB_CLIENT_ID', str(int(values.get('BROKER_RUNNER_IB_CLIENT_ID') or 1) + 90))
        env = {**os.environ, 'BACKEND_BASE_ENV': str(probe), 'BROKER_RUNNER_ENV': str(probe)}
        result = await asyncio.create_subprocess_exec(sys.executable,
            str(root / 'scripts/maintenance/bootstrap_broker_profiles.py'), env=env)
        if await result.wait():
            raise RuntimeError('Original profile bootstrap failed; database registry was not enabled')
    finally:
        probe.unlink(missing_ok=True)
    engine = create_async_engine(DatabaseSettings.from_env(env={k: v for k, v in values.items() if v is not None}))
    try:
        repository = BrokerAccountRepository(engine.session_factory())
        profile = await repository.get_profile('ibkr_paper')
        if not profile or profile.environment != 'PAPER' or not profile.current_broker_account_id:
            raise RuntimeError('IB Paper profile needs a verified native account before enabling its registry')
        account = await repository.account_view(profile.current_broker_account_id)
        if not account or account['status'] != 'verified':
            raise RuntimeError('IB Paper account binding is not verified')
        for path in (base, runner):
            set_key(path, 'BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED', 'true')
        print(json.dumps(dict(profile_id=profile.profile_id, profile_account_id=profile.current_broker_account_id,
            profile_revision=profile.revision, environment=profile.environment, verified=True, orders_sent=0)))
    finally:
        await engine.dispose()


def establish_context():
    values = {**dotenv_values('/app/.env'), **dotenv_values('/app/config/broker_runner_service.env')}
    with httpx.Client(base_url='http://broker-runner-service:8115', trust_env=False, timeout=30) as client:
        response = client.get('/broker/admin/profiles/ibkr_paper',
            headers={'X-Broker-Admin-Token': values['BROKER_RUNNER_ADMIN_TOKEN']})
        response.raise_for_status()
        profile = response.json()
        if profile.get('environment') != 'PAPER' or not profile.get('active') or not profile.get('current_broker_account_id'):
            raise RuntimeError('Explicitly select the verified IB Paper profile before establishing its context')
        body = dict(protocol_version='options/1.0', broker='IBKR', environment='paper', profile_id='ibkr_paper',
            profile_account_id=profile['current_broker_account_id'], profile_revision=profile['revision'])
        token = json.loads(values['ATI_OPTIONS_SERVICE_TOKENS'])['options']
        response = client.post('/broker/options/v1/context', json=body, headers={'Authorization': 'Bearer ' + token})
        response.raise_for_status()
        context = response.json()
        print(json.dumps(dict(verified=True, environment='PAPER', scope=context['scope'], orders_sent=0)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--establish-context', action='store_true', help='After Runner restart, bind the explicitly selected verified Paper profile')
    args = parser.parse_args()
    if args.establish_context:
        establish_context()
    else:
        asyncio.run(prepare())
