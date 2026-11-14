"""A log's spelling must not turn an incremental query into a full rebuild."""
import json
import hashlib
import os
import sqlite3

import pytest

from ati_shared_sdk.common.log_reader import LogReader, LogQuery
from src.server.log_index import IndexedLogReader, IndexedLogQuery
from ati_shared_sdk.common.retained_logs import MAX_RECORD_BYTES, RetainedLogError


@pytest.mark.parametrize("legacy_alias", [False, True])
def test_relative_absolute_and_detail_lookup_reuse_same_rows(tmp_path, monkeypatch, legacy_alias):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "logs/api/api.log"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps({"timestamp": "2026-11-14T08:00:00Z", "level": "INFO",
                                       "message": str(i)}) + "\n" for i in range(200)))
    root = path.parents[1]
    relative = path.relative_to(tmp_path)
    query = LogQuery(page_size=7)
    first = IndexedLogReader([("api", LogReader(relative))], root.relative_to(tmp_path)).fetch(query)
    assert first.total == 200
    if legacy_alias:
        # Existing installations have relative v1 database keys. Preserve that
        # materialized snapshot when upgrading, rather than rereading 200 rows.
        with sqlite3.connect(root / ".log-query-index-v1.sqlite3") as db:
            db.execute("UPDATE records SET path=?", (str(relative),))
            db.execute("UPDATE files SET path=?", (str(relative),))
    parsed = []
    original = LogReader._parse_line

    def counted(reader, line, sequence):
        parsed.append(sequence)
        return original(reader, line, sequence)

    monkeypatch.setattr(LogReader, "_parse_line", counted)
    second = IndexedLogReader([("api", LogReader(path))], root).fetch(query)
    assert second.total == 200
    assert second.entries == first.entries
    assert len(parsed) == 7
    digest = hashlib.sha256(second.entries[0].raw.encode()).hexdigest()
    parsed.clear()
    assert IndexedLogReader([("api", LogReader(relative))], root).find_record(digest) == second.entries[0].raw
    assert not parsed
    # A different working directory also uses the same physical cache safely.
    monkeypatch.chdir(tmp_path.parent)
    assert IndexedLogReader([("api", LogReader(path))], root).fetch(query).total == 200
    assert len(parsed) == 7


def test_duplicate_legacy_alias_is_not_counted_twice(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "logs/api/api.log"
    path.parent.mkdir(parents=True)
    path.write_text('one\ntwo\n')
    root = path.parents[1]
    reader = lambda: IndexedLogReader([("api", LogReader(path))], root)
    assert reader().fetch(LogQuery()).total == 2
    alias = str(path.relative_to(tmp_path))
    with sqlite3.connect(root / ".log-query-index-v1.sqlite3") as db:
        db.execute("INSERT INTO files SELECT ?,module,dev,ino,size,mtime,fingerprint,lines,retained FROM files", (alias,))
        db.execute("INSERT INTO records SELECT ?,line,timestamp,level,haystack,digest,raw,request_id FROM records", (alias,))
    result = reader().fetch(LogQuery())
    assert result.total == 2
    assert {e.message for e in result.entries} == {"one", "two"}


def test_alias_does_not_adopt_replaced_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "logs/api/api.log"
    path.parent.mkdir(parents=True)
    path.write_text("old\n")
    root = path.parents[1]
    reader = lambda: IndexedLogReader([("api", LogReader(path))], root)
    reader().fetch(LogQuery())
    with sqlite3.connect(root / ".log-query-index-v1.sqlite3") as db:
        db.execute("UPDATE records SET path=?", (str(path.relative_to(tmp_path)),))
        db.execute("UPDATE files SET path=?", (str(path.relative_to(tmp_path)),))
    replacement = path.with_suffix(".replacement")
    replacement.write_text("new\n")
    os.replace(replacement, path)
    assert [e.message for e in reader().fetch(LogQuery()).entries] == ["new"]


@pytest.mark.parametrize("invalid_append", [False, True])
def test_legacy_request_id_migration_backfills_growing_files_and_rolls_back_on_failure(tmp_path, invalid_append):
    path = tmp_path / 'logs/api/api.log'
    path.parent.mkdir(parents=True)
    path.write_text(''.join(json.dumps({'message': str(i), 'request_id': 'old-request'}) + '\n' for i in range(100)))
    root = path.parents[1]
    reader = lambda: IndexedLogReader([('api', LogReader(path))], root)
    reader().fetch(LogQuery())
    cache = root / '.log-query-index-v1.sqlite3'
    with sqlite3.connect(cache) as db:
        db.execute('ALTER TABLE records DROP COLUMN request_id')
    with path.open('a') as handle:
        handle.write('x' * (MAX_RECORD_BYTES + 1) if invalid_append else
                     json.dumps({'message': 'new', 'request_id': 'new-request'}) + '\n')
    if invalid_append:
        with pytest.raises(RetainedLogError):
            reader().fetch(IndexedLogQuery())
        with sqlite3.connect(cache) as db:
            assert 'request_id' not in {row[1] for row in db.execute('PRAGMA table_info(records)')}
            assert db.execute('SELECT count(*) FROM records').fetchone()[0] == 100
    else:
        assert reader().fetch(IndexedLogQuery(request_id='old-request')).total == 100
        assert reader().fetch(IndexedLogQuery(request_id='new-request')).total == 1
