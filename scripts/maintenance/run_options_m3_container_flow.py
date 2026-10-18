"""Run the original M3/M4/M5/M6 engineering flows entirely inside a test container.

Mount the sibling workspace at /workspace. The private loopback relay preserves
the original tests' strict test-DB URL and targets only the owned MariaDB test
container published on host port 13316. No deployed database or broker is used.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4
import re
import argparse
import sysconfig


def install_sql(cursor, source):
    # DELIMITER is a mysql CLI directive, rather than SQL sent to the server.
    # Keep the original procedure body intact while importing the same script.
    delimiter, buffered = ';', []

    def execute_block():
        text = ''.join(buffered).strip()
        if not text or not any(line.strip() and not line.lstrip().startswith('--') for line in text.splitlines()):
            return
        for statement in ([text] if delimiter == ';' else text.split(delimiter)):
            if statement.strip():
                cursor.execute(statement)
                while cursor.nextset():
                    pass

    for line in source.decode().splitlines(keepends=True):
        if line.strip().upper().startswith('DELIMITER '):
            execute_block()
            delimiter = line.strip().split()[1]
            buffered = []
        else:
            buffered.append(line)
    execute_block()


def owned_database(name, source=None):
    import pymysql
    from pymysql.constants import CLIENT

    assert re.fullmatch(r'ati_options_test_(cloud|local)_[0-9a-f]{12}', name)
    connection = pymysql.connect(host='127.0.0.1', port=13316, user='root',
        password='options-test-only', client_flag=CLIENT.MULTI_STATEMENTS)
    try:
        with connection.cursor() as cursor:
            if source is None:
                cursor.execute('DROP DATABASE IF EXISTS ' + name)
            else:
                cursor.execute('CREATE DATABASE ' + name)
                connection.select_db(name)
                install_sql(cursor, source)
        connection.commit()
    finally:
        connection.close()


async def relay(reader, writer):
    remote_reader, remote_writer = await asyncio.open_connection('host.docker.internal', 13316)

    async def copy(source, destination):
        try:
            while data := await source.read(65536):
                destination.write(data)
                await destination.drain()
        finally:
            destination.close()

    await asyncio.gather(copy(reader, remote_writer), copy(remote_reader, writer), return_exceptions=True)


async def main(only='all', full_local=False, worker_image=None):
    root = Path('/workspace')
    local_root=Path(os.environ.get('ATI_OPTIONS_LOCAL_ROOT',str(root/'algo-trader')))
    cloud_root=Path(os.environ.get('ATI_OPTIONS_CLOUD_ROOT',str(root/'cloud')))
    shared = str(Path(os.environ.get('ATI_OPTIONS_SDK_ROOT',str(root/'ati-shared-sdk'))) / 'src')
    broker = str(local_root / 'packages/broker-sdk/src')
    adapters = ':'.join(str(path/'src') for path in sorted((local_root/'adapters/packages').iterdir()) if (path/'src').is_dir())
    runtime = shared + ':' + broker + ':' + adapters + ':' + sysconfig.get_paths()['purelib']
    extra=os.environ.get('ATI_OPTIONS_TEST_EXTRA_PYTHONPATH')
    if extra:runtime=extra+':'+runtime
    Path('/private/tmp').mkdir(parents=True, exist_ok=True)
    fixture_env = Path('/private/tmp/options-m3-fixture-service.env')
    fixture_env.write_text('')
    base = dict(os.environ, ATI_OPTIONS_TEST_DB_URL='mariadb://root:options-test-only@127.0.0.1:13316/ati_options_test',
        ATI_OPTIONS_CONTAINER_TEST='true', ATI_OPTIONS_NETWORK_TEST='true',
        ATI_OPTIONS_CLOUD_LOCAL_PEER_TEST='true', ATI_OPTIONS_CLOUD_RUNTIME_SITE_PACKAGES=runtime,
        ATI_OPTIONS_M3_MAIN_FLOW_ONLY='true',
        CLOUD_SERVICE_ENV_FILE=str(fixture_env),
        PYTHONUNBUFFERED='1', NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
    if full_local:
        base.pop('ATI_OPTIONS_M3_MAIN_FLOW_ONLY', None)
    base.pop('ATI_OPTIONS_TEMPLATE_INSTALL_FLOW_ONLY', None)
    if only == 'templates':
        base['ATI_OPTIONS_TEMPLATE_INSTALL_FLOW_ONLY'] = 'true'
    # The original controlled provider/broker fixtures stay unchanged. Do not
    # enable optional browser/model/worker scenarios for this M3 main-flow check.
    for key in ('ATI_OPTIONS_CONTAINER_WORKER_IMAGE', 'ATI_OPTIONS_LOCAL_RECEIVER_TEST',
                'ATI_OPTIONS_STUDIO_UI_TEST', 'ATI_OPTIONS_ORCHESTRATOR_NETWORK_TEST', 'ATI_OPTIONS_CLOUD_SCHEMA_TEST'):
        base.pop(key, None)
    if worker_image:
        assert only == 'cloud', 'Original four worker tasks belong to the Cloud main flow'
        assert base.get('ATI_OPTIONS_CONTAINER_PARENT_NAME'), 'Name the isolated parent container explicitly'
        base.update(ATI_OPTIONS_CONTAINER_WORKER_IMAGE=worker_image,
            ATI_OPTIONS_CONTAINER_MODEL_WORKERS='true', ATI_OPTIONS_ORCHESTRATOR_NETWORK_TEST='true')
    cases = [
        ('cloud', 'tests/test_option_market_data_flow.py::test_option_catalog_snapshot_query_ack_and_worker_main'),
        ('algo-trader', 'tests/risk_service/test_options_guardian_inputs_mariadb.py::test_guardian_tracks_owned_open_and_close_quantities_through_independent_account_http')]
    if only == 'm4':
        cases = [
            ('algo-trader', 'tests/account/test_options_orders_integration_mariadb.py::test_full_account_refresh_and_checkpoint_recovery_use_orders_authority_and_block_external_changes'),
            ('algo-trader', 'tests/orders/test_options_fills_mariadb.py::test_out_of_order_corrections_and_bust_restate_same_fill_without_losing_actual_fees')]
    elif only == 'm5':
        cases = [('algo-trader', 'tests/orders/test_guarded_dispatch_flow_mariadb.py::test_cash_order_runs_through_orders_risk_account_runner_and_retains_one_native_receipt')]
    elif only == 'm6':
        cases = [('cloud', 'tests/test_options_multiday_promotion.py::test_original_multiday_replay_and_parent_child_template_promotion')]
    elif only != 'all':
        cases = [case for case in cases if case[0] == ('cloud' if only == 'cloud' else 'algo-trader')]
    results = []
    async with await asyncio.start_server(relay, '127.0.0.1', 13316):
        for repository, case in cases:
            path = cloud_root if repository=='cloud' else local_root
            env = dict(base, PYTHONPATH=str(path) + ':' + str(cloud_root / 'backend/src') + ':' + runtime)
            database = 'ati_options_test_' + ('cloud_' if repository == 'cloud' else 'local_') + uuid4().hex[:12]
            env['ATI_OPTIONS_TEST_DB_URL'] = base['ATI_OPTIONS_TEST_DB_URL'].rsplit('/', 1)[0] + '/' + database
            if repository == 'cloud':
                env['ATI_OPTIONS_CLOUD_SCHEMA_TEST'] = 'true'
            sql = (path / 'data' / ('cloud_platform.sql' if repository == 'cloud' else 'algo_trader.sql')).read_bytes()
            started = time.monotonic()
            try:
                await asyncio.to_thread(owned_database, database, sql)
                process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'pytest', '-q', '-s',
                    '--disable-warnings', '--tb=short', case, cwd=path, env=env)
                status = await process.wait()
            finally:
                await asyncio.to_thread(owned_database, database)
            results.append(dict(repository=repository, exit_code=status, seconds=round(time.monotonic()-started, 2)))
            if status:
                break
    print(json.dumps(dict(container_only=True, original_scenarios_unchanged=True, real_orders=False, results=results)))
    return 0 if len(results) == len(cases) and all(item['exit_code'] == 0 for item in results) else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--only', choices=['all', 'cloud', 'local', 'm4', 'm5', 'm6', 'templates'], default='all')
    parser.add_argument('--full-local', action='store_true', help='Continue the original Local regression beyond plan confirmation.')
    parser.add_argument('--worker-image', help='Run the original four Cloud tasks through container scheduler and worker agents.')
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.only, args.full_local, args.worker_image)))
