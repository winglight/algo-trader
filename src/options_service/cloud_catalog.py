"""Bound-account research cards and explicit idempotent Local draft imports."""
import json
from contextlib import asynccontextmanager
from urllib.parse import quote
from urllib.parse import urlparse

import httpx

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exchange import SelectionEnvelope
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.license_state import ATI_LOCAL_RUNTIME_USER_AGENT
from .imports import ReceiveImport


class OptionsCloudCatalog:
    def __init__(self, repository, importer, headers):
        self.repository, self.importer = repository, importer
        self.base = headers.get('x-ati-cloud-gateway-url','').rstrip('/')
        origin=urlparse(self.base)
        if not (origin.scheme in {'http','https'} and origin.hostname and not origin.username and not origin.password
                and not origin.path and not origin.query and not origin.fragment):
            raise OptionDomainError('CLOUD_GATEWAY_UNCONFIGURED','Bound Cloud Gateway is not configured.',status=503)
        auth=headers.get('x-ati-cloud-authorization')
        token=headers.get('x-ati-cloud-session-token')
        if not (auth or token):
            raise OptionDomainError('CLOUD_SESSION_REQUIRED','Connect the Cloud account in the Local account page.',status=401)
        self.headers={'authorization':auth} if auth else {'cookie':headers.get('x-ati-cloud-session-cookie-name','ati_cloud_session')+'='+token}
        self.headers['User-Agent']=ATI_LOCAL_RUNTIME_USER_AGENT

    @asynccontextmanager
    async def client(self, *, timeout=30):
        try:
            async with httpx.AsyncClient(headers=self.headers, timeout=timeout) as client:
                yield client
        except httpx.TransportError as exc:
            raise OptionDomainError('CLOUD_TRANSPORT_UNAVAILABLE',
                'Cloud connection is unavailable; the retained import is unchanged.', status=503) from exc

    @staticmethod
    def checked_response(response):
        if response.is_error:
            try:
                payload=response.json(); problem=payload.get('error') or payload.get('detail') or {}
            except ValueError: problem={}
            code=problem.get('code','CLOUD_REQUEST_FAILED') if isinstance(problem,dict) else 'CLOUD_REQUEST_FAILED'
            message=problem.get('message','Cloud returned HTTP '+str(response.status_code)) if isinstance(problem,dict) else str(problem)
            raise OptionDomainError(code,message,status=response.status_code)
        return response.json()

    async def listing(self, subject, *, limit=20, cursor=None, include_imported=False):
        async with self.client() as client:
            result=self.checked_response(await client.get(self.base+'/strategy-studio/options/v1/local-selections',
                params={'limit':limit,**({'cursor':cursor} if cursor else {})}))
        identities=[item['selection_id'] for item in result['items']]
        imported={}
        if identities:
            params=dict(subject=subject,**{'id'+str(i):identity for i,identity in enumerate(identities)})
            markers=','.join(':id'+str(i) for i in range(len(identities)))
            async with self.repository.sessions() as session:
                rows=(await session.execute("""SELECT i.import_id,i.status,s.selection_id FROM option_local_import i
                    JOIN JSON_TABLE(i.payload,'$.bundle.selections[*]' COLUMNS(selection_id VARCHAR(128) PATH '$.selection_id')) s
                    WHERE i.subject=:subject AND s.selection_id IN ("""+markers+") ORDER BY i.created_at DESC",params)).mappings().all()
            for row in rows: imported.setdefault(row['selection_id'],dict(row))
        for item in result['items']:
            retained=imported.get(item['selection_id'])
            item.update(imported=retained is not None,import_id=retained['import_id'] if retained else None)
        if not include_imported:
            result['items'] = [item for item in result['items'] if not item['imported']]
        return result

    async def reference(self, import_id, subject):
        # Opening a packet reads its immutable Cloud snapshot, never current
        # quotes and never another Local user's packet or Cloud account.
        packet = await self.importer.get(import_id, subject)
        selections = packet['bundle']['selections']
        items = []
        async with self.client() as client:
            for selection in selections:
                quotes = []
                for leg in selection['legs']:
                    path = '/strategy-studio/options/v1/snapshots/' + quote(selection['snapshot_id'], safe='') + '/contracts/' + quote(leg['contract']['contract_id'], safe='')
                    detail = self.checked_response(await client.get(self.base + path))
                    quotes.append(dict(contract_id=leg['contract']['contract_id'], **{key: detail['quote'].get(key) for key in ('bid', 'ask', 'quote_at')}))
                items.append(dict(selection_id=selection['selection_id'], quotes=quotes))
        return dict(items=items)

    async def import_selection(self, selection_id, subject):
        if self.importer is None:
            raise OptionDomainError('EXCHANGE_UNCONFIGURED','Local signed-selection receiver is not configured.',status=503)
        audience=self.importer.verifier.audience
        async with self.client(timeout=httpx.Timeout(30,read=60)) as client:
            prepared=self.checked_response(await client.post(self.base+'/strategy-studio/options/v1/local-selections/'+selection_id+'/import',
                json=dict(instance_id=audience.instance_id,environment=audience.environment)))
            bundle_id=prepared['resource_id']
            details=self.checked_response(await client.get(self.base+'/strategy-studio/options/v1/bundles/'+bundle_id))
            if details['state']!='AVAILABLE':
                # Durable signing-state notifications; never poll Cloud lists.
                async with client.stream('GET',self.base+'/strategy-studio/options/v1/events',
                    headers={'Accept':'text/event-stream'},
                    params=dict(resource_type='BUNDLE',resource_id=bundle_id,after_version=0)) as stream:
                    if stream.is_error:
                        await stream.aread(); self.checked_response(stream)
                    async for line in stream.aiter_lines():
                        if not line.startswith('data: '): continue
                        state=json.loads(line[6:])['payload_summary']
                        if state['state']=='AVAILABLE': break
                        if state['state'] in {'FAILED','REVOKED','EXPIRED'}:
                            raise OptionDomainError(state.get('error_code') or 'BUNDLE_UNAVAILABLE','Research import signing did not complete.',status=409)
            envelope=self.checked_response(await client.get(self.base+'/strategy-studio/options/v1/bundles/'+bundle_id+'/download'))
        return await self.importer.receive(ReceiveImport(envelope=SelectionEnvelope.model_validate(envelope)),subject,
            'cloud-selection-'+digest([audience.instance_id,audience.environment,selection_id]))
