"""Installed release rules and owner-visible immutable plan references."""
import base64
import csv
import io
from datetime import timezone
from typing import Literal
from ati_shared_sdk.common.options.canonical import utc_string,canonical_bytes,strict_json_loads,digest
from ati_shared_sdk.common.options.template_exchange import TemplatePackage
from ati_shared_sdk.common.options.policy_templates import SCHEMA_KINDS
from ati_shared_sdk.common.options.errors import OptionDomainError,require
from .proposals import T01,T01_PIN
from .repository import row,wire,checked
from .queries import ListOptions, validate_filters
from .list_exports import csv_cell


class TemplateQuery(ListOptions):
    kind: Literal['PRICING', 'TIMING', 'EXIT'] | None = None


def reference_conditions(query, pin, params):
    conditions = ['b.subject=:subject', "JSON_CONTAINS(p.payload,"+pin+",'$.spec.template_pins')=1"]
    for name in ('account_id', 'broker', 'environment'):
        value = getattr(query, name)
        if value is not None:
            conditions.append("JSON_UNQUOTE(JSON_EXTRACT(p.payload,'$.spec.execution_target."+name+"'))=:"+name)
            params[name] = value
    for name, column in (('basket_id', 'b.basket_id'), ('plan_id', 'p.plan_id'), ('plan_version', 'p.version')):
        value = getattr(query, name)
        if value is not None:
            conditions.append(column+'=:'+name)
            params[name] = value
    return 'EXISTS (SELECT 1 FROM option_local_plan p JOIN option_local_basket b ON b.basket_id=p.basket_id WHERE '+' AND '.join(conditions)+')'


async def template_records(repository, subject, query, *, export=False):
    validate_filters(query)
    filters = query.model_dump(mode='json', exclude={'cursor', 'limit'}, exclude_none=True)
    scope = digest([subject, 'installed-templates', filters])
    position = dict(id='', version=0)
    if query.cursor:
        try:
            position = strict_json_loads(base64.b64decode(query.cursor, altchars=b'-_', validate=True))
            require(isinstance(position, dict) and set(position)=={'scope','id','version'} and position['scope']==scope
                and isinstance(position['id'], str) and type(position['version']) is int
                and (position['version']>=1 if position['id'] else position['version']==0),
                'TEMPLATE_CURSOR_INVALID', 'Use the current owner and filter template cursor.')
        except (ValueError, TypeError, KeyError) as exc:
            raise OptionDomainError('TEMPLATE_CURSOR_INVALID', 'Use the current owner and filter template cursor.') from exc
    builtin = not query.cursor and query.template_id in {None, 'T01'} and query.template_version in {None, 1}
    builtin = builtin and query.kind in {None, 'PRICING'} and query.status in {None, 'INSTALLED'}
    # The release has no recorded installation date. Never invent one.
    builtin = builtin and query.from_date is None and query.to_date is None
    params = dict(subject=subject, id=position['id'], version=position['version'])
    conditions = ['t.subject=:subject', '(t.template_id>:id OR t.template_id=:id AND t.version>:version)']
    for name, column in (('template_id', 't.template_id'), ('template_version', 't.version')):
        if name in filters:
            conditions.append(column+'=:'+name)
            params[name] = filters[name]
    if query.kind:
        conditions.append("JSON_UNQUOTE(JSON_EXTRACT(t.payload,'$.definition.schema'))=:kind_schema")
        params['kind_schema'] = next(schema for schema,kind in SCHEMA_KINDS.items() if kind==query.kind)
    if query.status not in {None, 'INSTALLED'}:
        conditions.append('1=0')
    if query.underlying:
        conditions.append("JSON_CONTAINS(t.payload,:underlying_scope,'$.definition.underlying_scope')=1")
        params['underlying_scope'] = wire(query.underlying)
    for name, comparison in (('from_date', '>='), ('to_date', '<=')):
        if name in filters:
            conditions.append('DATE(t.installed_at)'+comparison+':'+name)
            params[name] = filters[name]
    linked = any(getattr(query, name) is not None for name in ('account_id','broker','environment','basket_id','plan_id','plan_version'))
    if linked:
        conditions.append(reference_conditions(query, "JSON_OBJECT('template_id',t.template_id,'version',t.version)", params))
    async with repository.sessions() as session:
        if builtin and linked:
            params['builtin_pin'] = wire(T01_PIN)
            match = await row(session, 'SELECT '+reference_conditions(query, ':builtin_pin', params)+' AS matched', params)
            builtin = bool(match['matched'])
        page_size = (10000 if export else query.limit) - int(builtin)
        params['limit'] = page_size + 1
        packages = (await session.execute('SELECT t.template_id,t.version,t.payload,t.payload_hash,t.installed_at AS created_at FROM option_local_template t WHERE '
            +' AND '.join(conditions)+' ORDER BY t.template_id,t.version LIMIT :limit', params)).mappings().all()
        require(not export or len(packages)<=page_size, 'EXPORT_TOO_LARGE', 'Narrow the export to at most 10000 records.')
        items = []
        if builtin:
            items.append(dict(**T01_PIN,name='报价边界定价',algorithm=T01['algorithm'],source='LOCAL_RELEASE',
                status='INSTALLED',created_at=None,references=await references(session,subject,T01_PIN)))
        for saved in packages[:page_size]:
            package=TemplatePackage.model_validate(checked(saved['payload'],saved['payload_hash']));pin=package.pin()
            items.append(dict(**pin,name=package.name,algorithm=package.definition.algorithm_version,source='SIGNED_PACKAGE',
                execution_available=package.definition.algorithm_version!='model-pricing/1',
                model_kind=package.definition.defaults.proposal_kind if package.definition.algorithm_version=='model-pricing/1' else None,
                reason_codes=['MODEL_NOT_CERTIFIED_FOR_ENTRY'] if package.definition.algorithm_version=='model-pricing/1' else [],
                status='INSTALLED',created_at=utc_string(saved['created_at'].replace(tzinfo=timezone.utc)),
                certification=package.certification,references=await references(session,subject,pin)))
        now=utc_string(await repository.now(session))
        head=await row(session,'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject',dict(subject=subject))
    anchor=dict(id=packages[page_size-1]['template_id'],version=packages[page_size-1]['version']) if len(packages)>page_size and page_size else dict(id='',version=0)
    next_cursor=base64.urlsafe_b64encode(canonical_bytes(dict(**anchor,scope=scope))).decode() if len(packages)>page_size else None
    return dict(items=items,as_of=now,next_cursor=next_cursor,projection_revision=head['sequence'] if head else 0,filters=filters)

async def references(session,subject,pin):
    return await row(session,"""SELECT COUNT(*) AS confirmed_versions,
        COALESCE(SUM(p.plan_id=b.current_plan_id),0) AS current_baskets
        FROM option_local_plan p JOIN option_local_basket b ON b.basket_id=p.basket_id
        WHERE b.subject=:subject AND JSON_CONTAINS(p.payload,:pin,'$.spec.template_pins')=1""",dict(subject=subject,pin=wire(pin)))

async def installed_templates(repository,subject,query=None,*,cursor=None,limit=50):
    return await template_records(repository,subject,query or TemplateQuery(cursor=cursor,limit=limit))


async def template_export(repository,subject,query):
    require(query.cursor is None,'EXPORT_CURSOR_UNSUPPORTED','Export uses the complete filter, without a page cursor.')
    page=await template_records(repository,subject,query,export=True)
    fields=['template_id','version','kind','name','algorithm','source','status','certification','content_hash',
        'created_at','confirmed_versions','current_baskets']
    output=io.StringIO();writer=csv.DictWriter(output,fieldnames=['report_as_of','projection_revision','report_filters']+fields)
    writer.writeheader()
    for item in page['items']:
        values={**item,**item['references']}
        writer.writerow(dict(report_as_of=page['as_of'],projection_revision=page['projection_revision'],report_filters=wire(page['filters']),
            **{name:csv_cell(values.get(name)) for name in fields}))
    return output.getvalue(),{'Content-Disposition':'attachment; filename="options-installed-templates.csv"','Cache-Control':'no-store',
        'X-Options-As-Of':page['as_of'],'X-Options-Projection-Revision':str(page['projection_revision']),'X-Options-Row-Count':str(len(page['items']))}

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
