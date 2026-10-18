"""Explicit owner-scoped installation and application to the next draft only."""
from copy import deepcopy
from pydantic import Field, ValidationError
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import require, OptionDomainError
from ati_shared_sdk.common.options.models import TemplatePin, OptionExecutionSpec
from ati_shared_sdk.common.options.policy_templates import EDITABLE, require_execution_template
from ati_shared_sdk.common.options.template_exchange import TemplateEnvelope, TemplatePackage, verify_template_package
from .repository import checked, row, wire

class InstallTemplate(EvidenceModel):
    envelope: TemplateEnvelope

class ApplyInstalledTemplate(EvidenceModel):
    expected_version: int = Field(ge=1)
    pin: TemplatePin
    parameters: dict[str,str|int|bool|None] = Field(default_factory=dict,max_length=30)

async def installed_definition(repository,subject,pin,session=None):
    async def read(connection):
        saved=await row(connection,'SELECT payload,payload_hash FROM option_local_template WHERE subject=:subject AND template_id=:id AND version=:version',
            dict(subject=subject,id=pin['template_id'],version=pin['version']))
        if saved is None:
            raise OptionDomainError('TEMPLATE_NOT_INSTALLED','Install the exact template version first.',status=404)
        package=TemplatePackage.model_validate(checked(saved['payload'],saved['payload_hash']))
        require(package.pin()==pin,'TEMPLATE_HASH_MISMATCH','Installed definition differs from the requested pin.')
        return package
    if session is not None:return await read(session)
    async with repository.sessions() as connection:return await read(connection)

async def install_template(service,request,subject,command_id):
    body=request.model_dump(mode='json');identity=digest([subject,command_id]);repository=service.repository
    async with repository.sessions() as session:
        prior=await row(session,'SELECT * FROM option_local_template_install WHERE operation_id=:id',dict(id=identity))
        if prior and prior['receipt'] is not None:
            require(prior['subject']==subject and prior['request_hash']==digest(body),'IDEMPOTENCY_CONFLICT','Install command already has different content.')
            return checked(prior['receipt'],prior['receipt_hash'])
    verifier=getattr(service.imports,'verifier',None)
    package=verify_template_package(request.envelope,verifier)
    # The distribution remains bound to the configured environment and signing
    # audience; it does not inherit broker execution or certification authority.
    pin=package.pin();payload=package.model_dump(mode='json',by_alias=True)
    require(pin['template_id']!='T01' and not pin['template_id'].startswith('local-release:'),
        'TEMPLATE_ID_RESERVED','Built-in release identities cannot be replaced.')
    async with repository.sessions() as session:
        await session.execute('''INSERT INTO option_local_template_install
            (operation_id,request_hash,jti,subject) VALUES (:id,:hash,:jti,:subject)
            ON DUPLICATE KEY UPDATE operation_id=operation_id''',dict(id=identity,hash=digest(body),jti=digest([package.iss,package.jti]),subject=subject))
        prior=await row(session,'SELECT * FROM option_local_template_install WHERE operation_id=:id FOR UPDATE',dict(id=identity))
        require(prior is not None and prior['subject']==subject and prior['request_hash']==digest(body),
            'TEMPLATE_PACKAGE_REPLAY','This package was already consumed by another install command.')
        if prior['receipt'] is not None:return checked(prior['receipt'],prior['receipt_hash'])
        await session.execute('''INSERT INTO option_local_template (subject,template_id,version,payload,payload_hash,source_envelope,source_envelope_hash)
            VALUES (:subject,:id,:version,:payload,:hash,:envelope,:envelope_hash) ON DUPLICATE KEY UPDATE template_id=template_id''',
            dict(subject=subject,id=package.template_id,version=package.version,payload=wire(payload),hash=digest(payload),envelope=wire(body['envelope']),envelope_hash=digest(body['envelope'])))
        stored=await installed_definition(repository,subject,pin,session)
        require(stored.definition.model_dump(mode='json',by_alias=True)==payload['definition'],
            'TEMPLATE_HASH_MISMATCH','Installed versions are immutable.')
        result=dict(**pin,name=package.name,status='INSTALLED',certification=stored.certification,
            installed_at=utc_string(await repository.now(session)),changes_confirmed_plans=False)
        await session.execute('UPDATE option_local_template_install SET receipt=:receipt,receipt_hash=:hash WHERE operation_id=:id',
            dict(id=identity,receipt=wire(result),hash=digest(result)))
        await repository.events.append(session,subject=subject,aggregate_type='Template',aggregate_id=package.template_id,
            aggregate_version=package.version,target=None,event_type='template.installed',command_id=command_id,payload=result)
        return result

async def apply_template(service,basket_id,request,subject,command_id):
    body=request.model_dump(mode='json');repository=service.repository
    current=await repository.read(basket_id,subject)
    from ati_shared_sdk.common.options.models import ExecutionTarget
    await service.guard.guard(ExecutionTarget.model_validate(current['execution_target']))
    async with repository.sessions() as session:
        basket=await repository.basket(session,basket_id,subject,lock=True)
        prior=await repository.previous(session,basket_id,subject,command_id,'APPLY_TEMPLATE',body)
        if prior:return prior
        repository.version(basket,request.expected_version)
        require(await row(session,'SELECT round_id FROM option_local_round WHERE active_basket_id=:id',dict(id=basket_id)) is None,
            'ROUND_ACTIVE','A running round retains its frozen plan.')
        saved=await row(session,'SELECT * FROM option_local_draft WHERE basket_id=:id',dict(id=basket_id))
        require(saved is not None,'PLAN_DRAFT_REQUIRED','Save preferences for the next plan first.')
        draft=checked(saved['payload'],saved['payload_hash']);spec=deepcopy(draft['spec'])
        require(spec['plan_version']==basket['plan_version']+1,'PLAN_DRAFT_REQUIRED','Save preferences for the next plan first.')
        pin=body['pin'];package=await installed_definition(repository,subject,pin,session)
        require_execution_template(package.definition)
        if pin['kind']=='PRICING' and package.definition.algorithm_version=='model-pricing/1':
            require(draft.get('model_policy') is not None, 'MODEL_POLICY_REQUIRED',
                'Save the model target and fixed entry terms before applying this template.')
        require(package.environment==spec['execution_target']['environment'],'EXCHANGE_AUDIENCE_MISMATCH','Template environment differs from the plan.')
        require({leg['contract']['underlying'] for leg in spec['legs']}<=set(package.definition.underlying_scope),
            'TEMPLATE_SCOPE_MISMATCH','Plan underlying is outside the installed template scope.')
        definition=package.definition.model_dump(mode='json',by_alias=True)
        allowed=set(definition['editable_parameters']) & EDITABLE[pin['kind']]
        require(set(request.parameters)<=allowed,'PARAMETER_NOT_EDITABLE','Only template-declared parameter overrides are allowed.')
        defaults=deepcopy(definition['defaults'])
        for path,value in request.parameters.items():
            parent=defaults;parts=path.split('.')
            for part in parts[:-1]:parent=parent[part]
            parent[parts[-1]]=value
        for field in ['order_policy','entry_policy','exit_policy']:
            if field in defaults:spec[field]=defaults[field]
        spec['template_pins']=[value for value in spec['template_pins'] if value['kind']!=pin['kind']]+[pin]
        try:spec=OptionExecutionSpec.model_validate(spec).model_dump(mode='json')
        except ValidationError as exc:
            raise OptionDomainError('TEMPLATE_PARAMETERS_INVALID','Template defaults or overrides do not form a valid execution draft.') from exc
        draft={key:value for key,value in draft.items() if key not in {'adopted_proposal_id','adopted_variant_id','price_layers'}}
        result={**draft,'spec':spec,'resource_version':request.expected_version+1}
        if 'adverse_buffer' in defaults:result['adverse_buffer']=defaults['adverse_buffer']
        if result.get('model_policy'):
            from ati_shared_sdk.common.options.model_entry import MODEL_ENTRY_VERSION
            from ati_shared_sdk.common.options.contract import content_hash
            if pin['kind']=='PRICING' and package.definition.algorithm_version=='quote-boundary/1':
                result.pop('model_policy',None);result.pop('model_adoption_review',None)
                if result['spec']['algorithm_versions']['entry']==MODEL_ENTRY_VERSION:
                    result['spec']['algorithm_versions']['entry']='option-entry-1.0.0'
            else:
                result['model_policy']={**result['model_policy'],'spec_hash':content_hash('OptionExecutionSpec',result['spec'])}
                result.pop('model_adoption_review',None)
        # Validate the full draft and retain immutable origin/policies. It must
        # subsequently be valued, reviewed, confirmed and started explicitly.
        from .proposals import SaveDraft
        SaveDraft.model_validate({key:result[key] for key in SaveDraft.model_fields if key in result})
        await service.proposals._draft(session,basket_id,result)
        await repository.receipt(session,basket_id,subject,command_id,'APPLY_TEMPLATE',body,result)
        return result
