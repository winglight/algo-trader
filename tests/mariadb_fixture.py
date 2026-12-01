"""Opt-in disposable MariaDB database. Test secrets never enter argv or logs."""
import json,os,subprocess
from contextlib import asynccontextmanager
from uuid import uuid4
from urllib.parse import quote, unquote, urlsplit
import pymysql
import pytest
from ati_shared_sdk.database import DatabaseSettings,create_async_engine


@asynccontextmanager
async def isolated_database():
    dsn = os.environ.get("ATI_AI_TEST_DB_DSN")
    if dsn:
        url = urlsplit(dsn)
        if url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Integration database must be local")
        host, port = url.hostname, url.port or 3306
        username, password = unquote(url.username or "root"), unquote(url.password or "")
    else:
        container = os.environ.get("ATI_AI_TEST_DB_CONTAINER")
        if not container:
            pytest.skip("Set ATI_AI_TEST_DB_CONTAINER or ATI_AI_TEST_DB_DSN to an isolated local MariaDB")
        details = json.loads(subprocess.check_output(["docker", "inspect", container]))[0]
        env = dict(value.split("=", 1) for value in details["Config"]["Env"] if "=" in value)
        password = env.get("MARIADB_ROOT_PASSWORD", env.get("MYSQL_ROOT_PASSWORD", ""))
        host, port, username = "127.0.0.1", int(details["NetworkSettings"]["Ports"]["3306/tcp"][0]["HostPort"]), "root"
    admin = pymysql.connect(host=host, port=port, user=username, password=password, autocommit=True)
    name='ati_copilot_test_'+uuid4().hex
    engine=None
    try:
        with admin.cursor() as cursor:
            cursor.execute('CREATE DATABASE '+name+' CHARACTER SET utf8mb4 COLLATE utf8mb4_bin')
        engine=create_async_engine(DatabaseSettings(dsn=f'mariadb://{quote(username,safe="")}:{quote(password,safe="")}@{host}:{port}/{name}'))
        yield engine
    finally:
        if engine is not None:
            await engine.dispose()
        with admin.cursor() as cursor:
            cursor.execute('DROP DATABASE IF EXISTS '+name)
        admin.close()
