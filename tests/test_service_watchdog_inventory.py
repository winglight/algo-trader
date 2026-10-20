import json
from pathlib import Path
import threading
from urllib.request import urlopen

import pytest
from tools import service_watchdog as watchdog


def container(service='api', project='fixture', state='running', name=None, config='/host/docker/compose.yml', **extra):
    return {'Id': extra.pop('id', 'a' * 64), 'Names': ['/' + (name or service)], 'State': state,
            'Status': 'Up 2 hours (healthy)', 'Labels': {'com.docker.compose.project': project,
            'com.docker.compose.service': service, 'com.docker.compose.project.config_files': config,
            'private.secret': 'do-not-expose'}, 'Env': ['INVENTORY_TEST_CANARY=do-not-expose'],
            'Mounts': ['/secret'], 'Command': 'do-not-expose', **extra}


def setup(monkeypatch, tmp_path, services, rows, **source):
    import yaml
    path = tmp_path / 'docker' / 'compose.yml'
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({'services': services}))
    monkeypatch.setenv('SERVICE_WATCHDOG_COMPOSE_INVENTORY', json.dumps([{'path': str(path), 'project': 'fixture', 'group': 'cloud', **source}]))
    monkeypatch.setattr(watchdog, '_inventory_docker_containers', lambda: rows)
    def no_inspect(*args, **kwargs):
        raise OSError("inspect unavailable in this fixture")
    monkeypatch.setattr(watchdog, '_inventory_docker_health', no_inspect)
    return path


def test_actual_stopped_new_missing_and_orphan_not_static(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path, {'api': {}, 'new-service': {}}, [container(state='exited'), container('removed-service', id='b'*64)])
    result = watchdog._container_inventory()
    assert result['available']
    assert {x['composeService']: x['state'] for x in result['items']} == {'api': 'exited', 'new-service': 'not_created', 'removed-service': 'running'}
    assert next(x for x in result['items'] if x['composeService']=='removed-service')['defined'] is False
    serialized = json.dumps(result)
    assert all(x not in serialized for x in ['do-not-expose', 'Mounts', 'Env', 'Command', 'private.secret', '/host/'])


def test_excludes_unrelated_projects_and_same_project_other_files(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path, {'api': {}}, [container(), container('other', config='/host/docker/other.yml', id='b'*64), container(project='unrelated', id='c'*64), {'Id':'d'*64}])
    assert len(watchdog._container_inventory()['items']) == 1


def test_infers_project_by_exact_declared_name(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path, {'api': {'container_name':'real-api'}, 'new': {}}, [container(name='real-api')], project=None)
    result=watchdog._container_inventory()
    assert result['available'] and {x['composeProject'] for x in result['items']} == {'fixture'}


def test_no_project_or_ambiguous_project_never_claims_absence(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path, {'api': {'container_name':'real-api'}}, [], project=None)
    result=watchdog._container_inventory()
    assert not result['available'] and result['items'][0]['state']=='unknown'


def test_docker_failure_returns_unknown_without_error_secrets(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path, {'api': {}}, [])
    def fail(): raise OSError('password secret private /path')
    monkeypatch.setattr(watchdog, '_inventory_docker_containers', fail)
    result=watchdog._container_inventory()
    assert not result['available'] and result['items'][0]['state']=='unknown'
    assert result['errors']==['docker_inventory_unavailable']


def test_missing_or_invalid_sources_are_not_successful_empty(monkeypatch, tmp_path):
    monkeypatch.setenv('SERVICE_WATCHDOG_COMPOSE_INVENTORY','[]')
    assert not watchdog._container_inventory()['available']
    setup(monkeypatch,tmp_path,{'api':{}},[]).unlink()
    result=watchdog._container_inventory()
    assert result['items']==[] and result['errors']==['source_0_unavailable']


def test_group_alias_health_and_no_raw_status(monkeypatch,tmp_path):
    setup(monkeypatch,tmp_path,{'api':{'labels':['ati.service.group=infrastructure','ati.service.name=alias']}},[container(Status='Up (unhealthy) password=secret')])
    row=watchdog._container_inventory()['items'][0]
    assert (row['group'],row['serviceName'],row['health'])==('infrastructure','alias','unhealthy')
    assert 'secret' not in json.dumps(row)


def test_profiles_do_not_report_disabled_services_missing(monkeypatch,tmp_path):
    setup(monkeypatch,tmp_path,{'optional':{'profiles':['extra']},'api':{}},[container()])
    assert next(x for x in watchdog._container_inventory()['items'] if x['composeService']=='optional')['state']=='profile_disabled'
    setup(monkeypatch,tmp_path,{'optional':{'profiles':['extra']}},[],profiles=['extra'])
    assert watchdog._container_inventory()['items'][0]['state']=='not_created'


def test_multiple_sources_dedup_and_group_scoping(monkeypatch,tmp_path):
    path=setup(monkeypatch,tmp_path,{'api':{}},[container(),container('edge',config='/host/docker/edge.yml',id='b'*64)])
    edge=path.with_name('edge.yml');edge.write_text('services:\n  edge: {}\n')
    sources=[{'path':str(path),'project':'fixture','group':'cloud'}, {'path':str(edge),'project':'fixture','group':'infrastructure'}]
    monkeypatch.setenv('SERVICE_WATCHDOG_COMPOSE_INVENTORY',json.dumps(sources+sources))
    result=watchdog._container_inventory()
    assert len(result['items'])==2
    assert {x['composeService']:x['group'] for x in result['items']}=={'api':'cloud','edge':'infrastructure'}


def test_extends_metadata_and_cycle_failure(tmp_path):
    parent=tmp_path/'parent.yml';parent.write_text('services:\n  base:\n    container_name: real-api\n    labels:\n      ati.service.name: alias\n')
    child=tmp_path/'child.yml';child.write_text('services:\n  api:\n    extends:\n      file: parent.yml\n      service: base\n')
    assert watchdog._inventory_compose(child)['services']['api']['container_name']=='real-api'
    parent.write_text('services:\n  base:\n    extends:\n      file: child.yml\n      service: api\n')
    with pytest.raises(ValueError):watchdog._inventory_compose(child)


def test_docker_request_is_get_all_only(monkeypatch):
    calls=[]
    class Response:
        status=200
        def read(self,limit):return b'[]'
    class Connection:
        def __init__(self,path,timeout):calls.append((path,timeout))
        def request(self,*args):calls.append(args)
        def getresponse(self):return Response()
        def close(self):calls.append('closed')
    monkeypatch.setattr(watchdog,'_UnixSocketHTTPConnection',Connection)
    assert watchdog._inventory_docker_containers()==[]
    assert calls==[('/var/run/docker.sock',5.0),('GET','/containers/json?all=1'),'closed']


def test_endpoint_returns_inventory_without_mutation(monkeypatch, tmp_path):
    setup(monkeypatch,tmp_path,{'api':{}},[container()])
    collector=watchdog.EventCollector(watchdog.CollectorConfig(enabled=True,host='127.0.0.1',port=0,max_buffer=100,flush_batch_size=10,forward_timeout=1,audit_service_url='',queue_path=str(tmp_path/'queue')))
    collector.start()
    try:
        with urlopen(f'http://127.0.0.1:{collector._server.server_port}/watchdog/containers',timeout=2) as response:
            result=json.load(response)
        assert result['available'] and result['items'][0]['state']=='running'
    finally:
        collector.stop()


def test_source_completeness_is_independent(monkeypatch,tmp_path):
    path=setup(monkeypatch,tmp_path,{'api':{}},[container()])
    monkeypatch.setenv('SERVICE_WATCHDOG_COMPOSE_INVENTORY', json.dumps([
        {'path':str(path),'project':'fixture','group':'cloud'},
        {'path':str(tmp_path/'missing.yml'),'project':'middle','group':'infrastructure'}]))
    result=watchdog._container_inventory()
    assert not result['available']
    assert result['sources']==[{'group':'cloud','available':True},{'group':'infrastructure','available':False,'error':'compose_source_unavailable'}]
    assert len(result['items'])==1


def test_shipped_trading_profiles_configure_current_source():
    import yaml
    root=Path(__file__).resolve().parents[1]
    for filename in ('docker-compose.yml','docker-compose.ghcr.yml'):
        document=yaml.safe_load((root/'docker'/filename).read_text())
        watchdog_service=document['services']['service-watchdog']
        source=json.loads(watchdog_service['environment']['SERVICE_WATCHDOG_COMPOSE_INVENTORY'])[0]
        assert Path(source['path']).name==filename and source['group']=='algo_trading'
        if filename.endswith('.ghcr.yml'):
            mount=next(x for x in watchdog_service['volumes'] if isinstance(x,dict))
            assert mount['read_only'] and not mount['bind']['create_host_path']
            assert mount['target']==source['path']


def test_trading_registry_aliases_come_from_compose_metadata():
    root=Path(__file__).resolve().parents[1]
    for filename in ('docker-compose.yml','docker-compose.ghcr.yml'):
        services=watchdog._inventory_compose(root/'docker'/filename)['services']
        assert services['backend']['labels']['ati.service.name']=='api'
        assert services['account-service']['labels']['ati.service.name']=='account'
        assert services['audit-service']['labels']['ati.service.name']=='audit'
        assert services['service-watchdog']['labels']['ati.service.name']=='audit-collector'


def test_explicit_project_mismatch_is_unknown_not_complete_missing(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path, {'api': {'container_name': 'real-api'}, 'new': {}},
          [container(project='custom-deployed', name='real-api')])
    result = watchdog._container_inventory()
    assert not result['available']
    assert all(item['state'] == 'unknown' for item in result['items'])
    assert all(item['id'] is None for item in result['items'])
    assert 'source_0_project_mismatch' in result['errors']
