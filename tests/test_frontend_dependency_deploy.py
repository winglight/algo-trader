"""Run real deploy functions and Cloud base builder against a fake Docker CLI."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import pytest
ROOT=Path(__file__).resolve().parents[1]
SCRIPT=ROOT/'scripts/deploy/deploy_update_cloud.sh'
CLOUD=ROOT.parent/'cloud'
def functions():
    names=['verify_frontend_build_definitions','frontend_dependency_fingerprint','frontend_dependency_images_changed','refresh_frontend_dependency_images','record_frontend_dependency_images','deploy_cloud']
    return (SCRIPT.parent/'native_build_platform.sh').read_text()+'\n'+'\n'.join(re.search(r'^'+n+r'\(\) \{.*?^\}',SCRIPT.read_text(),re.M|re.S)[0] for n in names)
@pytest.fixture
def env(tmp_path):
    cloud=tmp_path/'cloud'
    # These checks need build manifests and scripts, not node_modules, Git
    # history or local artifacts from the real Cloud checkout.
    inputs = [
        'frontend/package.json', 'frontend/package-lock.json',
        'frontend-studio/package.json', 'frontend-studio/package-lock.json',
        'docker/Dockerfile.frontend', 'docker/Dockerfile.frontend-studio',
        'docker/Dockerfile.frontend-build-base', 'docker/docker-compose.cloud-platform.yml',
        'docker/nginx.frontend.conf', 'docker/nginx.frontend-studio.conf',
        'scripts/build_frontend_bases.sh',
        'scripts/native_build_platform.sh',
    ]
    for name in inputs:
        destination=cloud/name;destination.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(CLOUD/name,destination)
    bindir=tmp_path/'bin';bindir.mkdir();docker=bindir/'docker'
    uname=bindir/'uname';uname.write_text('#!/bin/sh\nprintf "%s\\n" "${TEST_MACHINE:-x86_64}"\n');uname.chmod(0o755)
    docker.write_text('''#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CALLS"
if [[ "$*" == *"buildx build"* && "${FAIL_BASE:-0}" == 1 ]]; then exit 19; fi
if [[ "$*" == *"compose"* && "${FAIL_SERVICE:-0}" == 1 ]]; then exit 20; fi
''');docker.chmod(0o755)
    generator=cloud/'scripts/env/generate_all_envs.sh';generator.parent.mkdir(parents=True);generator.write_text('#!/bin/sh\nexit 0\n');generator.chmod(0o755)
    return dict(os.environ,CLOUD_DIR=str(cloud),FRONTEND_IMAGE_STATE_DIR=str(tmp_path/'state'),PATH=str(bindir)+os.pathsep+os.environ['PATH'],CALLS=str(tmp_path/'calls'))
def execute(env,body):
    setup='''set -euo pipefail
DRY_RUN=${DRY_RUN:-0}
declare -A FRONTEND_IMAGE_PENDING=()
log() { :; }
die() { echo "$*" >&2; exit 1; }
run() { [[ "$DRY_RUN" -eq 1 ]] || "$@"; }
verify_strategy_studio_image_definitions() { :; }
verify_strategy_studio_service() { :; }
verify_waffo_payment_adapter() { :; }
verify_production_frontend() { [[ "${FAIL_VERIFY:-0}" != 1 ]]; }
'''
    return subprocess.run(['bash','-c',setup+functions()+'\n'+body],env=env,text=True,capture_output=True)
def calls(env):
    p=Path(env['CALLS']);return p.read_text() if p.exists() else ''
def deploy(env):
    result=execute(env,'deploy_cloud 0 0 fixture-sdk fixture-fingerprint');assert result.returncode==0,result.stderr

def test_actual_preflight_rejects_service_dependency_install(env):
    p=Path(env['CLOUD_DIR'])/'docker/Dockerfile.frontend';p.write_text(p.read_text()+'\nRUN npm ci\n')
    result=execute(env,'deploy_cloud 0 0 sdk fingerprint')
    assert result.returncode!=0 and 'move them to Dockerfile.frontend-build-base' in result.stderr
    assert calls(env)==''
def test_first_deploy_builds_both_bases_before_service_then_records(env):
    deploy(env);out=calls(env)
    assert out.count('buildx build')==2
    assert '--target cloud-frontend ' in out and '--target cloud-frontend-studio ' in out
    assert '--push' in out and '--platform linux/amd64 ' in out
    assert 'arm64' not in out
    assert out.index('--target cloud-frontend-studio')<out.index('compose')
    assert sorted(p.name for p in Path(env['FRONTEND_IMAGE_STATE_DIR']).iterdir())==['cloud-frontend','cloud-frontend-studio']
    assert 'strategy-studio-base' not in out
@pytest.mark.parametrize('target,folder',[('cloud-frontend','frontend'),('cloud-frontend-studio','frontend-studio')])
def test_lock_change_rebuilds_only_corresponding_base(env,target,folder):
    deploy(env);Path(env['CALLS']).write_text('')
    p=Path(env['CLOUD_DIR'])/folder/'package-lock.json';p.write_text(p.read_text()+'\n')
    assert execute(env,'frontend_dependency_images_changed').returncode==0
    deploy(env);out=calls(env);assert out.count('buildx build')==1 and f'--target {target} ' in out

def test_code_only_change_reuses_bases(env):
    deploy(env);Path(env['CALLS']).write_text('')
    (Path(env['CLOUD_DIR'])/'frontend/example.ts').write_text('export const unrelated=1;')
    assert execute(env,'frontend_dependency_images_changed').returncode==1
    deploy(env);assert 'buildx build' not in calls(env)
def test_node_change_invalidates_both_bases(env):
    deploy(env);Path(env['CALLS']).write_text('');env['NODE_BASE_IMAGE']='node:22-slim'
    deploy(env);assert calls(env).count('buildx build')==2

@pytest.mark.parametrize('machine,expected',[('x86_64','linux/amd64'),('aarch64','linux/arm64')])
def test_inherited_platform_cannot_enable_multi_arch_or_invalidate_native_cache(env,machine,expected):
    env['TEST_MACHINE']=machine
    env['PLATFORMS']='linux/amd64,linux/arm64'
    deploy(env)
    assert f'--platform {expected} ' in calls(env)
    assert '--platform linux/amd64,linux/arm64 ' not in calls(env)
    Path(env['CALLS']).write_text('');env['PLATFORMS']='linux/arm64'
    deploy(env);assert 'buildx build' not in calls(env)

def test_configured_image_tag_is_fingerprinted_and_given_to_actual_builder(env):
    deploy(env);Path(env['CALLS']).write_text('');env['CLOUD_FRONTEND_BUILD_BASE_IMAGE']='example.invalid/private/base:fixture'
    deploy(env);out=calls(env);assert out.count('buildx build')==1
    assert '--tag example.invalid/private/base:fixture' in out
@pytest.mark.parametrize('failure',['FAIL_BASE','FAIL_SERVICE','FAIL_VERIFY'])
def test_failures_do_not_record_unverified_fingerprints(env,failure):
    env[failure]='1';result=execute(env,'deploy_cloud 0 0 sdk fingerprint')
    assert result.returncode!=0 and not Path(env['FRONTEND_IMAGE_STATE_DIR']).exists()
    if failure=='FAIL_BASE':assert 'compose' not in calls(env)

def test_dry_run_neither_builds_nor_records(env):
    env['DRY_RUN']='1';deploy(env);assert calls(env)=='' and not Path(env['FRONTEND_IMAGE_STATE_DIR']).exists()

def test_missing_manifest_fails_closed(env):
    (Path(env['CLOUD_DIR'])/'frontend/package-lock.json').unlink()
    result=execute(env,'if frontend_dependency_images_changed; then echo changed; fi')
    assert result.returncode!=0 and 'Unable to fingerprint' in result.stderr
    assert calls(env)==''

@pytest.mark.parametrize('failure',['FAIL_BASE','FAIL_SERVICE','FAIL_VERIFY'])
def test_failed_update_preserves_previous_success_and_retries(env,failure):
    deploy(env)
    state=Path(env['FRONTEND_IMAGE_STATE_DIR'])
    before={p.name:p.read_text() for p in state.iterdir()}
    manifest=Path(env['CLOUD_DIR'])/'frontend/package.json'
    manifest.write_text(manifest.read_text()+'\n')
    env[failure]='1'
    assert execute(env,'deploy_cloud 0 0 sdk fingerprint').returncode!=0
    assert before=={p.name:p.read_text() for p in state.iterdir()}
    env.pop(failure);Path(env['CALLS']).write_text('');deploy(env)
    assert calls(env).count('buildx build')==1
    assert (state/'cloud-frontend').read_text()!=before['cloud-frontend']
    assert (state/'cloud-frontend-studio').read_text()==before['cloud-frontend-studio']


def test_record_uses_build_time_fingerprint_not_later_changed_source(env):
    result=execute(env,'''refresh_frontend_dependency_images
printf '\\n' >> "$CLOUD_DIR/frontend/package-lock.json"
record_frontend_dependency_images
frontend_dependency_images_changed
''')
    assert result.returncode==0,result.stderr
    # The modified-after-build source still needs a new base next time.
    assert execute(env,'frontend_dependency_images_changed').returncode==0
