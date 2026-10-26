"""Bound-account research cards and explicit idempotent Local draft imports."""
import json
import asyncio
from decimal import localcontext
from contextlib import asynccontextmanager
from urllib.parse import quote
from urllib.parse import urlparse

import httpx

from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exchange import SelectionDelivery
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest
from ati_shared_sdk.common.license_state import ATI_LOCAL_RUNTIME_USER_AGENT
from .imports import LocalImportService, ReceiveImport, cloud_delivery_reader


def retained_reference_net(raw_legs, quotes):
    """Display retained crossing references; this never creates an order price."""
    from ati_shared_sdk.common.options.economics import signed_net
    from ati_shared_sdk.common.options.models import EconomicLeg
    legs=[EconomicLeg.model_validate(leg) for leg in raw_legs]
    prices={}
    for leg in legs:
        q=next((q for q in quotes if (q.get('contract_id') or q.get('canonical_id'))==leg.contract.contract_id),None)
        if q is None or q.get('bid') is None or q.get('ask') is None:
            return None
        try:
            bid,ask=decimal_value(q['bid']),decimal_value(q['ask'])
        except OptionDomainError:
            return None
        if not 0<=bid<=ask or ask<=0:
            return None
        prices[leg.contract.contract_id]=q['ask'] if leg.ratio>0 else q['bid']
    return decimal_string(signed_net(legs,prices))


class OptionsCloudCatalog:
    def __init__(self, repository, importer, headers):
        self.repository, self.importer = repository, importer
        self.binding = {key: headers.get('x-ati-local-' + key, '')
            for key in ('instance-id', 'cloud-user-id', 'cloud-tenant-id')}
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
        hidden, archived = 0, 0
        async with self.client() as client:
            # Local import filtering happens after Cloud pagination. Skip an
            # entirely hidden page so it does not masquerade as an empty catalog.
            # Bound each read; retain the native cursor if more work remains.
            seen = {cursor}
            for _ in range(5):
                result=self.checked_response(await client.get(self.base+'/strategy-studio/options/v1/local-selections',
                    params={'limit':limit,**({'cursor':cursor} if cursor else {})}))
                imported = await self.imported_selections(subject, result['items'])
                for item in result['items']:
                    retained=imported.get(item['selection_id'])
                    item.update(imported=retained is not None, import_id=retained['import_id'] if retained else None,
                        local_basket_id=retained.get('basket_id') if retained else None,
                        local_basket_status=retained.get('basket_status') if retained else None)
                if not include_imported:
                    excluded = [item for item in result['items'] if item['imported']]
                    hidden += len(excluded)
                    archived += sum(item['local_basket_status']=='ARCHIVED' for item in excluded)
                    result['items'] = [item for item in result['items'] if not item['imported']]
                cursor = result.get('next_cursor')
                if result['items'] or not cursor or include_imported:
                    break
                require(cursor not in seen, 'CLOUD_CURSOR_INVALID', 'Cloud returned a repeated catalog cursor.')
                seen.add(cursor)
        result.update(hidden_imported_count=hidden, hidden_archived_count=archived)
        return result

    async def imported_selections(self, subject, items):
        identities=[item['selection_id'] for item in items]
        imported={}
        if identities:
            params=dict(subject=subject,**{'id'+str(i):identity for i,identity in enumerate(identities)})
            markers=','.join(':id'+str(i) for i in range(len(identities)))
            async with self.repository.sessions() as session:
                rows=(await session.execute("""SELECT i.import_id,i.status,s.selection_id,b.basket_id,b.status AS basket_status FROM option_local_import i
                    JOIN JSON_TABLE(i.payload,'$.bundle.selections[*]' COLUMNS(selection_id VARCHAR(128) PATH '$.selection_id')) s
                    LEFT JOIN option_local_origin o ON
                        JSON_UNQUOTE(JSON_EXTRACT(o.payload,'$.selection.selection_id'))=s.selection_id
                        AND JSON_UNQUOTE(JSON_EXTRACT(o.payload,'$.issuer'))=JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.iss'))
                    LEFT JOIN option_local_basket b ON b.basket_id=o.basket_id AND b.subject=i.subject
                    WHERE i.subject=:subject AND s.selection_id IN ("""+markers+") ORDER BY i.created_at DESC",params)).mappings().all()
            for row in rows: imported.setdefault(row['selection_id'],dict(row))
        return imported

    async def reference(self, import_id, subject):
        # Frozen bid/ask needs the native list, not contract_detail: that route
        # also reads underlying/model inputs and prices a full contract model.
        packet = await self.importer.get(import_id, subject)
        selections = packet['bundle']['selections']
        reviews={item['selection_id']:item for item in (packet.get('review') or {}).get('items',[])}
        key = lambda selection, leg: (selection['snapshot_id'], leg['contract']['expiry'], leg['contract']['right'])
        groups = {}
        for selection in selections:
            for leg in selection['legs']:
                groups.setdefault(key(selection, leg), set()).add(leg['contract']['contract_id'])
        items = []
        async with self.client() as client:
            slots = asyncio.Semaphore(4)
            async def read_group(scope, wanted):
                snapshot, expiry, right = scope
                path = '/strategy-studio/options/v1/snapshots/' + quote(snapshot, safe='') + '/contracts'
                found, cursor, seen = {}, None, set()
                while wanted - found.keys():
                    params = dict(expiry=expiry, right=right, limit=200)
                    if cursor is not None:
                        params['cursor'] = cursor
                    async with slots:
                        page = self.checked_response(await client.get(self.base + path, params=params))
                    require(isinstance(page, dict) and isinstance(page.get('items'), list)
                        and all(isinstance(record, dict) for record in page['items']),
                        'CLOUD_REFERENCE_RESPONSE_INVALID', 'Frozen contract page is malformed.')
                    for record in page['items']:
                        identity = record.get('contract_id')
                        if identity in wanted:
                            require(record.get('expiry') == expiry and record.get('right') == right,
                                'CLOUD_REFERENCE_RESPONSE_INVALID', 'Frozen contract page differs from the requested scope.')
                            require(record.get('quote_at') is not None, 'SNAPSHOT_QUOTE_MISSING',
                                'Contract has no retained native quote in this research snapshot.')
                            found[identity] = {field: record.get(field) for field in ('contract_id', 'bid', 'ask', 'quote_at')}
                    if not wanted - found.keys():
                        break
                    cursor = page.get('next_cursor')
                    require(cursor is not None, 'OBJECT_NOT_FOUND', 'Contract is not in the selected complete snapshot.')
                    require(isinstance(cursor, str) and cursor and cursor not in seen,
                        'CLOUD_CURSOR_INVALID', 'Frozen contract pagination did not advance.')
                    seen.add(cursor)
                return found
            tasks = [asyncio.create_task(read_group(scope, wanted)) for scope, wanted in groups.items()]
            try:
                pages = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            quotes_by_scope = dict(zip(groups, pages))
            for selection in selections:
                quotes = [quotes_by_scope[key(selection, leg)][leg['contract']['contract_id']] for leg in selection['legs']]
                cloud=retained_reference_net(selection['legs'],quotes)
                local=retained_reference_net(selection['legs'],(reviews.get(selection['selection_id'],{}).get('quotes') or {}).get('quotes',[]))
                with localcontext() as context:
                    context.prec=160
                    difference=decimal_string(decimal_value(local)-decimal_value(cloud)) if cloud is not None and local is not None else None
                items.append(dict(selection_id=selection['selection_id'], quotes=quotes,
                    cloud_entry_signed_price=cloud,local_review_entry_signed_price=local,difference_signed_price=difference,
                    price_basis='RETAINED_REFERENCE_ONLY'))
        return dict(items=items)

    async def import_selection(self, selection_id, subject):
        if self.importer is None:
            raise OptionDomainError('EXCHANGE_UNCONFIGURED','Local definition receiver is not configured.',status=503)
        importer = self.importer
        async with self.client(timeout=httpx.Timeout(30,read=60)) as client:
            importer = await self.bound_importer(client)
            audience=importer.reader.audience
            prepared=self.checked_response(await client.post(self.base+'/strategy-studio/options/v1/local-selections/'+selection_id+'/import',
                json=dict(instance_id=audience.instance_id,environment=audience.environment)))
            bundle_id=prepared['resource_id']
            details=self.checked_response(await client.get(self.base+'/strategy-studio/options/v1/bundles/'+bundle_id))
            if details['state']!='AVAILABLE':
                # Durable preparation-state notifications; never poll Cloud lists.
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
                            raise OptionDomainError(state.get('error_code') or 'BUNDLE_UNAVAILABLE','Research definition preparation did not complete.',status=409)
            delivery=self.checked_response(await client.get(self.base+'/strategy-studio/options/v1/bundles/'+bundle_id+'/download'))
        return await importer.receive(ReceiveImport(delivery=SelectionDelivery.model_validate(delivery)),subject,
            'cloud-selection-'+digest([audience.instance_id,audience.environment,selection_id]))

    async def bound_importer(self, client):
        """Use only account metadata fetched through this request's bound Cloud session.

        Never install this account scope globally: another Local user, Cloud login or
        execution environment must obtain and verify its own current scope.
        """
        require(all(self.binding.values()), 'CLOUD_BINDING_REQUIRED',
            'Sign in to the bound Cloud account before importing research.')
        # Delivery scope belongs to the Cloud login and Local installation.
        # Importing economic legs must never establish a broker connection.
        environment = self.importer.import_environment
        scope = self.checked_response(await client.get(self.base+'/strategy-studio/options/v1/local-import-context',
            params=dict(instance_id=self.binding['instance-id'], environment=environment)))
        require((scope.get('instance_id'), scope.get('owner_user_id'), scope.get('tenant_id'), scope.get('environment')) ==
            (self.binding['instance-id'], self.binding['cloud-user-id'], self.binding['cloud-tenant-id'], environment),
            'CLOUD_BINDING_MISMATCH', 'Cloud import scope differs from the bound Cloud account or installation.')
        reader = cloud_delivery_reader(scope)
        return LocalImportService(self.repository, reader=reader, market=self.importer.market,
            guard=self.importer.guard, feed=self.importer.feed,
            cloud_scope={**scope, 'gateway_url': self.base}, import_environment=environment)
