"""Exercise installer filesystem transactions in Bash without Docker or sudo."""
import os
import json
from pathlib import Path
import stat
import subprocess
import sys

import pytest


ROOT=Path(__file__).resolve().parents[1]
INSTALLER=ROOT/'public/scripts/install.sh'


def functions():
    return INSTALLER.read_text(encoding='utf-8').split('\nprompt_install_dir\n',1)[0]


def write(path,content):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(content,encoding='utf-8')


def snapshot(root):
    result={}
    for path in sorted(root.rglob('*')):
        relative=path.relative_to(root).as_posix()
        mode=stat.S_IMODE(path.lstat().st_mode)
        result[relative]=('link',os.readlink(path),mode) if path.is_symlink() else (
            ('dir',mode) if path.is_dir() else ('file',path.read_bytes(),mode))
    return result


@pytest.fixture
def installation(tmp_path):
    install=tmp_path/'runtime'
    release=tmp_path/'release'
    env_backup=tmp_path/'env-backup'
    runtime_backup=tmp_path/'runtime-backup'
    for directory in (install,release,env_backup,runtime_backup):directory.mkdir()
    for name,value in {
        '.env':'LOCAL_SETTING=old-value\n',
        '.research.env':'RESEARCH_SETTING=retained\n',
        'middle/.env':'MIDDLE_SETTING=retained\n',
        'config/local.env':'CONFIG_SETTING=retained\n',
        'config/local.yaml':'private-config: retain-me\n',
        'app/version.txt':'old-release\n',
        '.hotfix/order_writer.py':'root-owned local hotfix\n',
        'docker-compose.yml':'services: {}\n',
        'data/orders/state.json':'{"retained":"orders"}\n',
        'logs/trader.log':'retained-runtime-log\n',
        'middle/data/identity':'retained-identity\n',
        'strategies/managed.yaml':'old-managed\n',
        'strategies/custom.yaml':'custom-user-strategy\n',
    }.items():write(install/name,value)
    (install/'data/positions-link').symlink_to('orders/state.json')
    (install/'.env').chmod(0o600)
    for name,value in {
        '.env':'LOCAL_SETTING=release-default\n',
        'config/local.yaml':'release-config: default\n',
        'app/version.txt':'new-release\n',
        'docker-compose.yml':'services: {new: {}}\n',
        'strategies/managed.yaml':'new-managed\n',
        'strategies/new-official.yaml':'new-official\n',
    }.items():write(release/name,value)
    return dict(install=install,release=release,env_backup=env_backup,
        env_manifest=tmp_path/'env-files.txt',runtime_backup=runtime_backup,
        bin=tmp_path/'bin',fault_once=tmp_path/'fault-fired',
        quiesce=tmp_path/'quiesced',root_log=tmp_path/'root-commands.log',docker_log=tmp_path/'docker-commands.jsonl')


def shims(case):
    case['bin'].mkdir()
    common='''import os, pathlib, subprocess, sys
args=sys.argv[1:]
paths=[pathlib.Path(value) for value in args if not value.startswith('-')]
root=pathlib.Path(os.environ['TEST_INSTALL'])
release=pathlib.Path(os.environ['TEST_RELEASE'])
once=pathlib.Path(os.environ['TEST_FAULT_ONCE'])
mode=os.environ.get('TEST_FAULT','')
'''
    scripts={
        'cp':common+'''
if mode=='copy' and any(str(value).rstrip('/.')==str(release) for value in paths[:-1]):
    destination=paths[-1]
    destination.mkdir(parents=True,exist_ok=True)
    (destination/'partial-release.txt').write_text('incomplete copy')
    sys.exit(71)
sys.exit(subprocess.run(['/bin/cp',*args]).returncode)
''',
        'mv':common+'''
if len(paths)>=2:
    source,destination=paths[-2:]
    if mode=='promote' and source.is_dir() and (source/'app/version.txt').is_file() and (source/'app/version.txt').read_text()=='new-release\\n' and destination==root:
        once.write_text('promotion refused')
        sys.exit(72)
    if mode=='runtime_move' and source.name=='logs' and (source/'trader.log').exists() and destination!=source:
        once.write_text('runtime path move refused')
        sys.exit(73)
sys.exit(subprocess.run(['/bin/mv',*args]).returncode)
''',
        'rm':common+'''
protected=[value for value in paths if value.name=='.hotfix' or (value/'.hotfix').exists()]
if protected and mode=='cleanup':
    print('injected cleanup permission refusal',file=sys.stderr)
    sys.exit(74)
if protected and mode=='privileged_cleanup' and os.environ.get('TEST_PRIVILEGED')!='1':
    print('root-owned hotfix requires run_as_root',file=sys.stderr)
    sys.exit(75)
sys.exit(subprocess.run(['/bin/rm',*args]).returncode)
''',
        'docker':'''import json,os,pathlib,sys
args=sys.argv[1:]
with pathlib.Path(os.environ['TEST_DOCKER_LOG']).open('a') as output:
    output.write(json.dumps(args)+'\\n')
if args[-4:]==['ps','--status','running','--services']:
    print('backend\\norders-service')
elif args[-5:]==['ps','-q','--status','running','ib-gateway']:
    print('previous-ib-container')
''',
    }
    for name,body in scripts.items():
        script=case['bin']/name
        script.write_text('#!'+sys.executable+'\n'+body,encoding='utf-8')
        script.chmod(0o755)


def run_replace(case,fault='',*,real_quiesce=False,components='all'):
    shims(case)
    script=functions()+r'''
run_as_root() {
  printf '%s ' "$@" >>"$TEST_ROOT_LOG"
  printf '\n' >>"$TEST_ROOT_LOG"
  TEST_PRIVILEGED=1 "$@"
}
'''+('' if real_quiesce else 'quiesce_runtime_for_update() { touch "$TEST_QUIESCE"; }\n')+r'''
mkdir -p "$TEST_ENV_BACKUP"
: >"$TEST_ENV_MANIFEST"
backup_env_files "$TEST_ENV_BACKUP" "$TEST_ENV_MANIFEST"
replace_install_dir_contents "$TEST_RELEASE" "$TEST_ENV_BACKUP" "$TEST_ENV_MANIFEST" "$TEST_RUNTIME_BACKUP"
'''
    env={**os.environ,'ATI_INSTALL_DIR':str(case['install']),
        'PATH':str(case['bin'])+os.pathsep+os.environ['PATH'],
        'TEST_INSTALL':str(case['install']),'TEST_RELEASE':str(case['release']),
        'TEST_ENV_BACKUP':str(case['env_backup']),'TEST_ENV_MANIFEST':str(case['env_manifest']),
        'TEST_RUNTIME_BACKUP':str(case['runtime_backup']),'TEST_FAULT_ONCE':str(case['fault_once']),
        'TEST_QUIESCE':str(case['quiesce']),'TEST_ROOT_LOG':str(case['root_log']),
        'TEST_DOCKER_LOG':str(case['docker_log']),'TEST_FAULT':fault,'UPDATE_COMPONENTS':components}
    return subprocess.run(['bash','-c',script,'installer-transaction-test','--update'],
        env=env,cwd=ROOT,text=True,capture_output=True,timeout=30)


@pytest.mark.parametrize('fault',['copy','promote','runtime_move'])
def test_failed_release_transaction_restores_entire_original_installation(installation,fault):
    before=snapshot(installation['install'])
    result=run_replace(installation,fault)
    assert result.returncode!=0,result.stdout+result.stderr
    assert snapshot(installation['install'])==before,result.stdout+result.stderr
    assert 'unbound variable' not in result.stderr
    if fault=='copy':
        assert not installation['quiesce'].exists(),'Copy must finish before stopping the existing services.'
    else:
        assert installation['fault_once'].exists(),'The intended real Bash fault must have executed.'


def assert_live_state_retained(case):
    expected={
        '.env':'LOCAL_SETTING=old-value\n',
        '.research.env':'RESEARCH_SETTING=retained\n',
        'middle/.env':'MIDDLE_SETTING=retained\n',
        'config/local.env':'CONFIG_SETTING=retained\n',
        'data/orders/state.json':'{"retained":"orders"}\n',
        'logs/trader.log':'retained-runtime-log\n',
        'middle/data/identity':'retained-identity\n',
        'strategies/custom.yaml':'custom-user-strategy\n',
        'strategies/managed.yaml':'new-managed\n',
        'app/version.txt':'new-release\n',
    }
    for name,value in expected.items():assert (case['install']/name).read_text()==value
    assert (case['install']/'.env').stat().st_mode&0o777==0o600
    assert (case['install']/'data/positions-link').is_symlink()
    assert os.readlink(case['install']/'data/positions-link')=='orders/state.json'
    conflicts=list((case['install']/'data/strategy-backups').glob('update-*/managed.yaml'))
    assert len(conflicts)==1 and conflicts[0].read_text()=='old-managed\n'


def test_cleanup_failure_keeps_committed_runtime_and_old_tree_for_later_cleanup(installation):
    result=run_replace(installation,'cleanup')
    assert result.returncode==0,result.stdout+result.stderr
    assert_live_state_retained(installation)
    previous=installation['runtime_backup']/'previous-installation'
    assert (previous/'.hotfix/order_writer.py').read_text()=='root-owned local hotfix\n'
    assert 'cleanup' in (result.stdout+result.stderr).lower()


def test_root_owned_hotfix_cleanup_uses_privileged_helper_after_successful_commit(installation):
    result=run_replace(installation,'privileged_cleanup')
    assert result.returncode==0,result.stdout+result.stderr
    assert_live_state_retained(installation)
    assert not (installation['runtime_backup']/'previous-installation').exists()
    calls=installation['root_log'].read_text()
    assert 'rm ' in calls and 'previous-installation' in calls


def test_strategy_restore_can_run_independently_under_nounset(installation):
    preserved=installation['runtime_backup']/'strategies'
    write(preserved/'custom.yaml','original-strategy\n')
    script=functions()+r'''
run_as_root() { "$@"; }
unset backup_dir
restore_preserved_strategies_exact "$TEST_RUNTIME_BACKUP"
'''
    result=subprocess.run(['bash','-c',script,'installer-restore-test','--update'],
        env={**os.environ,'ATI_INSTALL_DIR':str(installation['install']),
            'TEST_RUNTIME_BACKUP':str(installation['runtime_backup'])},
        cwd=ROOT,text=True,capture_output=True,timeout=10)
    assert result.returncode==0,result.stdout+result.stderr
    assert (installation['install']/'strategies/custom.yaml').read_text()=='original-strategy\n'
    assert not preserved.exists()


@pytest.mark.parametrize('fault',['copy','promote','runtime_move'])
def test_failed_update_restores_only_previously_running_services_without_pulling(installation,fault):
    write(installation['install']/'middle/docker-compose.yml','services: {ib-gateway: {}}\n')
    before=snapshot(installation['install'])
    result=run_replace(installation,fault,real_quiesce=True)
    assert result.returncode!=0,result.stdout+result.stderr
    assert snapshot(installation['install'])==before,result.stdout+result.stderr
    calls=[json.loads(line) for line in installation['docker_log'].read_text().splitlines()] if installation['docker_log'].exists() else []
    if fault=='copy':
        assert calls==[],'No service may be stopped before the release is fully staged.'
        return
    assert any(call[-1:] == ['down'] for call in calls)
    assert any(call[-2:] == ['stop','ib-gateway'] for call in calls)
    resumes=[call for call in calls if 'up' in call]
    assert len(resumes)==2,result.stdout+result.stderr
    assert any(call[-2:] == ['backend','orders-service'] for call in resumes)
    assert any(call[-1:] == ['ib-gateway'] for call in resumes)
    for call in resumes:
        assert '--no-build' in call and '--pull' in call and call[call.index('--pull')+1]=='never'
        assert 'risk-service' not in call,'Previously stopped services must remain stopped.'


def test_research_only_failed_update_never_stops_or_starts_trading_services(installation):
    result=run_replace(installation,'promote',real_quiesce=True,components='research')
    assert result.returncode!=0,result.stdout+result.stderr
    assert not installation['docker_log'].exists()


@pytest.mark.parametrize('unsafe',['root','home','root_alias','home_alias','symlink'])
def test_noninteractive_update_authorization_never_accepts_unsafe_install_path(tmp_path,unsafe):
    actual_home=Path(os.environ['HOME'])
    target=tmp_path/'real-runtime';target.mkdir()
    link=tmp_path/'linked-runtime';link.symlink_to(target,target_is_directory=True)
    paths=dict(root='/',home=str(actual_home),root_alias='/tmp/..',
        home_alias=str(actual_home.parent/'unused-parent'/'..'/actual_home.name),symlink=str(link))
    script=functions()+'\nconfirm_update_install_dir "existing installation"\n'
    result=subprocess.run(['bash','-c',script,'installer-unsafe-test','--update','--non-interactive'],
        env={**os.environ,'ATI_INSTALL_DIR':paths[unsafe],'ATI_ALLOW_UPDATE':'1'},
        cwd=ROOT,text=True,capture_output=True,timeout=10)
    assert result.returncode!=0,result.stdout+result.stderr
    assert 'refus' in (result.stdout+result.stderr).lower()
    assert target.is_dir() and link.is_symlink()
