"""Pin the legacy account HMAC key without changing existing account identities.

Run inside the backend container before recreating Runner. This is a one-time
migration from the legacy encryption-key-derived fallback to an explicit,
persisted identity key. Every retained binding must match before files change.
"""
import asyncio
import base64
from pathlib import Path

from dotenv import dotenv_values, set_key
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_security import BrokerCredentialCipher


async def main():
    paths = [Path('/app/.env'), Path('/app/config/broker_runner_service.env')]
    values = {**dotenv_values(paths[0]), **dotenv_values(paths[1])}
    cipher = BrokerCredentialCipher.from_base64(values['BROKER_RUNNER_CREDENTIAL_KEY'],
        hmac_key_base64=values.get('BROKER_RUNNER_ACCOUNT_HMAC_KEY'))
    engine = create_async_engine(DatabaseSettings.from_env(env=values))
    try:
        repository = BrokerAccountRepository(engine.session_factory())
        bindings = await repository.fetch_all('''SELECT p.profile_id,p.adapter_type,
            a.broker_account_ref_enc,a.broker_account_ref_hash FROM broker_accounts a
            JOIN broker_adapter_profiles p ON p.id=a.profile_id''')
        for binding in bindings:
            native = cipher.decrypt_account_ref(binding['profile_id'], binding['broker_account_ref_enc'])
            if cipher.account_ref_hash(binding['adapter_type'], native) != binding['broker_account_ref_hash']:
                raise RuntimeError('Existing binding differs from configured identity key; migration stopped')
        # Capture the already effective legacy key once, then keep it independent
        # of all future credential-key rotations. Never regenerate or rebind.
        key = values.get('BROKER_RUNNER_ACCOUNT_HMAC_KEY') or base64.urlsafe_b64encode(cipher._hmac_key).decode('ascii')
        for path in paths:
            backup = paths[1].parent / ('.options-account-' + ('root' if path == paths[0] else 'runner') + '-backup.env')
            if not backup.exists():
                with backup.open('xb') as stream:
                    backup.chmod(0o600)
                    stream.write(path.read_bytes())
            set_key(path, 'BROKER_RUNNER_ACCOUNT_HMAC_KEY', key)
            path.chmod(0o600)
        print(f'Stable key pinned; {len(bindings)} retained account bindings verified unchanged; orders sent: 0')
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
