import { ChangeEvent, useEffect, useMemo, useState } from 'react';
import Modal from './Modal';
import styles from './LogsModal.module.css';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { fetchLogs, pollLogs } from '@store/thunks/logs';
import { resetFilters, setDateRange, setLevels, setPage, setPageSize, setSearch } from '@store/slices/logsSlice';

interface LogsModalProps {
  open: boolean;
  onClose: () => void;
}

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
};

const toInputValue = (value: string | null): string => {
  if (!value) {
    return '';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return '';
  }
  const pad = (num: number) => num.toString().padStart(2, '0');
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}T${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`;
};

const fromInputValue = (value: string): string | null => {
  if (!value) {
    return null;
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return null;
  }
  return parsed.toISOString();
};

function LogsModal({ open, onClose }: LogsModalProps) {
  const dispatch = useAppDispatch();
  const logsState = useAppSelector((state) => state.logs);
  const [searchInput, setSearchInput] = useState(logsState.filters.search);
  const [startInput, setStartInput] = useState(toInputValue(logsState.filters.start));
  const [endInput, setEndInput] = useState(toInputValue(logsState.filters.end));

  useEffect(() => {
    if (!open) {
      return;
    }
    if (logsState.status === 'idle') {
      void dispatch(fetchLogs(undefined));
    }
    const interval = window.setInterval(() => {
      void dispatch(pollLogs());
    }, 5000);
    return () => {
      window.clearInterval(interval);
    };
  }, [dispatch, logsState.status, open]);

  useEffect(() => {
    if (!open) {
      return;
    }
    setSearchInput(logsState.filters.search);
    setStartInput(toInputValue(logsState.filters.start));
    setEndInput(toInputValue(logsState.filters.end));
  }, [logsState.filters.end, logsState.filters.search, logsState.filters.start, open]);

  const levelOptions = useMemo(() => {
    if (logsState.availableLevels.length === 0) {
      return ['DEBUG', 'INFO', 'WARNING', 'ERROR'];
    }
    const unique = new Set(logsState.availableLevels.map((level) => level.toUpperCase()));
    return Array.from(unique.values()).sort();
  }, [logsState.availableLevels]);

  const totalPages = useMemo(() => {
    if (logsState.pageSize <= 0) {
      return 1;
    }
    const computed = Math.ceil(logsState.total / logsState.pageSize);
    if (computed > 0) {
      return computed;
    }
    return logsState.hasNext ? logsState.page + 1 : Math.max(logsState.page, 1);
  }, [logsState.hasNext, logsState.page, logsState.pageSize, logsState.total]);

  const toggleLevel = (level: string) => {
    const normalized = level.toUpperCase();
    const nextLevels = logsState.filters.levels.includes(normalized)
      ? logsState.filters.levels.filter((item) => item !== normalized)
      : [...logsState.filters.levels, normalized];
    dispatch(setLevels(nextLevels));
    void dispatch(fetchLogs({ page: 1, levels: nextLevels }));
  };

  const handleSearch = () => {
    dispatch(setSearch(searchInput.trim()));
    void dispatch(fetchLogs({ page: 1, search: searchInput.trim() }));
  };

  const handleReset = () => {
    dispatch(resetFilters());
    setSearchInput('');
    setStartInput('');
    setEndInput('');
    void dispatch(fetchLogs({ page: 1 }));
  };

  const handleStartChange = (event: ChangeEvent<HTMLInputElement>) => {
    const value = event.target.value;
    setStartInput(value);
    const iso = fromInputValue(value);
    dispatch(setDateRange({ start: iso, end: logsState.filters.end }));
    void dispatch(fetchLogs({ page: 1 }));
  };

  const handleEndChange = (event: ChangeEvent<HTMLInputElement>) => {
    const value = event.target.value;
    setEndInput(value);
    const iso = fromInputValue(value);
    dispatch(setDateRange({ start: logsState.filters.start, end: iso }));
    void dispatch(fetchLogs({ page: 1 }));
  };

  const handlePageChange = (next: number) => {
    if (next < 1 || next === logsState.page) {
      return;
    }
    dispatch(setPage(next));
    void dispatch(fetchLogs({ page: next }));
  };

  const handlePageSizeChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const nextSize = Number(event.target.value);
    if (!Number.isFinite(nextSize) || nextSize <= 0) {
      return;
    }
    dispatch(setPageSize(nextSize));
    void dispatch(fetchLogs({ page: 1, pageSize: nextSize }));
  };

  const levelClass = (level: string) => {
    const normalized = level.toUpperCase();
    if (normalized === 'ERROR' || normalized === 'CRITICAL' || normalized === 'FATAL') {
      return styles.levelError;
    }
    if (normalized === 'WARNING' || normalized === 'WARN') {
      return styles.levelWarning;
    }
    if (normalized === 'DEBUG') {
      return styles.levelDebug;
    }
    return styles.levelInfo;
  };

  const loading = logsState.status === 'loading';

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="日志面板"
      subtitle="实时追踪后台关键日志，支持筛选与快速检索"
      size="lg"
    >
      <div className={styles.container}>
        <div className={styles.toolbar}>
          <div className={styles.field}>
            <label className={styles.label} htmlFor="logSearch">
              关键字检索
            </label>
            <input
              id="logSearch"
              className={styles.input}
              type="text"
              placeholder="输入关键字"
              value={searchInput}
              onChange={(event) => setSearchInput(event.target.value)}
            />
          </div>
          <div className={styles.field}>
            <label className={styles.label} htmlFor="logStart">
              起始时间
            </label>
            <input
              id="logStart"
              className={styles.input}
              type="datetime-local"
              value={startInput}
              onChange={handleStartChange}
            />
          </div>
          <div className={styles.field}>
            <label className={styles.label} htmlFor="logEnd">
              结束时间
            </label>
            <input
              id="logEnd"
              className={styles.input}
              type="datetime-local"
              value={endInput}
              onChange={handleEndChange}
            />
          </div>
          <div className={styles.field}>
            <label className={styles.label} htmlFor="logPageSize">
              每页条数
            </label>
            <select
              id="logPageSize"
              className={styles.select}
              value={logsState.pageSize}
              onChange={handlePageSizeChange}
            >
              {[25, 50, 100].map((size) => (
                <option key={size} value={size}>
                  {size}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div className={styles.levels}>
          {levelOptions.map((level) => {
            const active = logsState.filters.levels.includes(level);
            return (
              <button
                key={level}
                type="button"
                className={`${styles.levelChip} ${active ? styles.levelChipActive : ''}`.trim()}
                onClick={() => toggleLevel(level)}
              >
                {level}
              </button>
            );
          })}
        </div>
        <div className={styles.actions}>
          <button type="button" className={styles.actionButton} onClick={handleSearch} disabled={loading}>
            {loading ? '查询中…' : '应用筛选'}
          </button>
          <button type="button" className={styles.actionButton} onClick={handleReset}>
            重置筛选
          </button>
        </div>
        <div className={styles.tableWrapper}>
          <table className={styles.table}>
            <thead>
              <tr>
                <th style={{ width: '12%' }}>时间</th>
                <th style={{ width: '8%' }}>级别</th>
                <th style={{ width: '15%' }}>来源</th>
                <th>内容</th>
              </tr>
            </thead>
            <tbody>
              {logsState.entries.map((log) => (
                <tr key={log.sequence}>
                  <td>{formatTimestamp(log.timestamp)}</td>
                  <td>
                    <span className={`${styles.levelBadge} ${levelClass(log.level ?? 'INFO')}`.trim()}>
                      {log.level ?? 'INFO'}
                    </span>
                  </td>
                  <td>{log.logger ?? '—'}</td>
                  <td>{log.message || log.raw || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {!logsState.entries.length && !loading ? <div className={styles.empty}>暂无日志记录。</div> : null}
        </div>
        <div className={styles.pagination}>
          <div>第 {logsState.page} / {totalPages} 页</div>
          <div className={styles.pageControls}>
            <button type="button" className={styles.pageButton} onClick={() => handlePageChange(logsState.page - 1)}>
              上一页
            </button>
            <button type="button" className={styles.pageButton} onClick={() => handlePageChange(logsState.page + 1)}>
              下一页
            </button>
          </div>
        </div>
      </div>
    </Modal>
  );
}

export default LogsModal;
