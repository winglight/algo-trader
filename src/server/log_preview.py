"""Bounded, server-filtered recent pages; indexing never blocks the first view."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import os
import threading

from ati_shared_sdk.common.log_reader import AggregateLogPage, LogQuery, _SEQUENCE_OFFSET
from .log_index import IndexedLogReader

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="retained-log-index")
_jobs = {}
_jobs_lock = threading.Lock()
_MAX_JOBS = 16
_MAX_BYTES = 1024 * 1024
_MAX_FILE_BYTES = 64 * 1024
_MAX_RECORDS = 1500


def _reader(readers, root):
    budget = getattr(readers[0][1], '_retained_budget', None) if readers else None
    return IndexedLogReader(readers, root, budget=replace(budget) if budget is not None else None)


def _start_index(readers, root):
    key = (os.path.abspath(root), tuple(sorted((name, os.path.abspath(reader.path)) for name, reader in readers)))
    with _jobs_lock:
        for old in list(_jobs):
            if _jobs[old].done():
                del _jobs[old]
        if key not in _jobs and len(_jobs) < _MAX_JOBS:
            _jobs[key] = _executor.submit(_reader(readers, root).fetch, LogQuery(page_size=1))
        return _jobs.get(key)


def recent_page(readers, root, query):
    indexed = _reader(readers, root)
    cached = indexed.fetch_cached(query)
    if cached is not None:
        return cached, True, None
    # Start exactly one background index per source scope, independent of the
    # filter text. Further requests/closed dialogs never create a polling loop.
    future = _start_index(readers, root)
    indexed = _reader(readers, root)
    opened = indexed._open_sources()
    remaining_bytes, remaining_records = _MAX_BYTES, _MAX_RECORDS
    complete = True
    entries, levels = [], set()
    modules = [name for name, _ in indexed.sources]
    try:
        # A bounded suffix from each source prevents one noisy module from
        # monopolizing the preview. Archives participate in the same budget.
        per_file = min(_MAX_FILE_BYTES, _MAX_BYTES // max(1, len(opened)))
        for module, path, retained, fd, info, parser in opened:
            size = min(info.st_size, per_file, remaining_bytes)
            start = info.st_size - size
            data = os.pread(fd, size, start)
            remaining_bytes -= len(data)
            if len(data) != size:
                complete = False
            if start:
                complete = False
                cut = data.find(b"\n")
                start += cut + 1 if cut >= 0 else len(data)
                data = data[cut + 1:] if cut >= 0 else b""
            # Parse only the newest bounded records. All business filtering,
            # ordering and paging happen here, before anything reaches a client.
            lines = data.splitlines()
            capacity = min(remaining_records, max(1, _MAX_RECORDS // max(1, len(opened))))
            truncated = len(lines) > capacity
            if truncated:
                complete = False
                lines = lines[-capacity:] if capacity else []
            remaining_records -= len(lines)
            line_index = 0
            for offset, raw in enumerate(lines):
                text = raw.decode("utf-8", errors="ignore").strip()
                if not text:
                    continue
                sequence = line_index
                line_index += 1
                if start or retained or truncated:
                    sequence = -1 - int(hashlib.sha256((path + str(start) + str(offset)).encode()).hexdigest()[:12], 16)
                elif len(modules) > 1:
                    sequence += modules.index(module) * _SEQUENCE_OFFSET
                entry = parser._parse_line(text, sequence)
                if entry is None or parser._should_skip(entry):
                    continue
                if entry.level:
                    levels.add(entry.level)
                if query.request_id and query.request_id.strip().lower() not in (entry.request_id or "").lower():
                    continue
                if not parser._apply_filters([entry], query):
                    continue
                entries.append((replace(entry, retained=retained, source_module=module), offset, path))
        entries.sort(key=lambda item: (item[0].timestamp.timestamp() if item[0].timestamp else float("-inf"),
                                      item[0].source_module or "", not item[0].retained, item[1], item[2]), reverse=True)
        page, limit = max(1, query.page), min(500, max(1, query.page_size))
        # Deeper pages need the complete index; never paginate a partial suffix
        # and present it as an exhaustive filtered result.
        preview_limit = min(limit, 20, max(1, _MAX_RECORDS // max(1, len(opened))))
        selected = [item[0] for item in entries[(page - 1) * limit:page * limit]] if complete else (
            [item[0] for item in entries[:preview_limit]] if page == 1 else [])
        updated = max((info.st_mtime for _, _, _, _, info, _ in opened), default=None)
        error = None
        if not complete and future is not None and future.done():
            try:
                future.result()
            except Exception:
                error = "log_index_failed"
        return AggregateLogPage(entries=tuple(selected), total=len(entries) if complete else None,
                                page=page, page_size=limit, has_next=complete and page * limit < len(entries),
                                available_levels=tuple(sorted(levels)), generated_at=datetime.now(timezone.utc),
                                source_paths=tuple(reader.path for _, reader in indexed.sources),
                                source_updated_at=datetime.fromtimestamp(updated, timezone.utc) if updated else None), complete, error
    finally:
        for _, _, _, fd, _, _ in opened:
            os.close(fd)
