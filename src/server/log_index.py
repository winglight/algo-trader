"""Incremental, disk-backed retained log queries with bounded memory.

The index is private server state, not a download. Files remain authoritative:
every query validates the native rotation allowlist and synchronizes changes
before publishing an exact count/page. No partial query is returned on failure.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import threading
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ati_shared_sdk.common.log_reader import AggregateLogPage, LogReader, _SEQUENCE_OFFSET
from ati_shared_sdk.common.retained_logs import (
    MAX_DIRECTORY_ENTRIES, MAX_FILES, MAX_RECORD_BYTES,
    RetainedLogBudget, RetainedLogError, _directory, _is_backup,
)

_lock = threading.Lock()


class IndexedLogReader:
    def __init__(self, readers, root: Path, *, budget: RetainedLogBudget | None = None):
        self.sources = sorted(readers)
        self.root = root
        self.budget = budget or RetainedLogBudget()

    def _open_sources(self):
        opened, identities = [], set()
        try:
            for module, reader in self.sources:
                with _directory(reader.path, self.root) as (directory_fd, base):
                    names = []
                    with os.scandir(directory_fd) as entries:
                        for index, entry in enumerate(entries):
                            self.budget.consume(directory_entries=1)
                            if index >= MAX_DIRECTORY_ENTRIES:
                                raise RetainedLogError("scan_limit")
                            if entry.name == base or _is_backup(entry.name, base):
                                names.append(entry.name)
                    if len(names) > MAX_FILES:
                        raise RetainedLogError("scan_limit")
                    for name in sorted(names):
                        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
                        info = os.fstat(fd)
                        if not stat.S_ISREG(info.st_mode):
                            os.close(fd)
                            raise RetainedLogError("unsafe_path")
                        identity = (info.st_dev, info.st_ino)
                        if identity in identities:
                            os.close(fd)
                            continue
                        identities.add(identity)
                        opened.append((module, str(reader.path.parent / name), name != base, fd, info, reader))
                        self.budget.consume(files=1)
            return opened
        except Exception:
            for _, _, _, fd, _, _ in opened:
                os.close(fd)
            raise

    @staticmethod
    def _fingerprint(fd, size):
        return hashlib.sha256(os.pread(fd, min(size, 4096), max(0, size - 4096))).hexdigest()

    def _connect(self):
        path = self.root / ".log-query-index-v1.sqlite3"
        # Refuse symlinks and create the private cache with restrictive mode.
        try:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise RetainedLogError("unsafe_path") from exc
        os.fchmod(fd, 0o600)
        os.close(fd)
        db = sqlite3.connect(path, timeout=30)
        db.execute("PRAGMA cache_size=-8192")
        db.execute("PRAGMA max_page_count=524288")  # bounded 2 GiB derived cache
        db.executescript("""
            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY, module TEXT, dev INTEGER, ino INTEGER,
                size INTEGER, mtime INTEGER, fingerprint TEXT, lines INTEGER, retained INTEGER);
            CREATE TABLE IF NOT EXISTS records (
                path TEXT, line INTEGER, timestamp REAL, level TEXT, haystack TEXT,
                digest TEXT, raw TEXT, PRIMARY KEY(path, line));
            CREATE INDEX IF NOT EXISTS records_time ON records(timestamp DESC);
            CREATE INDEX IF NOT EXISTS records_digest ON records(path, digest);
        """)
        return db

    def _sync(self, db, opened):
        selected = {module for module, _ in self.sources}
        live = {path for _, path, *_ in opened}
        for path, module in db.execute("SELECT path,module FROM files").fetchall():
            if module in selected and path not in live:
                db.execute("DELETE FROM records WHERE path=?", (path,))
                db.execute("DELETE FROM files WHERE path=?", (path,))
        for module, path, retained, fd, info, reader in opened:
            old = db.execute("SELECT dev,ino,size,mtime,fingerprint,lines FROM files WHERE path=?", (path,)).fetchone()
            offset, line_index = 0, 0
            if old and (old[0], old[1]) == (info.st_dev, info.st_ino) and old[2] <= info.st_size:
                if self._fingerprint(fd, old[2]) == old[4] and (old[2] < info.st_size or old[3] == info.st_mtime_ns):
                    if old[2] == info.st_size and old[3] == info.st_mtime_ns:
                        db.execute("UPDATE files SET retained=?,module=? WHERE path=?", (retained, module, path))
                        continue
                    # Re-read an incomplete final record when the writer appends.
                    if old[2] == 0 or os.pread(fd, 1, old[2] - 1) == b"\n":
                        offset, line_index = old[2], old[5]
            if offset == 0:
                db.execute("DELETE FROM records WHERE path=?", (path,))
            with os.fdopen(os.dup(fd), "rb") as handle:
                handle.seek(offset)
                remaining = info.st_size - offset
                while remaining:
                    raw = handle.readline(min(remaining, MAX_RECORD_BYTES + 1))
                    if not raw:
                        raise RetainedLogError("source_changed")
                    remaining -= len(raw)
                    if len(raw) > MAX_RECORD_BYTES:
                        raise RetainedLogError("record_too_large")
                    text = raw.decode("utf-8", errors="ignore").strip()
                    if not text:
                        continue
                    entry = reader._parse_line(text, line_index)
                    line_index += 1
                    if entry is None or reader._should_skip(entry):
                        continue
                    haystack = " ".join((entry.message, entry.logger or "", entry.request_id or "",
                                         json.dumps(entry.context, ensure_ascii=False) if entry.context else "")).lower()
                    db.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?)", (
                        path, entry.sequence, entry.timestamp.timestamp() if entry.timestamp else None,
                        entry.level, haystack, hashlib.sha256(text.encode()).hexdigest(), text))
            if os.fstat(fd).st_size < info.st_size:
                raise RetainedLogError("source_changed")
            db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?)", (
                path, module, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                self._fingerprint(fd, info.st_size), line_index, retained))

    def fetch(self, query):
        return self._query(query=query)

    def find_record(self, digest):
        return self._query(digest=digest)

    def _query(self, *, query=None, digest=None):
        with _lock:
            try:
                opened = self._open_sources()
            except OSError as exc:
                raise RetainedLogError("unsafe_path") from exc
            try:
                with closing(self._connect()) as db, db:
                    self._sync(db, opened)
                    modules = [module for module, _ in self.sources]
                    where = ["f.module IN (" + ",".join("?" for _ in modules) + ")"]
                    params = list(modules)
                    join = " FROM records r JOIN files f ON f.path=r.path "
                    if digest is not None:
                        row = db.execute("SELECT r.raw" + join + "WHERE " + where[0] + " AND r.digest=? LIMIT 1", (*params, digest)).fetchone()
                        return row[0] if row else None
                    available = tuple(row[0] for row in db.execute("SELECT DISTINCT r.level" + join + "WHERE " + where[0] + " AND r.level IS NOT NULL ORDER BY r.level", params))
                    if query.levels:
                        where.append("r.level IN (" + ",".join("?" for _ in query.levels) + ")")
                        params.extend(level.upper() for level in query.levels)
                    for value, sign in ((query.start, ">="), (query.end, "<=")):
                        if value:
                            where.append(f"(r.timestamp IS NULL OR r.timestamp {sign} ?)")
                            params.append(LogReader._normalize_query_datetime(value).timestamp())
                    if query.search and query.search.strip():
                        where.append("instr(r.haystack, ?) > 0")
                        params.append(query.search.strip().lower())
                    clause = " WHERE " + " AND ".join(where)
                    total = db.execute("SELECT count(*)" + join + clause, params).fetchone()[0]
                    size, page = max(1, min(query.page_size, 500)), max(1, query.page)
                    rows = db.execute("SELECT r.raw,r.line,f.retained,f.module,r.path" + join + clause +
                                      " ORDER BY r.timestamp DESC, f.module DESC, f.retained ASC, r.line DESC, f.path DESC LIMIT ? OFFSET ?",
                                      (*params, size, (page - 1) * size))
                    entries = []
                    parsers = dict(self.sources)
                    for raw, line, retained, module, path in rows:
                        self.budget.consume(size=len(raw.encode()))
                        # Stable negative archive identities cannot advance the active SSE cursor.
                        sequence = (-1 - int(hashlib.sha256((path + str(line)).encode()).hexdigest()[:12], 16) % (_SEQUENCE_OFFSET - 1)
                                    if retained else line)
                        if len(modules) > 1 and not retained:
                            sequence += modules.index(module) * _SEQUENCE_OFFSET
                        entries.append(replace(parsers[module]._parse_line(raw, sequence), retained=bool(retained), source_module=module))
                    updated = max((info.st_mtime for _, _, _, _, info, _ in opened), default=None)
                    return AggregateLogPage(
                        entries=tuple(entries), total=total, page=page, page_size=size,
                        has_next=page * size < total, available_levels=available,
                        generated_at=datetime.now(timezone.utc),
                        source_paths=tuple(reader.path for _, reader in self.sources),
                        source_updated_at=datetime.fromtimestamp(updated, timezone.utc) if updated else None)
            except sqlite3.Error as exc:
                raise RetainedLogError("index_unavailable") from exc
            finally:
                for _, _, _, fd, _, _ in opened:
                    os.close(fd)
