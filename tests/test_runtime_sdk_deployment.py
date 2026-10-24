import os
from pathlib import Path
import subprocess


SCRIPT=Path('scripts/deploy/deploy_update_cloud.sh').resolve()


def environment(tmp_path):
    repo=tmp_path/'repo';repo.mkdir()
    subprocess.run(['git','init','-b','main',str(repo)],check=True,capture_output=True)
    subprocess.run(['git','-C',str(repo),'config','user.email','test@example.invalid'],check=True)
    subprocess.run(['git','-C',str(repo),'config','user.name','Runtime test'],check=True)
    (repo/'source').write_text('fixture')
    subprocess.run(['git','-C',str(repo),'add','source'],check=True)
    subprocess.run(['git','-C',str(repo),'commit','-m','fixture'],check=True,capture_output=True)
    revision=subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
    binary=tmp_path/'bin';binary.mkdir()
    (binary/'flock').write_text('#!/bin/sh\nexit 0\n');(binary/'flock').chmod(0o755)
    (binary/'docker').write_text("#!/bin/sh\nprintf '%s %s\\n' \"$1\" \"$2\" >> \"$SDK_DEPLOY_TEST_LOG\"\nexit 1\n");(binary/'docker').chmod(0o755)
    env={**os.environ,'PATH':str(binary)+os.pathsep+os.environ['PATH'],
         'CLOUD_DIR':str(repo),'SDK_DIR':str(repo),'DEPLOY_LOG_DIR':str(tmp_path/'logs'),
         'DEPLOY_LOCK_FILE':str(tmp_path/'lock'),'SDK_DEPLOY_TEST_LOG':str(tmp_path/'docker.log')}
    args=['bash',str(SCRIPT),'--runtime-sdk-only','--skip-git','--cloud-revision',revision,'--sdk-revision',revision]
    return args,env


def test_dry_run_limits_planned_restarts_to_studio_data(tmp_path):
    args,env=environment(tmp_path)
    result=subprocess.run(args+['--dry-run'],env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr
    output=result.stdout+result.stderr
    assert 'cloud-strategy-studio-service' in output
    assert 'cloud-studio-market-data' in output
    assert not (tmp_path/'docker.log').exists()
    assert 'cloud-frontend' not in output
    assert ' cloud-platform ' not in output


def test_failed_idle_gate_never_stops_any_container(tmp_path):
    args,env=environment(tmp_path)
    result=subprocess.run(args,env=env,capture_output=True,text=True)
    assert result.returncode!=0
    calls=(tmp_path/'docker.log').read_text().splitlines()
    assert len(calls)==1
    assert calls[0].startswith('exec cloud-strategy-studio-service')
    assert not any(line.startswith(('stop ','start ','compose ')) for line in calls)


def test_optional_studio_frontend_stays_within_narrow_mode(tmp_path):
    args,env=environment(tmp_path)
    result=subprocess.run(args+['--studio-frontend','--dry-run'],env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr
    output=result.stdout+result.stderr
    assert 'build cloud-frontend-studio' in output
    assert '--force-recreate cloud-frontend-studio' in output
    assert 'Cloud Platform frontend' not in output
    assert not (tmp_path/'docker.log').exists()


def test_studio_frontend_flag_requires_narrow_runtime_mode(tmp_path):
    args,env=environment(tmp_path)
    result=subprocess.run(['bash',str(SCRIPT),'--studio-frontend','--dry-run'],env=env,capture_output=True,text=True)
    assert result.returncode!=0
    assert '--studio-frontend requires --runtime-sdk-only' in result.stderr
    assert not (tmp_path/'docker.log').exists()


def test_retain_sdk_keeps_exact_deployed_revision_without_upstream_update(tmp_path):
    args,env=environment(tmp_path)
    result=subprocess.run(args+['--retain-sdk','--dry-run'],env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'shared-sdk retained at the approved deployed revision' in result.stdout+result.stderr
    assert not (tmp_path/'docker.log').exists()


def test_retain_sdk_refuses_a_different_checkout_before_any_container_action(tmp_path):
    args,env=environment(tmp_path)
    args[-1]='0'*40
    result=subprocess.run(args+['--retain-sdk'],env=env,capture_output=True,text=True)
    assert result.returncode!=0
    assert 'Retained SDK does not match' in result.stdout+result.stderr
    assert not (tmp_path/'docker.log').exists()
