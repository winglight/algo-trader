"""Export reviewed MCP contracts and every canonical Gateway HTTP operation.

Builds routers only: no application lifespan, discovery, database, network,
model request or trade is started. HTTP routes and tools are different units;
proxy catch-alls are explicitly retained rather than counted as all owner APIs.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
from fastapi import FastAPI
from src.server.routes import include_routes
from src.server.operation_registry import operations,revision


LEGACY_ROUTES={
 'local_runtime_status':('GET','/services'),
 'local_runtime_packages':('GET','/spec/packages'),
 'local_runtime_deployments':('GET','/spec/deployments'),
 'local_runtime_provider':('GET','/spec/llm/provider'),
 'local_runtime_import':('POST','/spec/packages/import'),
 'local_runtime_create_deployment':('POST','/spec/deployments'),
 'local_runtime_package':('GET','/spec/packages/{id}'),
 'local_runtime_version':('GET','/spec/versions/{id}'),
 'local_runtime_deployment':('GET','/spec/deployments/{id}'),
 'local_runtime_reports':('GET','/spec/runtime/report-catalog'),
 'local_runtime_start':('POST','/spec/deployments/{id}/start'),
 'local_runtime_stop':('POST','/spec/deployments/{id}/stop'),
 'local_broker_dependencies':('GET','/services'),
 'local_broker_profiles':('GET','/runtime/broker-adapters'),
 'local_broker_stream_diagnostics':('GET','/runtime/broker-stream-diagnostics'),
 'local_broker_funds':('GET','/runtime/broker-accounts/{id}/fund-state'),
 'local_broker_switch':('GET','/runtime/broker-adapter-switches/{id}'),
 'local_broker_deployment':('GET','/spec/deployments/{id}'),
 'local_broker_stop_paper_deployment':('POST','/spec/deployments/{id}/stop'),
 'local_broker_recover_paper_switch':('POST','/runtime/broker-adapter-switches/{id}/recover'),
 'local_broker_activate_paper':('POST','/runtime/broker-accounts/{id}/activate'),
}


def normalized(path):return re.sub(r'\{[^}]+\}','{}',path)


def uncovered(method,path):
    if '{path' in path:return 'OWNER_PROXY_BOUNDARY','Only reviewed child contracts are exposed; this catch-all is never an arbitrary MCP proxy.'
    if path.startswith(('/automation/','/api/automation/','/options-api/v1/mcp','/.well-known/','/api/auth/mcp')):
        return 'PROTOCOL','Discovery/OAuth/MCP transport is not a business tool.'
    if path=='/login' or path.startswith(('/auth','/api/auth','/license','/api/license','/internal/','/system','/agent/','/docs','/health')):
        return 'LOCAL_CONTROL','Local authentication, product binding, credentials or native Agent transport has its own authority boundary.'
    if path.startswith('/ai/'):
        return 'LOCAL_SETTINGS','Provider credential writes and connection tests remain in shared local administrator settings.'
    if path in {'/orders','/orders/close_position','/orders/reverse_position','/orders/cancel','/orders/bulk','/orders/cancel_all'} and method!='GET':
        return 'CONTROLLED_ALTERNATIVE','Use typed intent/exit/single-order cancel contracts; no duplicate or unbounded bulk writer.'
    if '/share' in path or path.startswith(('/cloud-issues','/cloud/issues')):
        return 'EXTERNAL_PUBLICATION','Publishing/sharing/feedback is outside trading automation.'
    if path.startswith('/risk/global'):
        return 'LOCAL_RISK_CONFIGURATION','Current native contract requires an explicit account identity; do not introduce an MCP business account selector.'
    if path.startswith('/risk/evaluate') or path=='/risk/pre-entry/evaluate':
        return 'NATIVE_FACT_BOUNDARY','Raw evaluation accepts supplied account/market facts; native Risk is authoritative in actual order admission.'
    if path.startswith('/runtime/'):
        return 'LOCAL_CONNECTION_CONFIGURATION','Broker/connection/credential configuration stays in native local controls; only separately mapped bounded contracts are delegated.'
    if path.startswith(('/audit','/metrics','/notifications')) or method=='POST' and path.startswith('/services/'):
        return 'OPERATIONS_ADMINISTRATION','Operational logs, service lifecycle and notification configuration are outside the trading business contract.'
    if path.startswith(('/spec','/screeners')):
        return 'OWNER_PROXY_BOUNDARY','Only mapped exact child contracts are exposed, not unrestricted owner API access.'
    if path.startswith('/trade_logs'):
        return 'JOURNAL_CONTENT','Manual/AI journal content is not authoritative native order/position evidence.'
    if method not in {'GET','HEAD'}:
        return 'NOT_EXPOSED','No reviewed typed/idempotent contract currently exists; native UI/API remains available.'
    return 'NOT_EXPOSED','Read endpoint has no reviewed MCP contract in this release.'


def inventory():
    app=FastAPI();include_routes(app)
    tools=[];routes={}
    for name,item in sorted(operations().items()):
        contract=item['contract'];metadata=contract.get('tool',{}).get('x-ati-native')
        native={key:metadata[key] for key in ('method','path')} if metadata else (
            {key:contract[key] for key in ('method','path')} if item['module']=='options' else
            dict(zip(('method','path'),LEGACY_ROUTES[name])) if name in LEGACY_ROUTES else None)
        tools.append(dict(name=name,module=item['module'],operationId=item['id'],scopes=item['scopes'],native=native,
                          implementation='bounded_local_replay' if name=='local_runtime_replay' else 'protocol_receipt' if name=='local_runtime_command' else 'native_handler'))
        if native:routes.setdefault((native['method'],normalized(native['path'])),[]).append(name)
    http={}
    for route in app.routes:
        if not getattr(route,'include_in_schema',False):continue
        for method in sorted(route.methods):
            path=route.path_format
            names=routes.get((method,normalized(path)),[])
            exposure,reason=('MAPPED','Exact reviewed native contract; native authorization and final Risk remain authoritative.') if names else uncovered(method,path)
            http[method,path]=dict(method=method,path=path,summary=route.summary or route.name,exposure=exposure,tools=names,reason=reason)
    http=sorted(http.values(),key=lambda item:(item['path'],item['method']))
    return dict(schema='ati.mcp-coverage/1',catalogRevision=revision(),
        measurement=dict(toolCount=len(tools),toolsByModule=dict(Counter(item['module'] for item in tools)),
                         canonicalGatewayHttpOperations=len(http),gatewayExposure=dict(Counter(item['exposure'] for item in http)),
                         limitation='Tool counts are not REST coverage percentages. Proxy child APIs, bounded replay and protocol receipts are distinct units. Dynamic deployment/product/consent filtering can only reduce this maximum catalog.'),
        tools=tools,gatewayHttpOperations=http)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    value=inventory();args.output.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(value['measurement'],ensure_ascii=False))
