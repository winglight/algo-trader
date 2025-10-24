import clsx from 'clsx';
import type {
  ScannerRuntimeState,
  StrategyDetailSummary,
  StrategyItem
} from '@features/dashboard/types';
import panelStyles from '../StrategyDetailPanel.module.css';
import styles from './ScannerSummarySection.module.css';

interface ScannerSummarySectionProps {
  strategy: StrategyItem | null;
  summary: StrategyDetailSummary | null;
  runtime: ScannerRuntimeState | null;
  refreshedAt?: string | null;
  streamingEnabled: boolean;
  controlsDisabled: boolean;
  controlsDisabledReason?: string | null;
  onRunScan?: () => void;
  onToggleStreaming?: (next: boolean) => void;
}

const WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString('zh-CN', { hour12: false });
};

const formatNumber = (value: unknown): string => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value.toLocaleString('zh-CN');
  }
  if (typeof value === 'string' && value.trim()) {
    return value;
  }
  return '—';
};

const formatValue = (value: unknown): string => {
  if (value == null) {
    return '—';
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed : '—';
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  if (Array.isArray(value)) {
    return value.map((entry) => formatValue(entry)).join(', ');
  }
  try {
    return JSON.stringify(value);
  } catch (error) {
    return String(value);
  }
};

const extractSchedule = (summary: StrategyDetailSummary | null | undefined) => {
  const schedule = summary?.scannerSchedule ?? null;
  if (!schedule || typeof schedule !== 'object') {
    return null;
  }
  const record = schedule as Record<string, unknown>;
  const frequency = typeof record.frequency === 'string' ? record.frequency : null;
  const timeOfDay =
    typeof record.time_of_day === 'string'
      ? record.time_of_day
      : typeof record.timeOfDay === 'string'
        ? record.timeOfDay
        : null;
  const timezone = typeof record.timezone === 'string' ? record.timezone : null;
  const offset =
    typeof record.offset_seconds === 'number'
      ? record.offset_seconds
      : typeof record.offsetSeconds === 'number'
        ? record.offsetSeconds
        : null;
  const weekdaysRaw =
    Array.isArray(record.weekdays)
      ? record.weekdays
      : Array.isArray(record.weekDays)
        ? record.weekDays
        : null;
  const weekdays = weekdaysRaw
    ? weekdaysRaw
        .map((entry) => {
          if (typeof entry === 'number' && Number.isFinite(entry)) {
            const index = Math.max(0, Math.min(6, Math.floor(entry)));
            return WEEKDAY_LABELS[index] ?? `周${index + 1}`;
          }
          if (typeof entry === 'string') {
            const normalized = entry.trim().toLowerCase();
            if (/^\d+$/.test(normalized)) {
              const numeric = Number(normalized);
              if (Number.isFinite(numeric)) {
                const index = Math.max(0, Math.min(6, Math.floor(numeric)));
                return WEEKDAY_LABELS[index] ?? `周${index + 1}`;
              }
            }
            return normalized;
          }
          return null;
        })
        .filter((value): value is string => Boolean(value))
    : null;
  const dayOfMonth =
    typeof record.day_of_month === 'number'
      ? record.day_of_month
      : typeof record.dayOfMonth === 'number'
        ? record.dayOfMonth
        : null;
  return {
    frequency,
    timeOfDay,
    timezone,
    offset,
    weekdays,
    dayOfMonth
  };
};

const extractProfile = (summary: StrategyDetailSummary | null | undefined) => {
  const profile = summary?.scannerProfile ?? null;
  if (!profile || typeof profile !== 'object') {
    return {
      instrument: null,
      location: null,
      scanCode: null,
      numberOfRows: null,
      filters: [] as Array<{ key: string; value: string }>
    };
  }
  const record = profile as Record<string, unknown>;
  const instrument =
    typeof record.instrument === 'string'
      ? record.instrument
      : typeof record.sec_type === 'string'
        ? record.sec_type
        : typeof record.secType === 'string'
          ? record.secType
          : null;
  const location =
    typeof record.location_code === 'string'
      ? record.location_code
      : typeof record.locationCode === 'string'
        ? record.locationCode
        : null;
  const scanCode =
    typeof record.scan_code === 'string'
      ? record.scan_code
      : typeof record.scanCode === 'string'
        ? record.scanCode
        : null;
  const numberOfRows =
    typeof record.number_of_rows === 'number'
      ? record.number_of_rows
      : typeof record.numberOfRows === 'number'
        ? record.numberOfRows
        : null;
  const filterEntries: Array<{ key: string; value: string }> = [];
  const filtersCandidate = record.filters;
  if (filtersCandidate && typeof filtersCandidate === 'object' && !Array.isArray(filtersCandidate)) {
    for (const [key, value] of Object.entries(filtersCandidate as Record<string, unknown>)) {
      filterEntries.push({ key, value: formatValue(value) });
    }
  }
  const reservedKeys = new Set([
    'instrument',
    'sec_type',
    'secType',
    'location_code',
    'locationCode',
    'scan_code',
    'scanCode',
    'number_of_rows',
    'numberOfRows',
    'filters'
  ]);
  for (const [key, value] of Object.entries(record)) {
    if (reservedKeys.has(key)) {
      continue;
    }
    filterEntries.push({ key, value: formatValue(value) });
  }
  return {
    instrument,
    location,
    scanCode,
    numberOfRows,
    filters: filterEntries
  };
};

const extractChildParameters = (summary: StrategyDetailSummary | null | undefined) => {
  const parameters = summary?.childParameters ?? null;
  if (!parameters || typeof parameters !== 'object') {
    return [] as Array<{ key: string; value: string }>;
  }
  return Object.entries(parameters as Record<string, unknown>).map(([key, value]) => ({
    key,
    value: formatValue(value)
  }));
};

const ScannerSummarySection = ({
  strategy,
  summary,
  runtime,
  refreshedAt,
  streamingEnabled,
  controlsDisabled,
  controlsDisabledReason,
  onRunScan,
  onToggleStreaming
}: ScannerSummarySectionProps) => {
  const schedule = extractSchedule(summary);
  const profile = extractProfile(summary);
  const childParams = extractChildParameters(summary);
  const strategyStatus = strategy?.status ?? 'unknown';

  const latestSelections = Array.isArray(runtime?.selections)
    ? runtime!.selections!.slice(0, 3)
    : [];

  const runMetadata = runtime?.metadata && typeof runtime.metadata === 'object' ? runtime.metadata : null;
  const manualNotes =
    runMetadata && 'note' in runMetadata
      ? formatValue((runMetadata as Record<string, unknown>).note)
      : null;

  const handleRunScan = () => {
    if (controlsDisabled) {
      return;
    }
    onRunScan?.();
  };

  const handleToggleStreaming = () => {
    if (controlsDisabled) {
      return;
    }
    onToggleStreaming?.(!streamingEnabled);
  };

  return (
    <div className={styles.scannerStack}>
      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={panelStyles.sectionHeader}>Scanner 调度</div>
        <dl className={styles.definitionList}>
          <div>
            <dt>执行频率</dt>
            <dd>{schedule?.frequency ? schedule.frequency.toUpperCase() : '未配置'}</dd>
          </div>
          <div>
            <dt>触发时间</dt>
            <dd>{schedule?.timeOfDay ?? '未配置'}</dd>
          </div>
          <div>
            <dt>时区</dt>
            <dd>{schedule?.timezone ?? 'UTC'}</dd>
          </div>
          <div>
            <dt>偏移（秒）</dt>
            <dd>{formatNumber(schedule?.offset)}</dd>
          </div>
          <div>
            <dt>工作日</dt>
            <dd>{schedule?.weekdays?.length ? schedule.weekdays.join('、') : '默认工作日'}</dd>
          </div>
          <div>
            <dt>月度日</dt>
            <dd>{schedule?.dayOfMonth ? `每月 ${schedule.dayOfMonth} 日` : '—'}</dd>
          </div>
        </dl>
      </section>

      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={panelStyles.sectionHeader}>IB 订阅参数</div>
        <dl className={styles.definitionList}>
          <div>
            <dt>Instrument</dt>
            <dd>{profile.instrument ?? '—'}</dd>
          </div>
          <div>
            <dt>Location</dt>
            <dd>{profile.location ?? '—'}</dd>
          </div>
          <div>
            <dt>Scan Code</dt>
            <dd>{profile.scanCode ?? '—'}</dd>
          </div>
          <div>
            <dt>Number of Rows</dt>
            <dd>{formatNumber(profile.numberOfRows)}</dd>
          </div>
        </dl>
        {profile.filters.length ? (
          <div className={styles.filterList}>
            {profile.filters.map((entry) => (
              <span key={entry.key} className={styles.filterBadge}>
                <span className={styles.filterKey}>{entry.key}</span>
                <span className={styles.filterValue}>{entry.value}</span>
              </span>
            ))}
          </div>
        ) : (
          <div className={styles.emptyHint}>未配置额外过滤条件。</div>
        )}
      </section>

      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={panelStyles.sectionHeader}>子策略模板</div>
        <dl className={styles.definitionList}>
          <div>
            <dt>模板标识</dt>
            <dd>{summary?.childStrategyType ?? '—'}</dd>
          </div>
          <div>
            <dt>最大子策略数</dt>
            <dd>{formatNumber(summary?.maxChildren)}</dd>
          </div>
          <div>
            <dt>选择阈值</dt>
            <dd>{formatNumber(summary?.selectionLimit)}</dd>
          </div>
        </dl>
        {childParams.length ? (
          <div className={styles.childParameterGrid}>
            {childParams.map((entry) => (
              <div key={entry.key} className={styles.childParameterItem}>
                <span className={styles.childParameterKey}>{entry.key}</span>
                <span className={styles.childParameterValue}>{entry.value}</span>
              </div>
            ))}
          </div>
        ) : (
          <div className={styles.emptyHint}>子策略参数未配置。</div>
        )}
      </section>

      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={styles.resultsHeader}>
          <div>
            <div className={panelStyles.sectionHeader}>最新扫描</div>
            <div className={styles.resultsMeta}>
              <span>父策略：{strategyStatus}</span>
              <span>状态：{runtime?.status ?? '未知'}</span>
              <span>触发原因：{runtime?.trigger_reason ?? '—'}</span>
              <span>刷新：{formatTimestamp(refreshedAt ?? runtime?.last_updated)}</span>
            </div>
          </div>
          <div className={styles.controlGroup}>
            <button
              type="button"
              className={styles.controlButton}
              disabled={controlsDisabled}
              onClick={handleRunScan}
            >
              Run Scan
            </button>
            <button
              type="button"
              className={styles.controlButton}
              disabled={controlsDisabled}
              onClick={handleToggleStreaming}
            >
              {streamingEnabled ? 'Stop Streaming' : 'Start Streaming'}
            </button>
          </div>
        </div>
        {controlsDisabledReason ? (
          <div className={styles.disabledHint}>{controlsDisabledReason}</div>
        ) : null}
        <dl className={styles.definitionList}>
          <div>
            <dt>上次运行</dt>
            <dd>{formatTimestamp(runtime?.last_run)}</dd>
          </div>
          <div>
            <dt>候选数量</dt>
            <dd>{formatNumber(runtime?.total_candidates)}</dd>
          </div>
          <div>
            <dt>最近错误</dt>
            <dd>{runtime?.last_error ?? '—'}</dd>
          </div>
        </dl>
        {manualNotes ? <div className={styles.noteHint}>备注：{manualNotes}</div> : null}
        {latestSelections.length ? (
          <ul className={styles.selectionList}>
            {latestSelections.map((selection, index) => (
              <li key={`${selection.symbol}-${index}`} className={styles.selectionItem}>
                <div className={styles.selectionMain}>
                  <span className={styles.selectionSymbol}>{selection.symbol}</span>
                  {selection.rank != null ? (
                    <span className={styles.selectionRank}>#{selection.rank}</span>
                  ) : null}
                </div>
                <div className={styles.selectionMeta}>
                  <span>Score：{formatNumber(selection.score)}</span>
                  {selection.details && typeof selection.details === 'object' ? (
                    <span>
                      {Object.entries(selection.details as Record<string, unknown>)
                        .slice(0, 2)
                        .map(([key, value]) => `${key}: ${formatValue(value)}`)
                        .join(' · ')}
                    </span>
                  ) : null}
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <div className={styles.emptyHint}>暂无扫描结果，请稍后刷新。</div>
        )}
        <div className={styles.streamingHint}>开启 Streaming 后将自动在 60 秒后停止。</div>
      </section>
    </div>
  );
};

export default ScannerSummarySection;
