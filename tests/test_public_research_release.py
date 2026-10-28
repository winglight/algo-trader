from pathlib import Path
import os
import shutil
import subprocess
ROOT=Path(__file__).resolve().parents[1]

def test_release_builds_same_tag_local_executor_with_native_contexts(tmp_path):
    root=tmp_path/'root'; shutil.copytree(ROOT/'scripts',root/'scripts')
    public=root/'public';public.mkdir();(public/'Dockerfile.local-tools').touch();(public/'Dockerfile.trading-connector').touch()
    sdk=tmp_path/'sdk';sdk.mkdir();(sdk/'pyproject.toml').touch()
    orchestrator=tmp_path/'orchestrator';orchestrator.mkdir();(orchestrator/'pyproject.toml').touch()
    cloud=tmp_path/'cloud';(cloud/'docker').mkdir(parents=True);(cloud/'docker/Dockerfile.local-research').touch()
    commands=tmp_path/'bin';commands.mkdir();log=tmp_path/'actions'
    for name,body in {
        'docker':'printf "%s\\n" "$*" >> "$CALLS"\nexit 0',
        'python3':'exit 0',
        'gh':'exit 1',
    }.items():
        path=commands/name;path.write_text('#!/bin/bash\n'+body+'\n');path.chmod(0o755)
    result=subprocess.run(['bash',str(root/'scripts/deploy/build_and_push_public_images.sh'),'--version','0.1.99','--base-image','fixture/base:1','--no-prune','--load'],capture_output=True,text=True,env={**os.environ,'PATH':str(commands)+os.pathsep+os.environ['PATH'],'ATI_SHARED_SDK_DIR':str(sdk),'ATI_CLOUD_SOURCE_DIR':str(cloud),'ATI_WORKER_ORCHESTRATOR_DIR':str(orchestrator),'CALLS':str(log)},timeout=15)
    assert result.returncode==0,result.stdout+result.stderr
    builds=[x for x in log.read_text().splitlines() if 'buildx build' in x]
    assert len(builds)==13
    research=builds[-3]
    assert 'ati-local-tools:0.1.99' in research
    assert f'--build-context ati_shared_sdk={sdk}' in research
    assert f'--build-context ati_worker_orchestrator={orchestrator}' in builds[-2]
    assert research.endswith(str(public)) and '--load' in research and '--push' not in research
    native=builds[-1]
    assert 'ati-local-research:0.1.99' in native
    assert f'--build-context ati_shared_sdk={sdk}' in native
    assert f'--build-context ati_worker_orchestrator={orchestrator}' in native
    assert f'-f {cloud}/docker/Dockerfile.local-research' in native
    assert native.endswith(str(cloud)) and '--load' in native and '--push' not in native
    weekly=(ROOT/'scripts/deploy/weekly_public_release.sh').read_text()
    assert 'sync_repository "$CLOUD_DIR"' in weekly and 'sync_repository "$ORCHESTRATOR_DIR"' in weekly
    assert 'ATI_RESEARCH_IMAGE="ghcr.io/${OWNER}/algo-trader/ati-local-research:${next_version}"' in weekly
    assert 'ATI_LOCAL_TOOLS_IMAGE="ghcr.io/${OWNER}/algo-trader/ati-local-tools:${next_version}"' in weekly


def test_weekly_rejects_headless_before_sync_or_service_operations(tmp_path):
    source=(ROOT/'scripts/deploy/weekly_public_release.sh').read_text()
    start=source.index('verify_trading_release_target() {')
    end=source.index('\nverify_trading_release_target',start)
    function=source[start:end]
    (tmp_path/'.components.env').write_text('ATI_INSTALLED_COMPONENTS=research\n')
    (tmp_path/'docker-compose.yml').write_text('services: {}\n')
    command='print_error() { echo "$*" >&2; }; '+function+'\nverify_trading_release_target'
    r=subprocess.run(['bash','-c',command],env={**os.environ,'PUBLIC_INSTALL_DIR':str(tmp_path)},capture_output=True,text=True)
    assert r.returncode!=0 and 'headless' in r.stderr
    assert source.index('\nverify_trading_release_target\n') < source.index('echo "Synchronizing release')
    for mode in ['trading','all']:
        (tmp_path/'.components.env').write_text('ATI_INSTALLED_COMPONENTS='+mode+'\n')
        r=subprocess.run(['bash','-c',command],env={**os.environ,'PUBLIC_INSTALL_DIR':str(tmp_path)},capture_output=True,text=True)
        assert r.returncode==0,r.stderr



def test_release_checks_minimal_native_inventory_before_installer():
    source=(ROOT/'scripts/deploy/weekly_public_release.sh').read_text()
    check='from strategy_studio_service.local_execution_manifest import execution_manifest, validate_package_inventory'
    assert check in source
    assert source.index(check) < source.index('set_release_stage "installer"')
    assert 'validate_package_inventory(); assert execution_manifest()' in source
    assert source.index('sync_repository "$CLOUD_DIR"') < source.index('set_release_stage "build_images"')


def test_native_context_is_required_before_any_image_build(tmp_path):
    root=tmp_path/'root'; shutil.copytree(ROOT/'scripts',root/'scripts')
    public=root/'public';public.mkdir();(public/'Dockerfile.local-tools').touch();(public/'Dockerfile.trading-connector').touch()
    sdk=tmp_path/'sdk';sdk.mkdir();(sdk/'pyproject.toml').touch()
    orchestrator=tmp_path/'orchestrator';orchestrator.mkdir();(orchestrator/'pyproject.toml').touch()
    result=subprocess.run(['bash',str(root/'scripts/deploy/build_and_push_public_images.sh'),'--version','0.1.99','--base-image','fixture/base:1','--no-prune','--load'],capture_output=True,text=True,env={**os.environ,'ATI_SHARED_SDK_DIR':str(sdk),'ATI_CLOUD_SOURCE_DIR':str(tmp_path/'missing-cloud'),'ATI_WORKER_ORCHESTRATOR_DIR':str(orchestrator)},timeout=15)
    assert result.returncode!=0 and 'Native local research Dockerfile not found' in result.stderr
