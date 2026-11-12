"""Versioned operation consent; new tools never inherit an old broad scope.

Names, schemas, descriptions, native routes and scopes form the reviewed
contract. A semantic permission change must also bump POLICY_VERSION, even if
its public schema stays the same. Legacy grants are frozen to the checked-in
baseline, never reconstructed from the moving runtime catalog.
"""
import hashlib
import json
from pathlib import Path
from .local_mcp_policy import AUTOMATION_PATH,OPTIONS_PATH

POLICY_VERSION='ati-operation-policy/1'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def operations():
    from .local_automation import BY_NAME,TOOL_SCOPES,TOOL_MODULES
    from ati_shared_sdk.common.options.local_mcp import TOOLS
    from ati_shared_sdk.common.options.oauth_scopes import TOOL_SCOPES as OPTION_SCOPES
    result={}
    for name,tool in BY_NAME.items():
        contract=dict(policy=POLICY_VERSION,tool=tool,scopes=sorted(TOOL_SCOPES[name]))
        result[name]=dict(id=name+'@'+digest(contract),name=name,module=TOOL_MODULES.get(name,'runtime'),scopes=['local-runtime:connect',*TOOL_SCOPES[name]],contract=contract)
    for tool in TOOLS:
        contract=dict(policy=POLICY_VERSION,name=tool.name,method=tool.method,path=tool.path,description=tool.description,scopes=sorted(OPTION_SCOPES[tool.name]))
        result[tool.name]=dict(id=tool.name+'@'+digest(contract),name=tool.name,module='options',scopes=['local-options:connect',*OPTION_SCOPES[tool.name]],contract=contract)
    return result


def ceiling(scopes,resource):
    granted=set(scopes)
    unified=resource.endswith(AUTOMATION_PATH)
    return {name:item['id'] for name,item in operations().items()
            if (unified or item['module']=='options' and resource.endswith(OPTIONS_PATH))
            and set(item['scopes'])<=granted
            and (not unified or 'local-runtime:connect' in granted)}


def revision():
    return digest({name:item['id'] for name,item in operations().items()})


def legacy_ceiling(scopes,resource):
    baseline=json.loads(Path(__file__).with_name('operation_baseline_v1.json').read_text())
    current=ceiling(scopes,resource)
    return sorted(value for name,value in current.items() if baseline.get(name)==value)


def consented(grant,name):
    item=operations().get(name) if isinstance(name,str) else None
    return bool(item and item['id'] in grant.get('consentedOperationIds',[]))


async def product_rights(request):
    """An unavailable product authority removes optional new work, not core tools."""
    import os
    from ati_shared_sdk.common.product_grants import ProductGrantError
    from fastapi import HTTPException
    result={}
    for product,default in [('options','true'),('copilot','false')]:
        installed=os.environ.get('ATI_'+product.upper()+'_ENABLED',default).lower()=='true'
        value=dict(installed=installed,authorized=False,reasonCode='MODULE_NOT_INSTALLED' if not installed else None)
        if installed:
            try:
                from .optional_products import require_product
                await require_product(request,product)
                value.update(authorized=True,reasonCode=None)
            except HTTPException as error:
                value['reasonCode']=error.detail.get('code','PRODUCT_AUTHORITY_UNAVAILABLE') if isinstance(error.detail,dict) else 'PRODUCT_AUTHORITY_UNAVAILABLE'
            except ProductGrantError as error:
                value['reasonCode']=str(error)
            except Exception:
                value['reasonCode']='PRODUCT_AUTHORITY_UNAVAILABLE'
        result[product]=value
    return result


def permitted_operation(item,rights):
    if item['module']=='runtime':
        return True
    if item['module']=='copilot':
        state=rights.get('copilot',{})
        return state.get('installed') and (state.get('authorized') or item['contract']['tool'].get('x-ati-native',{}).get('admission')=='history')
    if not rights.get('options',{}).get('installed'):
        return False
    if rights['options']['authorized']:
        return True
    from ati_shared_sdk.common.options.product_policy import requires_product
    contract=item['contract']
    return item['name']=='local_options_direct_control' or not requires_product(contract['method'],contract['path'])


async def offered_ceiling(request,scopes,resource):
    rights=await product_rights(request)
    available=operations()
    return {name:identity for name,identity in ceiling(scopes,resource).items() if permitted_operation(available[name],rights)}
