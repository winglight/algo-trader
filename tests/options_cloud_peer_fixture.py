"""Owned Cloud subprocess/HTTP transport for the original Local flow."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
import httpx


class CloudPeerTransport(httpx.AsyncBaseTransport):
    def __init__(self, peer, observer):
        self.peer, self.observer = peer, observer
        self.network = httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        # Preserve the original typed input assertions/counters. Its synthetic
        # response is discarded; only the actual Cloud response reaches Local.
        await self.observer(request)
        response = await self.network.handle_async_request(httpx.Request(request.method,
            request.url.copy_with(host='127.0.0.1', port=httpx.URL(self.peer.url).port),
            headers=request.headers, stream=request.stream, extensions=request.extensions))
        if response.status_code >= 400:
            await response.aread()
            raise AssertionError('Original Cloud peer request failed: ' + str(response.status_code) + ' ' + response.text)
        return response

    async def aclose(self):
        await self.network.aclose()


class CloudFlowPeer:
    @classmethod
    async def start(cls, payload, key, subject):
        self = cls()
        self.temporary = TemporaryDirectory(prefix='options-cloud-local-peer-', dir='/private/tmp')
        root = Path(self.temporary.name)
        cloud = Path(__file__).resolve().parents[2] / 'cloud'
        token = 'fixture-pairing-only'
        seed = root / 'seed.json'
        seed.write_text(json.dumps(dict(payload=payload, gateway_secret='local-flow-cloud-fixture-only-secret',
            private_key=key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(),
            pair=dict(tenant_id=payload['tenant_id'], owner_user_id=subject, instance_id=payload['instance_id'],
                environment=payload['environment'], audience=payload['aud'], token_sha256=sha256(token.encode()).hexdigest()))))
        seed.chmod(0o600)
        self.log = root / 'runtime.log'
        self.output = self.log.open('wb')
        environment = dict(os.environ, PYTHONPATH=str(cloud) + ':' + str(cloud / 'backend/src') + ':' +
            os.environ['ATI_OPTIONS_CLOUD_RUNTIME_SITE_PACKAGES'], ATI_OPTIONS_NETWORK_TEST='true',
            CLOUD_REGISTRY_BACKEND='memory', CLOUD_STORAGE_BACKEND='memory', CLOUD_DATA_DIR=str(root / 'data'),
            NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
        self.process = await asyncio.create_subprocess_exec(sys.executable, 'tests/options_local_flow_peer.py', str(seed),
            cwd=cloud, env=environment, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=self.output)
        try:
            ready = await asyncio.wait_for(self.process.stdout.readline(), 30)
            assert ready, self.log.read_text()[-4000:]
            value = json.loads(ready)
            self.url, self.envelope = value['url'], value['envelope']
            return self
        except BaseException:
            await self.close()
            raise

    def transport(self, observer):
        return CloudPeerTransport(self, observer)

    async def projection(self):
        self.process.stdin.write(b'report\n')
        await self.process.stdin.drain()
        value = await asyncio.wait_for(self.process.stdout.readline(), 10)
        assert value, self.log.read_text()[-4000:]
        return json.loads(value)

    async def close(self):
        if self.process.returncode is None:
            self.process.stdin.write(b'stop\n')
            await self.process.stdin.drain()
            try:
                await asyncio.wait_for(self.process.wait(), 10)
            except TimeoutError:
                self.process.terminate()
                await self.process.wait()
        self.output.close()
        if self.process.returncode:
            raise AssertionError('Cloud peer cleanup failed: ' + self.log.read_text()[-4000:])
        self.temporary.cleanup()
