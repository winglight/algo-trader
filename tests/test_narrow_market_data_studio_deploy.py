"""Exercise the original entrypoint with harmless Git/Docker test doubles."""
import json
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT=Path('scripts/deploy/deploy_update_cloud.sh')
SHA='a'*40


@pytest.fixture
def harness(tmp_path):
    root=tmp_path/'workspace'
    cloud=root/'cloud';sdk=root/'ati-shared-sdk'
    (cloud/'docker').mkdir(parents=True);sdk.mkdir(parents=True)
    (cloud/'docker/docker-compose.cloud-platform.yml').write_text('services: {}\n')
    source=tmp_path/'accepted-source';source.mkdir()
    version='ibkr-trades-rth-development-20210801-20250801-20261008'
    target='/app/data/source-versions/'+version
    registry=tmp_path/'source-registry.json'
    registry.write_text(json.dumps({'schemaVersion':'studio-source-registry.v1','versions':[{
        'sourceVersionId':version,'root':target,'instruments':['etf.SPY','etf.QQQ'],'timeframes':['1m'],
        'startTime':'2021-08-01T00:00:00Z','endTime':'2025-08-01T00:00:00Z',
        'attributes':{'provider':'ibkr','whatToShow':'TRADES','useRTH':True,
            'priceAdjustment':'splits_adjusted_dividends_unadjusted'}}]}))
    override=tmp_path/'compose.override.json'
    config={'services':{'cloud-studio-market-data':{
        'environment':{'CLOUD_STUDIO_MARKET_DATA_SOURCE_REGISTRY_FILE':'/app/source-registry.json'},
        'volumes':[{'type':'bind','source':str(src),'target':dest,'read_only':True,'bind':{'create_host_path':False}}
            for src,dest in [(registry,'/app/source-registry.json'),(source,target)]]}}}
    override.write_text(json.dumps(config))
    bin_dir=tmp_path/'bin';bin_dir.mkdir()
    mock='''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name;args=sys.argv[1:]
with open(os.environ['MOCK_COMMAND_LOG'],'a') as f:f.write(json.dumps([name,*args])+'\\n')
if name=='git':
    if 'branch' in args:print('main')
    elif 'status' in args:print(os.environ.get('MOCK_DIRTY',''))
    elif 'ls-remote' in args:print(os.environ.get('MOCK_REMOTE','a'*40)+'\\trefs/heads/main')
    elif 'rev-parse' in args:print('a'*40)
    elif 'merge-base' in args:pass
    elif 'fetch' in args or 'merge' in args:pass
    else:sys.exit(41)
elif name=='docker':
    if args[0]=='inspect':
        if 'Mounts' in args[2]:print(json.dumps([{'Destination':'/app','Source':os.environ['CLOUD_DIR']},
            {'Destination':'/app/packages/ati-shared-sdk','Source':os.environ['SDK_DIR']}]))
        else:print('sha256:verified')
    elif args[:2]==['image','inspect']:print(os.environ.get('MOCK_IMAGE_ID','sha256:verified'))
    elif args[0]=='exec':sys.exit(int(os.environ.get('MOCK_HEALTH_FAILURE','0')))
    elif args[0]=='compose':
        if '--images' in args:print('ati-data-existing:test')
    else:sys.exit(42)
elif name=='sleep':pass
else:sys.exit(43)
'''
    for name in ['git','docker','sleep']:
        p=bin_dir/name;p.write_text(mock);p.chmod(0o755)
    env={**os.environ,'PATH':str(bin_dir)+':'+os.environ['PATH'],'WORKSPACE_DIR':str(root),
        'ROOT_DIR':str(root/'algo-trader'),'CLOUD_DIR':str(cloud),'SDK_DIR':str(sdk),
        'DEPLOY_LOG_DIR':str(tmp_path/'logs'),'DEPLOY_LOCK_FILE':str(tmp_path/'deploy.lock'),
        'NARROW_DEPLOY_STATE_FILE':str(tmp_path/'state'),'MOCK_COMMAND_LOG':str(tmp_path/'commands.jsonl')}
    def invoke(*flags,**changes):
        result=subprocess.run(['bash',str(SCRIPT),'--market-data-studio-only','--cloud-revision',SHA,
            '--sdk-revision',SHA,'--compose-override',str(override),*flags],env={**env,**changes},
            text=True,capture_output=True,timeout=15)
        commands=[json.loads(line) for line in (tmp_path/'commands.jsonl').read_text().splitlines()] if (tmp_path/'commands.jsonl').exists() else []
        return result,commands
    return invoke,override,config,tmp_path


def test_narrow_mode_recreates_exactly_two_services_without_maintenance(harness):
    invoke,_,_,tmp=harness
    result,commands=invoke()
    assert result.returncode==0,result.stdout+result.stderr
    compose=[c for c in commands if c[:2]==['docker','compose'] and 'config' not in c]
    assert len(compose)==2
    assert compose[0][-2:]==['build','cloud-strategy-studio-service']
    assert compose[1][-9:]==['up','-d','--no-deps','--no-build','--pull','never','--force-recreate',
        'cloud-studio-market-data','cloud-strategy-studio-service']
    assert all('--prune' not in c and 'prune' not in c and '--push' not in c for c in commands)
    health=[c[2] for c in commands if c[:2]==['docker','exec']]
    assert health==['cloud-studio-market-data','cloud-strategy-studio-service']
    assert (tmp/'state').read_text()==f'cloud {SHA}\nshared-sdk {SHA}\n'


def test_narrow_dry_run_never_mutates_repositories_or_containers(harness):
    invoke,_,_,tmp=harness
    result,commands=invoke('--dry-run')
    assert result.returncode==0,result.stdout+result.stderr
    assert not any(c[0]=='docker' or 'fetch' in c or 'merge' in c for c in commands)
    assert not (tmp/'state').exists()


@pytest.mark.parametrize('changes,error',[
    ({'MOCK_DIRTY':' M retained-user-work.py'},'uncommitted work'),
    ({'MOCK_REMOTE':'b'*40},'main moved'),
])
def test_narrow_refuses_dirty_work_or_changed_remote_before_docker(harness,changes,error):
    invoke,_,_,tmp=harness
    result,commands=invoke(**changes)
    assert result.returncode!=0 and error in result.stdout+result.stderr
    assert not any(c[0]=='docker' or 'merge' in c for c in commands)
    assert not (tmp/'state').exists()


@pytest.mark.parametrize('mutation',['broker','writable','outside_bounds','path_traversal'])
def test_narrow_rejects_override_that_expands_approved_scope(harness,mutation):
    invoke,override,config,tmp=harness
    data=config['services']['cloud-studio-market-data']
    if mutation=='broker':config['services']['ib-gateway']={}
    if mutation=='writable':data['volumes'][1]['read_only']=False
    if mutation in ['outside_bounds','path_traversal']:
        path=Path(data['volumes'][0]['source']);registry=json.loads(path.read_text())
        version=registry['versions'][0]
        if mutation=='outside_bounds':version['endTime']='2026-08-01T00:00:00Z'
        else:version['sourceVersionId']='../unaccepted';version['root']='/app/data/source-versions/../unaccepted';data['volumes'][1]['target']=version['root']
        path.write_text(json.dumps(registry))
    override.write_text(json.dumps(config))
    result,commands=invoke()
    assert result.returncode!=0
    assert not any(c[0] in ['git','docker'] for c in commands)
    assert not (tmp/'state').exists()


def test_narrow_health_failure_does_not_record_success_or_run_cleanup(harness):
    invoke,_,_,tmp=harness
    result,commands=invoke(MOCK_HEALTH_FAILURE='1')
    assert result.returncode!=0 and 'failed the narrow health gate' in result.stdout+result.stderr
    assert not (tmp/'state').exists()
    assert all('prune' not in c and '--push' not in c for c in commands)


def test_narrow_refuses_data_image_tag_rebound_before_build_or_recreate(harness):
    invoke,_,_,tmp=harness
    result,commands=invoke(MOCK_IMAGE_ID='sha256:unreviewed')
    assert result.returncode!=0 and 'data dependency image changed' in result.stdout+result.stderr
    assert not any('up' in c or 'build' in c for c in commands if c[0]=='docker')
    assert not (tmp/'state').exists()
