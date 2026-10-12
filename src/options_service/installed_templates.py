"""Installed release rules and owner-visible immutable plan references."""
import base64
from ati_shared_sdk.common.options.canonical import utc_string,canonical_bytes,strict_json_loads,digest
from ati_shared_sdk.common.options.template_exchange import TemplatePackage
from ati_shared_sdk.common.options.errors import OptionDomainError,require
from .proposals import T01,T01_PIN
from .repository import row,wire,checked

async def references(session,subject,pin):
    return await row(session,"""SELECT COUNT(*) AS confirmed_versions,
        COALESCE(SUM(p.plan_id=b.current_plan_id),0) AS current_baskets
        FROM option_local_plan p JOIN option_local_basket b ON b.basket_id=p.basket_id
        WHERE b.subject=:subject AND JSON_CONTAINS(p.payload,:pin,'$.spec.template_pins')=1""",dict(subject=subject,pin=wire(pin)))

async def installed_templates(repository,subject,*,cursor=None,limit=50):
    scope=digest([subject,'installed-templates']);position=dict(id='',version=0)
    if cursor:
        try:
            position=strict_json_loads(base64.b64decode(cursor,altchars=b'-_',validate=True))
            require(isinstance(position,dict) and set(position)=={'scope','id','version'} and position['scope']==scope
                and isinstance(position['id'],str) and type(position['version']) is int
                and (position['version']>=1 if position['id'] else position['version']==0),
                'TEMPLATE_CURSOR_INVALID','Use the current owner template cursor.')
        except (ValueError,TypeError,KeyError) as exc:
            raise OptionDomainError('TEMPLATE_CURSOR_INVALID','Use the current owner template cursor.') from exc
    page_size = limit - int(not cursor)
    async with repository.sessions() as session:
        packages=(await session.execute('''SELECT template_id,version,payload,payload_hash FROM option_local_template
            WHERE subject=:subject AND (template_id>:id OR template_id=:id AND version>:version)
            ORDER BY template_id,version LIMIT :limit''',dict(subject=subject,id=position['id'],version=position['version'],limit=page_size+1))).mappings().all()
        items=[]
        if not cursor:items.append(dict(**T01_PIN,name='报价边界定价',algorithm=T01['algorithm'],source='LOCAL_RELEASE',
            status='INSTALLED',references=await references(session,subject,T01_PIN)))
        for saved in packages[:page_size]:
            package=TemplatePackage.model_validate(checked(saved['payload'],saved['payload_hash']));pin=package.pin()
            items.append(dict(**pin,name=package.name,algorithm=package.definition.algorithm_version,source='SIGNED_PACKAGE',
                execution_available=package.definition.algorithm_version!='model-pricing/1',
                model_kind=package.definition.defaults.proposal_kind if package.definition.algorithm_version=='model-pricing/1' else None,
                reason_codes=['MODEL_NOT_CERTIFIED_FOR_ENTRY'] if package.definition.algorithm_version=='model-pricing/1' else [],
                status='INSTALLED',certification=package.certification,references=await references(session,subject,pin)))
        now=utc_string(await repository.now(session))
    anchor = dict(id=packages[page_size-1]['template_id'],version=packages[page_size-1]['version']) if len(packages)>page_size and page_size else position
    next_cursor=base64.urlsafe_b64encode(canonical_bytes(dict(**anchor,scope=scope))).decode() if len(packages)>page_size else None
    return dict(items=items,as_of=now,next_cursor=next_cursor)

async def template_detail(repository,subject,template_id,version):
    if (template_id,version)==(T01_PIN['template_id'],T01_PIN['version']):
        return dict(**T01_PIN,name='报价边界定价',definition=T01,source='LOCAL_RELEASE',status='INSTALLED',
            required_inputs=['EXACT_CONTRACTS','EXECUTABLE_BID_ASK','NATIVE_NET_TICK','ACCOUNT_PERMISSIONS','RISK_AND_CALENDAR'],changes_confirmed_plans=False)
    async with repository.sessions() as session:
        saved=await row(session,'SELECT payload,payload_hash FROM option_local_template WHERE subject=:subject AND template_id=:id AND version=:version',dict(subject=subject,id=template_id,version=version))
    if saved is None:raise OptionDomainError('TEMPLATE_NOT_INSTALLED','The exact template version is not installed.',status=404)
    package=TemplatePackage.model_validate(checked(saved['payload'],saved['payload_hash']))
    return dict(**package.pin(),name=package.name,definition=package.definition.model_dump(mode='json',by_alias=True),source='SIGNED_PACKAGE',
        execution_available=package.definition.algorithm_version!='model-pricing/1',
                model_kind=package.definition.defaults.proposal_kind if package.definition.algorithm_version=='model-pricing/1' else None,
        reason_codes=['MODEL_NOT_CERTIFIED_FOR_ENTRY'] if package.definition.algorithm_version=='model-pricing/1' else [],
        status='INSTALLED',certification=package.certification,required_inputs=package.definition.required_data,changes_confirmed_plans=False)
