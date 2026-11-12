"""Frozen native facts for tools-off assessment; no caller facts or account choice."""
import asyncio
from datetime import datetime,timezone
import json
from decimal import Decimal,InvalidOperation
import httpx
from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.copilot_assessments import canonical,digest
from .context import parse_time


class AssessmentEvidence:
    def __init__(self,resolve_url,jwt_secret,*,transport=None,clock=lambda:datetime.now(timezone.utc)):
        self.resolve_url,self.jwt_secret,self.transport,self.clock=resolve_url,jwt_secret,transport,clock

    async def capture(self,subject,ttl):
        payload=json.loads(subject['payload_json']);symbol=payload.get('instrument')
        now=self.clock();parts=[];missing=[];deadlines=[subject['created_at']+ttl]
        def part(kind,data):
            version=digest(data);parts.append(dict(id=kind+':'+version,kind=kind,source='native-owner' if kind=='subject' else kind.split('.')[0],payloadHash=version,data=data))
        part('subject',dict(eventId=subject['event_id'],subjectId=subject['subject_id'],subjectVersion=subject['subject_version'],assetClass=subject['asset_class'],payload=payload))
        if subject['asset_class']=='OPTIONS':
            owner=payload.get('ownerEvidence')
            times=owner.get('sourceTimes') if isinstance(owner,dict) else None
            stamps=[parse_time(value) for value in times] if isinstance(times,list) and 1<=len(times)<=16 else []
            if subject['source_role']!='risk' or not stamps or any(stamp is None or not 0<=(now-stamp).total_seconds()<=ttl for stamp in stamps):missing.append('OPTIONS_NATIVE_RISK_EVIDENCE_REQUIRED')
            else:
                deadlines.extend(stamp.timestamp()+ttl for stamp in stamps);part('options.risk',owner)
        if not isinstance(symbol,str) or not 1<=len(symbol)<=64:
            missing.append('NATIVE_INSTRUMENT_MISSING')
        else:
            base=await self.resolve_url()
            if not base:missing.append('NATIVE_CONTEXT_UNAVAILABLE')
            else:
                token=create_access_token('system:'+subject['source_role'],secret=self.jwt_secret,expire_minutes=1,roles=['admin'])
                paths=[('market.price','/market/price/latest',{'symbol':symbol}),('account.summary','/account/summary',{}),('account.positions','/account/positions',{}),('risk.rules','/risk/rules',{})]
                async with httpx.AsyncClient(base_url=base,transport=self.transport,timeout=10,trust_env=False,headers={'Authorization':'Bearer '+token}) as client:
                    async def read(kind,path,params):
                        async with client.stream('GET',path,params=params) as response:
                            if response.status_code!=200 or response.headers.get('x-account-service-status'):raise ValueError()
                            raw=bytearray()
                            async for chunk in response.aiter_bytes():
                                raw.extend(chunk)
                                if len(raw)>128000:raise ValueError()
                            value=json.loads(raw)
                            if not isinstance(value,dict):raise ValueError()
                            return value
                    replies=await asyncio.gather(*(read(*entry) for entry in paths),return_exceptions=True)
                accounts=[]
                for (kind,_,_),value in zip(paths,replies):
                    if isinstance(value,BaseException):missing.append(kind.upper().replace('.','_')+'_UNAVAILABLE');continue
                    if kind=='market.price':
                        try:
                            price=Decimal(str(value.get('price')))
                            if not price.is_finite() or price<=0:raise ValueError()
                        except (ValueError,InvalidOperation):missing.append('NATIVE_PRICE_MISSING')
                        stamp=parse_time(value.get('timestamp'))
                    elif kind.startswith('account.'):
                        if not isinstance(value.get('account'),str) or not value['account']:missing.append('NATIVE_ACCOUNT_UNKNOWN')
                        else:accounts.append(value['account'])
                        stamp=parse_time(value.get('updated_at'))
                    else:stamp=None
                    if kind!='risk.rules' and (stamp is None or not 0<=(self.clock()-stamp).total_seconds()<=ttl):
                        missing.append(kind.upper().replace('.','_')+'_STALE_OR_UNKNOWN')
                    if stamp:deadlines.append(stamp.timestamp()+ttl)
                    part(kind,value)
                if len(set(accounts))>1:missing.append('NATIVE_ACCOUNT_BINDING_CHANGED')
        missing=sorted(set(missing))
        def material(part):
            data=part['data']
            if part['kind']=='market.price':return {key:value for key,value in data.items() if key not in {'timestamp','observed_at'}}
            if part['kind'].startswith('account.'):return {key:value for key,value in data.items() if key!='updated_at'}
            return data
        return dict(schema='ati.copilot.assessment-evidence/1',scope=dict(instrument=symbol),parts=parts,missingInputs=missing,
            evidenceVersion=digest([(part['kind'],digest(material(part))) for part in parts]),capturedAt=now.isoformat(),validUntil=min(deadlines),atomicSnapshot=False,executionAuthority=False)
