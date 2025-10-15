import { ChangeEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Modal from './Modal';
import styles from './LogsModal.module.css';
import { DEFAULT_LOG_LEVELS, expandLevels, sortLevels } from '../../utils/logLevels';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { fetchLogs, pollLogs } from '@store/thunks/logs';
import {
  resetFilters,
  setAutoTail,
  setDateRange,
  setLevels,
  setModule,
  setPage,
  setRange,
  setRequestId,
  setSearch
} from '@store/slices/logsSlice';

interface LogsModalProps {
  open: boolean;
  onClose: () => void;
}

const RANGE_OPTIONS: Array<{ value: 'today' | 'week' | 'custom'; label: string }> = [
  { value: 'today', label: '今日' },
  { value: 'week', label: '近一周' },
  { value: 'custom', label: '自定义' }
];

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  })}`;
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
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}T${pad(
    parsed.getHours()
  )}:${pad(parsed.getMinutes())}`;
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

const normalize = (value: string | null | undefined): string => value?.trim() ?? '';

const resolveRange = (
  range: 'today' | 'week' | 'custom',
  customStart: string,
  customEnd: string
): { start: string | null; end: string | null } => {
  if (range === 'custom') {
    return { start: fromInputValue(customStart), end: fromInputValue(customEnd) };
  }
  const now = new Date();
  const end = now.toISOString();
  const startDate = new Date(now);
  if (range === 'today') {
    startDate.setHours(0, 0, 0, 0);
  } else {
    startDate.setDate(now.getDate() - 6);
    startDate.setHours(0, 0, 0, 0);
  }
  return { start: startDate.toISOString(), end };
};

function LogsModal({ open, onClose }: LogsModalProps) {
  const dispatch = useAppDispatch();
  const logsState = useAppSelector((state) => state.logs);
  const [moduleSelect, setModuleSelect] = useState(logsState.filters.module);
  const [rangeSelect, setRangeSelect] = useState(logsState.filters.range);
  const [levelSelect, setLevelSelect] = useState(() => logsState.filters.levels[0] ?? 'all');
  const [requestInput, setRequestInput] = useState(logsState.filters.requestId);
  const [searchInput, setSearchInput] = useState(logsState.filters.search);
  const [customStart, setCustomStart] = useState(toInputValue(logsState.filters.start));
  const [customEnd, setCustomEnd] = useState(toInputValue(logsState.filters.end));
  const logStreamRef = useRef<HTMLDivElement | null>(null);

  const filtersSnapshotRef = useRef<{
    moduleSelect: string;
    rangeSelect: 'today' | 'week' | 'custom';
    levelSelect: string;
    requestInput: string;
    searchInput: string;
    customStart: string;
    customEnd: string;
  }>({
    moduleSelect,
    rangeSelect,
    levelSelect,
    requestInput,
    searchInput,
    customStart,
    customEnd
  });

  filtersSnapshotRef.current = {
    moduleSelect,
    rangeSelect,
    levelSelect,
    requestInput,
    searchInput,
    customStart,
    customEnd
  };

  useEffect(() => {
    if (!open) {
      return;
    }
    if (logsState.status === 'idle') {
      void dispatch(fetchLogs(undefined));
    }
  }, [dispatch, logsState.status, open]);

  useEffect(() => {
    if (!open || !logsState.autoTail) {
      return;
    }
    const interval = window.setInterval(() => {
      void dispatch(pollLogs());
    }, 5000);
    return () => {
      window.clearInterval(interval);
    };
  }, [dispatch, logsState.autoTail, open]);

  useEffect(() => {
    if (!open) {
      return;
    }
    setModuleSelect(logsState.filters.module);
    setRangeSelect(logsState.filters.range);
    setLevelSelect(logsState.filters.levels[0] ?? 'all');
    setRequestInput(logsState.filters.requestId);
    setSearchInput(logsState.filters.search);
    setCustomStart(toInputValue(logsState.filters.start));
    setCustomEnd(toInputValue(logsState.filters.end));
  }, [
    logsState.filters.end,
    logsState.filters.levels,
    logsState.filters.module,
    logsState.filters.range,
    logsState.filters.requestId,
    logsState.filters.search,
    logsState.filters.start,
    open
  ]);

  const levelOptions = useMemo(() => {
    const ordered = sortLevels([...DEFAULT_LOG_LEVELS, ...logsState.availableLevels]);
    return ['all', ...ordered];
  }, [logsState.availableLevels]);

  const moduleOptions = useMemo(() => {
    const modules = logsState.availableModules.length > 0 ? logsState.availableModules : [];
    const unique = new Set<string>();
    modules.forEach((module) => {
      if (module && module.trim()) {
        unique.add(module.trim());
      }
    });
    const sorted = Array.from(unique.values()).sort((a, b) => a.localeCompare(b));
    const currentModule = logsState.filters.module;
    if (currentModule && currentModule !== 'all') {
      unique.add(currentModule);
    }
    if (moduleSelect && moduleSelect !== 'all') {
      unique.add(moduleSelect);
    }
    const sortedWithCurrent = Array.from(unique.values()).sort((a, b) => a.localeCompare(b));
    return ['all', ...sortedWithCurrent];
  }, [logsState.availableModules, logsState.filters.module, moduleSelect]);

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

  const filteredEntries = useMemo(() => {
    const moduleTokens =
      logsState.filters.module && logsState.filters.module !== 'all'
        ? logsState.filters.module
            .split(',')
            .map((token) => token.trim().toLowerCase())
            .filter(Boolean)
        : [];
    const requestTerm = normalize(logsState.filters.requestId).toLowerCase();
    const searchTerm = normalize(logsState.filters.search).toLowerCase();
    const levelFilter = expandLevels(logsState.filters.levels);

    return logsState.entries.filter((entry) => {
      if (moduleTokens.length > 0) {
        const logger = normalize(entry.logger).toLowerCase();
        const moduleMatch = moduleTokens.some((token) => logger.includes(token));
        if (!moduleMatch) {
          return false;
        }
      }
      if (requestTerm) {
        const request = normalize(entry.requestId).toLowerCase();
        if (!request.includes(requestTerm)) {
          return false;
        }
      }
      if (searchTerm) {
        const haystack = [entry.message, entry.raw, entry.logger, entry.requestId]
          .map((item) => normalize(item).toLowerCase())
          .join('\n');
        if (!haystack.includes(searchTerm)) {
          return false;
        }
      }
      if (levelFilter.length > 0) {
        const level = (entry.level ?? 'INFO').toUpperCase();
        if (!levelFilter.includes(level)) {
          return false;
        }
      }
      return true;
    });
  }, [logsState.entries, logsState.filters]);

  const sortedEntries = useMemo(
    () => [...filteredEntries].sort((a, b) => a.sequence - b.sequence),
    [filteredEntries]
  );

  useEffect(() => {
    if (!open || !logsState.autoTail) {
      return;
    }
    const container = logStreamRef.current;
    if (container) {
      container.scrollTop = container.scrollHeight;
    }
  }, [sortedEntries, logsState.autoTail, open]);

  const statusText = useMemo(() => {
    if (logsState.streamStatus === 'failed') {
      return logsState.streamError ?? '实时日志更新失败';
    }
    if (logsState.streamStatus === 'polling') {
      return '拉取最新日志…';
    }
    if (logsState.streamStatus === 'active') {
      return '实时跟踪中';
    }
    if (logsState.status === 'loading') {
      return '加载日志中…';
    }
    return '准备就绪';
  }, [logsState.status, logsState.streamError, logsState.streamStatus]);

  const loading = logsState.status === 'loading';

  const handleApplyFilters = useCallback(() => {
    const {
      searchInput: currentSearch,
      requestInput: currentRequest,
      rangeSelect: currentRange,
      customStart: currentCustomStart,
      customEnd: currentCustomEnd,
      levelSelect: currentLevel,
      moduleSelect: currentModule
    } = filtersSnapshotRef.current;

    const trimmedSearch = currentSearch.trim();
    const trimmedRequest = currentRequest.trim();
    const { start, end } = resolveRange(currentRange, currentCustomStart, currentCustomEnd);
    const baseLevels = currentLevel === 'all' ? [] : [currentLevel.toUpperCase()];
    const expandedLevels = expandLevels(baseLevels);
    const selectedModule = currentModule || 'all';

    dispatch(setRange(currentRange));
    dispatch(setModule(selectedModule));
    dispatch(setRequestId(trimmedRequest));
    dispatch(setSearch(trimmedSearch));
    dispatch(setDateRange({ start, end }));
    dispatch(setLevels(baseLevels));
    dispatch(setPage(1));
    void dispatch(
      fetchLogs({
        page: 1,
        start: start ?? undefined,
        end: end ?? undefined,
        levels: expandedLevels.length ? expandedLevels : undefined,
        search: trimmedSearch || undefined,
        module: selectedModule
      })
    );
  }, [dispatch]);

  const applyDebounceRef = useRef<number | null>(null);

  const scheduleApply = useCallback(
    (updater: () => void) => {
      updater();
      if (applyDebounceRef.current !== null) {
        window.clearTimeout(applyDebounceRef.current);
      }
      applyDebounceRef.current = window.setTimeout(() => {
        applyDebounceRef.current = null;
        handleApplyFilters();
      }, 350);
    },
    [handleApplyFilters]
  );

  useEffect(() => {
    return () => {
      if (applyDebounceRef.current !== null) {
        window.clearTimeout(applyDebounceRef.current);
      }
    };
  }, []);

  const handleReset = () => {
    if (applyDebounceRef.current !== null) {
      window.clearTimeout(applyDebounceRef.current);
      applyDebounceRef.current = null;
    }
    dispatch(resetFilters());
    dispatch(setAutoTail(true));
    setModuleSelect('all');
    setRangeSelect('today');
    setLevelSelect('all');
    setRequestInput('');
    setSearchInput('');
    setCustomStart('');
    setCustomEnd('');
    void dispatch(fetchLogs({ page: 1 }));
  };

  const handlePageChange = (next: number) => {
    if (next < 1 || next === logsState.page) {
      return;
    }
    dispatch(setPage(next));
    if (next !== 1 && logsState.autoTail) {
      dispatch(setAutoTail(false));
    }
    void dispatch(fetchLogs({ page: next }));
  };

  const handleToggleTail = (event: ChangeEvent<HTMLInputElement>) => {
    const enabled = event.target.checked;
    dispatch(setAutoTail(enabled));
    if (enabled) {
      void dispatch(pollLogs());
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="日志面板" size="lg">
      <div className={styles.container}>
        <div className={styles.controlSection}>
          <div className={styles.controlRow}>
            <div className={styles.field}>
              <label className={styles.label} htmlFor="logModule">
                模块
              </label>
              <select
                id="logModule"
                className={styles.select}
                value={moduleSelect}
                onChange={(event) => scheduleApply(() => setModuleSelect(event.target.value))}
              >
                {moduleOptions.map((option) => (
                  <option key={option} value={option}>
                    {option === 'all' ? '全部模块' : option}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.label} htmlFor="logRange">
                时间范围
              </label>
              <select
                id="logRange"
                className={styles.select}
                value={rangeSelect}
                onChange={(event) =>
                  scheduleApply(() => setRangeSelect(event.target.value as 'today' | 'week' | 'custom'))
                }
              >
                {RANGE_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.label} htmlFor="logLevel">
                日志级别
              </label>
              <select
                id="logLevel"
                className={styles.select}
                value={levelSelect}
                onChange={(event) => scheduleApply(() => setLevelSelect(event.target.value))}
              >
                {levelOptions.map((level) => (
                  <option key={level} value={level}>
                    {level === 'all' ? '全部' : level}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.label} htmlFor="logRequest">
                请求标识
              </label>
              <input
                id="logRequest"
                className={styles.input}
                type="text"
                placeholder="Request ID / Trace"
                value={requestInput}
                onChange={(event) => scheduleApply(() => setRequestInput(event.target.value))}
              />
            </div>
            <div className={styles.field}>
              <label className={styles.label} htmlFor="logSearch">
                搜索文本
              </label>
              <input
                id="logSearch"
                className={styles.input}
                type="text"
                placeholder="关键字 / 正则"
                value={searchInput}
                onChange={(event) => scheduleApply(() => setSearchInput(event.target.value))}
              />
            </div>
          </div>
          {rangeSelect === 'custom' ? (
            <div className={styles.controlRow}>
              <div className={styles.field}>
                <label className={styles.label} htmlFor="logStart">
                  起始时间
                </label>
                <input
                  id="logStart"
                  className={styles.input}
                  type="datetime-local"
                  value={customStart}
                  onChange={(event) => scheduleApply(() => setCustomStart(event.target.value))}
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
                  value={customEnd}
                  onChange={(event) => scheduleApply(() => setCustomEnd(event.target.value))}
                />
              </div>
            </div>
          ) : null}
          <div className={styles.actionsRow}>
            <button type="button" className={styles.secondaryButton} onClick={handleReset}>
              重置
            </button>
            <span className={styles.autoHint}>筛选条件变更后会自动刷新</span>
          </div>
        </div>
        <div className={styles.secondaryBar}>
          <div className={styles.pagination}>
            <button
              type="button"
              className={styles.pageButton}
              onClick={() => handlePageChange(logsState.page - 1)}
            >
              上一页
            </button>
            <button
              type="button"
              className={styles.pageButton}
              onClick={() => handlePageChange(logsState.page + 1)}
            >
              下一页
            </button>
          </div>
          <label className={styles.tailToggle}>
            <input
              type="checkbox"
              checked={logsState.autoTail}
              onChange={handleToggleTail}
            />
            <span className={styles.tailLabel}>自动跟随</span>
          </label>
          <div className={styles.status}>{statusText}</div>
        </div>
        <div className={styles.logStream} ref={logStreamRef}>
          {sortedEntries.map((entry) => {
            const level = (entry.level ?? 'INFO').toUpperCase();
            return (
              <div
                key={entry.sequence}
                className={`${styles.logLine} ${styles[`level-${level.toLowerCase()}`] ?? ''}`.trim()}
              >
                <span className={styles.time}>{formatTimestamp(entry.timestamp)}</span>
                <span className={styles.level}>{level}</span>
                <span className={styles.logger}>{entry.logger ?? '—'}</span>
                {entry.requestId ? (
                  <span className={styles.request}>{entry.requestId}</span>
                ) : null}
                <span className={styles.message}>{entry.message || entry.raw || '—'}</span>
              </div>
            );
          })}
          {!sortedEntries.length && !loading ? (
            <div className={styles.empty}>暂无日志记录。</div>
          ) : null}
          {loading ? <div className={styles.loading}>正在加载日志...</div> : null}
        </div>
        <div className={styles.metaRow}>
          <div className={styles.pageInfo}>
            第 {logsState.page} / {totalPages} 页
          </div>
          <div className={styles.metaDetails}>
            {logsState.sourcePaths.length > 0 ? (
              <span title={logsState.sourcePaths.join('\n')}>
                源文件：{logsState.sourcePaths.length} 个
              </span>
            ) : logsState.sourcePath ? (
              <span>源：{logsState.sourcePath}</span>
            ) : null}
            {logsState.sourceUpdatedAt ? (
              <span>更新：{formatTimestamp(logsState.sourceUpdatedAt)}</span>
            ) : null}
            {logsState.generatedAt ? (
              <span>快照：{formatTimestamp(logsState.generatedAt)}</span>
            ) : null}
          </div>
        </div>
      </div>
    </Modal>
  );
}

export default LogsModal;
