"""Opt-in disposable MariaDB database. Test secrets never enter argv or logs."""
import json,os,subprocess
from contextlib import asynccontextmanager
from uuid import uuid4
from urllib.parse import quote
import pymysql
import pytest
from ati_shared_sdk.database import DatabaseSettings,create_async_engine


@asynccontextmanager
async def isolated_database():
    container=os.environ.get('ATI_AI_TEST_DB_CONTAINER')
    if not container:
        pytest.skip('Set ATI_AI_TEST_DB_CONTAINER to an isolated MariaDB test container')
    details=json.loads(subprocess.check_output(['docker','inspect',container]))[0]
    env=dict(value.split('=',1) for value in details['Config']['Env'] if '=' in value)
    password=env.get('MARIADB_ROOT_PASSWORD',env.get('MYSQL_ROOT_PASSWORD',''))
    port=int(details['NetworkSettings']['Ports']['3306/tcp'][0]['HostPort'])
    admin=pymysql.connect(host='127.0.0.1',port=port,user='root',password=password,autocommit=True)
    name='ati_copilot_test_'+uuid4().hex
    engine=None
    try:
        with admin.cursor() as cursor:
            cursor.execute('CREATE DATABASE '+name+' CHARACTER SET utf8mb4 COLLATE utf8mb4_bin')
        engine=create_async_engine(DatabaseSettings(dsn=f'mariadb://root:{quote(password,safe="")}@127.0.0.1:{port}/{name}'))
        yield engine
    finally:
        if engine is not None:
            await engine.dispose()
        with admin.cursor() as cursor:
            cursor.execute('DROP DATABASE IF EXISTS '+name)
        admin.close()
