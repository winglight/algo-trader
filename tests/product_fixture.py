"""Ephemeral signed Cloud product fixture; never a production trust anchor."""
import json
import time
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from ati_shared_sdk.common.product_grants import encode,sign_grant


def authorize_products(manager,monkeypatch,*,options=True,copilot=False,state=None):
    state=manager.load_state() if state is None else state
    key=Ed25519PrivateKey.generate()
    private=encode(key.private_bytes(serialization.Encoding.Raw,serialization.PrivateFormat.Raw,serialization.NoEncryption()))
    public=encode(key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw))
    monkeypatch.setenv('ATI_PRODUCT_GRANT_PUBLIC_KEYS',json.dumps({'fixture':public}))
    lease=state.setdefault('runtime_lease',{}) or {}
    state['runtime_lease']=lease
    state.update(environment_id=state.get('environment_id') or 'fixture-env',license_state='active')
    lease.update(license_status='active',binding_generation='fixture-generation',
        tenant_id=lease.get('tenant_id') or 'fixture-tenant',user_id=lease.get('user_id') or 'fixture-cloud-user',cloud_lease_id=lease.get('cloud_lease_id') or 'fixture-lease')
    now=int(time.time())
    claims=dict(iss='ati-cloud-platform',aud='ati-local-products',installationId=state['install_id'],environmentId=state['environment_id'],tenantId=lease['tenant_id'],userId=lease['user_id'],leaseId=lease['cloud_lease_id'],bindingGeneration=lease['binding_generation'],iat=now,nbf=now,exp=now+3600,features=dict(options=options,copilot=copilot))
    lease['product_grant']=sign_grant(claims,private_key=private,key_id='fixture')
    manager.save_state(state)
    return state
