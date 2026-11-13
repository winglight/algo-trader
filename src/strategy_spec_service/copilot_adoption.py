"""Native, idempotent adoption of reviewed Copilot SPEC versions; never deploys."""
import asyncio
import hashlib
import json
import time
from fastapi import APIRouter,Depends,HTTPException,Request
from pydantic import BaseModel,ConfigDict,Field
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.product_access import ProductAccess
from ati_shared_sdk.common.product_grants import ProductGrantError
from ati_shared_sdk.common.schemas import StrategySpecDocument,compute_strategy_spec_hash
from .schemas import StrategySpecCreateFromSpecRequest

router=APIRouter(tags=['copilot-adoption'])

SCHEMA='''CREATE TABLE IF NOT EXISTS strategy_copilot_adoptions (
 operation_id CHAR(64) PRIMARY KEY, owner CHAR(64) NOT NULL, candidate_id VARCHAR(64) NOT NULL,
 candidate_version INT NOT NULL, request_hash CHAR(64) NOT NULL, version_hash CHAR(64) NOT NULL,
 state VARCHAR(32) NOT NULL, receipt_json LONGTEXT, created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL,
 UNIQUE KEY native_copilot_version (owner,candidate_id,candidate_version))'''


class AdoptCandidate(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    request_id:str=Field(alias='requestId',min_length=1,max_length=128)
    candidate_id:str=Field(alias='candidateId',pattern=r'^[0-9a-f]{32}$')
    version:int=Field(ge=1)
    version_hash:str=Field(alias='versionHash',pattern=r'^[0-9a-f]{64}$')
    normalized_spec:StrategySpecDocument=Field(alias='normalizedSpec')
    product_binding:dict[str,str]=Field(alias='productBinding')


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)


class NativeCandidateAdopter:
    def __init__(self,service):
        self.service,self.repository=service,service.repository

    async def _row(self,session,sql,params=()):
        rows=await self.repository._consume(await session.execute(sql,params),many=False)
        return rows[0] if rows else None

    async def adopt(self,payload,username):
        spec=payload.normalized_spec
        spec_hash=compute_strategy_spec_hash(spec)
        if not spec.metadata.name.strip() or spec.metadata.name!=spec.metadata.name.strip() or spec.metadata.tags!=[item.strip() for item in spec.metadata.tags if item.strip()]:
            raise HTTPException(422,detail={'code':'COPILOT_SPEC_METADATA_NOT_NORMALIZED'})
        if spec.spec_hash!=spec_hash:
            raise HTTPException(409,detail={'code':'COPILOT_SPEC_HASH_CHANGED'})
        if spec.code_injection_spec.plugins or any(any(word in node.type.lower() for word in ('coded','python')) for node in spec.stage_graph_spec.nodes):
            raise HTTPException(422,detail={'code':'COPILOT_EXECUTABLE_CODE_UNSUPPORTED'})
        # All package creation still traverses native validation below.
        owner=hashlib.sha256(username.encode()).hexdigest()
        operation=hashlib.sha256(canonical([username,payload.request_id]).encode()).hexdigest()
        request_document=payload.model_dump(mode='json',by_alias=True,exclude={'request_id','product_binding'})
        # Preserve pre-usage pending adoption identities across additive schema upgrades.
        metadata=request_document.get('normalizedSpec',{}).get('metadata',{})
        if request_document.get('normalizedSpec', {}).get('screenerStrategySpec') is None:
            request_document['normalizedSpec'].pop('screenerStrategySpec', None)
        if metadata.get('usage') is None:
            metadata.pop('usage',None)
        request_hash=hashlib.sha256(canonical(request_document).encode()).hexdigest()
        package_key='copilot-'+owner[:16]+'-'+payload.candidate_id
        version_label='candidate-v'+str(payload.version)
        lock='copilot_'+hashlib.sha256(canonical([owner,payload.candidate_id,payload.version]).encode()).hexdigest()[:56]
        await self.repository.execute(SCHEMA)
        async with self.repository.session_factory() as session:
            claimed=await self._row(session,'SELECT GET_LOCK(?,0) AS acquired',(lock,))
            if not claimed or claimed['acquired']!=1:
                raise HTTPException(409,detail={'code':'COPILOT_ADOPTION_IN_PROGRESS'})
            try:
                prior=await self._row(session,'SELECT * FROM strategy_copilot_adoptions WHERE operation_id=? OR (owner=? AND candidate_id=? AND candidate_version=?)',
                    (operation,owner,payload.candidate_id,payload.version))
                if prior and prior['request_hash']!=request_hash:
                    raise HTTPException(409,detail={'code':'IDEMPOTENCY_CONFLICT'})
                if prior and prior['state']=='completed':
                    return json.loads(prior['receipt_json'])
                if prior:
                    operation=prior['operation_id']
                else:
                    # Commit the native intent before package creation, whose
                    # repository owns its own transactions and encryption.
                    try:
                        await self.repository.execute('INSERT INTO strategy_copilot_adoptions (operation_id,owner,candidate_id,candidate_version,request_hash,version_hash,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                            (operation,owner,payload.candidate_id,payload.version,request_hash,payload.version_hash,'pending',time.time(),time.time()))
                    except Exception:
                        collision=await self.repository.fetch_one('SELECT request_hash FROM strategy_copilot_adoptions WHERE operation_id=?',(operation,))
                        if collision is not None and collision['request_hash']!=request_hash:
                            raise HTTPException(409,detail={'code':'IDEMPOTENCY_CONFLICT'}) from None
                        raise
                current=await self.repository.fetch_one('''SELECT p.id AS package_id,v.id AS version_id,v.spec_hash FROM strategy_packages p
                    JOIN strategy_package_versions v ON v.package_id=p.id WHERE p.package_key=? AND v.version_label=?''',(package_key,version_label))
                if current is None:
                    try:
                        await self.service.create_package_from_spec(StrategySpecCreateFromSpecRequest(packageKey=package_key,versionLabel=version_label,
                            name=spec.metadata.name,tags=spec.metadata.tags,normalizedSpec=spec,overwriteExisting=False,
                            description=spec.screener_strategy_spec.description if spec.screener_strategy_spec else None,
                            compiledSpec=dict(copilotCandidateId=payload.candidate_id,copilotVersion=payload.version,copilotVersionHash=payload.version_hash)))
                    except Exception:
                        await self.repository.execute("UPDATE strategy_copilot_adoptions SET state='outcome_unknown',updated_at=? WHERE operation_id=?",(time.time(),operation))
                        raise HTTPException(503,detail={'code':'COPILOT_ADOPTION_OUTCOME_UNKNOWN','candidateId':payload.candidate_id,'version':payload.version}) from None
                    current=await self.repository.fetch_one('''SELECT p.id AS package_id,v.id AS version_id,v.spec_hash FROM strategy_packages p
                        JOIN strategy_package_versions v ON v.package_id=p.id WHERE p.package_key=? AND v.version_label=?''',(package_key,version_label))
                if current is None or current['spec_hash']!=spec_hash:
                    raise HTTPException(409,detail={'code':'COPILOT_NATIVE_VERSION_CONFLICT'})
                receipt=dict(candidateId=payload.candidate_id,candidateVersion=payload.version,versionHash=payload.version_hash,
                    packageId=current['package_id'],versionId=current['version_id'],packageKey=package_key,versionLabel=version_label,
                    specHash=spec_hash,origin='LOCAL_USER',deploymentCreated=False,executionAuthority=False)
                await self.repository.execute("UPDATE strategy_copilot_adoptions SET state='completed',receipt_json=?,updated_at=? WHERE operation_id=?",(canonical(receipt),time.time(),operation))
                return receipt
            finally:
                await session.execute('SELECT RELEASE_LOCK(?)',(lock,))


@router.post('/spec/copilot/adoptions')
async def adopt(request:Request,payload:AdoptCandidate,user=Depends(get_current_user)):
    authority=getattr(request.app.state,'copilot_product_access',None)
    if authority is None:
        authority=request.app.state.copilot_product_access=ProductAccess()
    try:
        claims=await asyncio.to_thread(authority.require,'copilot')
    except ProductGrantError as error:
        raise HTTPException(403,detail={'code':str(error)}) from None
    fields=('installationId','environmentId','tenantId','userId','leaseId','bindingGeneration')
    if payload.product_binding!={field:claims[field] for field in fields}:
        raise HTTPException(403,detail={'code':'PRODUCT_GRANT_BINDING_CHANGED'})
    return await NativeCandidateAdopter(request.app.state.strategy_spec_service).adopt(payload,user.username)
