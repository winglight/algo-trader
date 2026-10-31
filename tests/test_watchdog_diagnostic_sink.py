"""Isolated logging tests: never start Watchdog or connect to any service."""
import ast
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from types import ModuleType
from typing import Any, Callable, Mapping

import pytest


SOURCE = Path(__file__).resolve().parents[1] / 'tools/service_watchdog.py'


@pytest.fixture
def watchdog(tmp_path, monkeypatch):
    # Compile unchanged actual logging functions, excluding business imports/main.
    tree = ast.parse(SOURCE.read_text())
    names = {'configure_diagnostic_file_sink', '_diagnostic_log_path', '_state_path',
             '_redact_log_text', '_emit_log', '_log', '_utc_now'}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    module = ModuleType('tools.service_watchdog')
    module.__dict__.update(dict(Path=Path, os=os, json=json, logging=logging, re=re,
        threading=threading, time=time, datetime=datetime, timezone=timezone,
        Any=Any, Callable=Callable, Mapping=Mapping, _LOG_LOCK=threading.RLock(),
        _DIAGNOSTIC_FILE_SINK=None, _LOG_RECENT={}, _LOG_MAX_BYTES=5*1024*1024,
        _LOG_BACKUPS=3, _LOG_WRITE_FAILURE_AT=float('-inf')))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), 'exec'), module.__dict__)
    monkeypatch.setenv('SERVICE_WATCHDOG_STATE_PATH', str(tmp_path/'state.json'))
    return module


def test_default_legacy_sink_and_stdout(watchdog, capsys):
    watchdog._log('ordinary message', interval=0)
    path = watchdog._diagnostic_log_path()
    assert path.read_text() == capsys.readouterr().out
    watchdog._LOG_MAX_BYTES = 1
    watchdog._log('next message', interval=0)
    assert Path(str(path)+'.1').exists()


def test_hook_preserves_redaction_stdout_json(watchdog, capsys):
    received = []
    watchdog.configure_diagnostic_file_sink(lambda path, line: received.append((path, line)))
    watchdog._log('password=private-value ordinary', interval=0)
    out = capsys.readouterr().out
    assert received[0][1]+'\n' == out
    assert 'private-value' not in out
    assert '[redacted]' in json.loads(out)['message']
    assert not received[0][0].exists()


def test_hook_error_isolated_without_legacy_fallback(watchdog, capsys):
    def broken(*args):
        raise OSError('private path')
    watchdog.configure_diagnostic_file_sink(broken)
    watchdog._log('still visible', interval=0)
    output = capsys.readouterr().out
    assert 'still visible' in output and 'private path' not in output
    assert not watchdog._diagnostic_log_path().exists()


def test_hook_validation(watchdog):
    with pytest.raises(TypeError):
        watchdog.configure_diagnostic_file_sink('not callable')

