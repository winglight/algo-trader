"""Pair this licensed Local installation with its owner's local Studio.

Run inside a container with Local mounted at /app and Cloud at --cloud-root.
Only deployment configuration is written; no selections or trading grants are
created. Existing signing keys and pairing credentials are retained on reruns.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
from datetime import datetime, timedelta, timezone

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from dotenv import dotenv_values, set_key
from ati_shared_sdk.common.license_state import LocalLicenseManager


def configure(local_root: Path, cloud_root: Path, gateway: str, feed: str, indicative_source=False):
    local = dotenv_values(local_root / '.env')
    # Runtime network configuration comes from the existing Local deployment.
    for name, value in local.items():
        if value is not None:
            os.environ[name] = value
    state = LocalLicenseManager.default().load_state()
    if state.get('activation_required') or state.get('license_state') != 'active':
        raise RuntimeError('Local must have an active real Cloud binding before pairing')
    cloud = dotenv_values(cloud_root / '.env')
    with httpx.Client(base_url=gateway, trust_env=False, timeout=30) as client:
        login = client.post('/cloud/auth/login', json={
            'email': cloud['CLOUD_BOOTSTRAP_SUPER_ADMIN_EMAIL'],
            'password': cloud['CLOUD_BOOTSTRAP_SUPER_ADMIN_PASSWORD']})
        login.raise_for_status()
        response = client.get('/cloud/auth/me')
        response.raise_for_status()
        principal = response.json()
        owner, tenant = principal['user']['id'], principal['tenant']['id']
        if owner != (state.get('runtime_lease') or {}).get('user_id'):
            raise RuntimeError('Cloud principal differs from the licensed Local owner')
        if indicative_source:
            tenant_scope = 'tenant:' + principal['tenant']['id']
            path = '/cloud/admin/studio-market-data/provider-connections'
            existing = client.get(path)
            existing.raise_for_status()
            eligible = [item for item in existing.json()['items'] if item.get('enabled') and
                item['provider'] == 'alpaca' and tenant_scope in item.get('settings', {}).get('option_entitlements', {})]
            if len(eligible) > 1:
                raise RuntimeError('Multiple configured option sources require an explicit selection')
            if not eligible:
                runner = dotenv_values(local_root / 'config/broker_runner_service.env')
                credentials = {**local, **runner}
                key, secret = (credentials.get('BROKER_RUNNER_ALPACA_API_KEY_ID'),
                    credentials.get('BROKER_RUNNER_ALPACA_SECRET_KEY'))
                if not key or not secret:
                    raise RuntimeError('Existing Alpaca credentials are required for indicative research')
                connection_id = 'alpaca-options-local-' + state['install_id']
                permission = dict(feeds=['indicative'], retention_seconds=2592000,
                    local_review_export=dict(license_reference='owner-private-review:' + connection_id,
                        retain_until=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat()))
                created = client.post(path, json=dict(connectionId=connection_id, provider='alpaca',
                    name='Local Options indicative research', baseUrl='https://paper-api.alpaca.markets',
                    credential=json.dumps(dict(apiKey=key, secret=secret)),
                    settings=dict(option_entitlements={tenant_scope: permission}), enabled=True))
                created.raise_for_status()
    instance = state['install_id']
    studio_env = cloud_root / 'config/strategy_studio_service.env'
    options_env = local_root / 'config/options_service.env'
    studio = dotenv_values(studio_env)
    options = dotenv_values(options_env)
    config = json.loads(studio['ATI_OPTIONS_STUDIO_EXCHANGE']) if studio.get('ATI_OPTIONS_STUDIO_EXCHANGE') else None
    if config is None:
        key_file = cloud_root / 'data/private/options-studio-signing.pem'
        key_file.parent.mkdir(parents=True, exist_ok=True)
        if not key_file.exists():
            key = Ed25519PrivateKey.generate()
            with key_file.open('xb') as stream:
                os.chmod(key_file, 0o600)
                stream.write(key.private_bytes(serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        private = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
        public_bytes = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        config = dict(issuer='ati-studio-local', kid='local-studio-' + hashlib.sha256(public_bytes).hexdigest()[:16],
            private_key_file='/app/data/private/options-studio-signing.pem', pairings=[])
    else:
        runtime_path = Path(config['private_key_file'])
        if not runtime_path.is_relative_to('/app'):
            raise RuntimeError('Configured Studio key must be inside its /app mount')
        private = serialization.load_pem_private_key((cloud_root / runtime_path.relative_to('/app')).read_bytes(), password=None)
    if not isinstance(private, Ed25519PrivateKey):
        raise RuntimeError('Studio must use an Ed25519 signing key')
    token = options.get('ATI_OPTIONS_PAIRING_TOKEN') or secrets.token_urlsafe(48)
    audience = 'ati-local:' + instance + ':paper'
    pair = dict(tenant_id=tenant, owner_user_id=owner, instance_id=instance,
        environment='PAPER', audience=audience, token_sha256=hashlib.sha256(token.encode()).hexdigest())
    retained = [p for p in config['pairings'] if (p['tenant_id'], p['instance_id'], p['environment']) != (tenant, instance, 'PAPER')]
    config['pairings'] = retained + [pair]
    public_pem = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    trust = json.loads(options['ATI_OPTIONS_EXCHANGE_TRUST']) if options.get('ATI_OPTIONS_EXCHANGE_TRUST') else {}
    trust[config['kid']] = dict(issuer=config['issuer'], public_key_pem=public_pem, revoked=False)
    set_key(studio_env, 'ATI_OPTIONS_STUDIO_EXCHANGE', json.dumps(config, separators=(',', ':')))
    values = dict(ATI_OPTIONS_EXCHANGE_TRUST=json.dumps(trust, separators=(',', ':')),
        ATI_OPTIONS_TENANT_ID=tenant, ATI_OPTIONS_INSTANCE_ID=instance, ATI_OPTIONS_ENVIRONMENT='PAPER',
        ATI_OPTIONS_EXCHANGE_AUDIENCE=audience, ATI_OPTIONS_EXCHANGE_URL=gateway,
        ATI_OPTIONS_PAIRING_TOKEN=token, ATI_OPTIONS_EXCHANGE_SUBJECT=local['ADMIN_USERNAME'],
        ATI_OPTIONS_IMPORT_FEED=feed, ATI_OPTIONS_NEW_ENTRY_ENABLED='false')
    for name, value in values.items():
        set_key(options_env, name, value)
    for path in (studio_env, options_env):
        path.chmod(0o600)
    return dict(instance_id=instance, tenant_id=tenant, owner_user_id=owner,
        environment='PAPER', signing_kid=config['kid'], paired=True, new_entry_enabled=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-root', type=Path, default=Path('/app'))
    parser.add_argument('--cloud-root', type=Path, required=True)
    parser.add_argument('--gateway', default='http://cloud-gateway:8200')
    parser.add_argument('--feed', required=True, help='Explicit Local import review feed')
    parser.add_argument('--indicative-source', action='store_true',
        help='Configure the owner private research source from existing Alpaca credentials if absent')
    args = parser.parse_args()
    print(json.dumps(configure(args.local_root, args.cloud_root, args.gateway, args.feed, args.indicative_source)))
