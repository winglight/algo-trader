import { useMemo } from 'react';
import clsx from 'clsx';
import { useTranslation } from '@i18n';
import type { KlineRuntimePhaseViewModel, RuntimeLogEntry } from './runtimeMetrics';
import styles from './StrategyDetailPanel.module.css';

type StageAccumulator = {
  key: string;
  minutes: number | null;
  enabled: boolean | null;
  complete: boolean | null;
  candlesProcessed: number | null;
  atrRatio: number | null;
  volumeRatio: number | null;
  breakoutsUp: number | null;
  breakoutsDown: number | null;
  retests: number | null;
  failures: number | null;
  breakoutThreshold: number | null;
  retestThreshold: number | null;
  lastSignalAt: string | null;
  order: number;
};

interface DynamicOrbRuntimeData {
  stages: StageAccumulator[];
}

const KNOWN_STAGE_ORDER: Array<{ key: string; minutes: number; order: number }> = [
  { key: 'ORB5', minutes: 5, order: 1 },
  { key: 'ORB15', minutes: 15, order: 2 },
  { key: 'ORB30', minutes: 30, order: 3 },
  { key: 'ORB60', minutes: 60, order: 4 }
];

const isObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);

const parseNumber = (value: unknown): number | null => {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const normalized = trimmed.endsWith('%') ? trimmed.slice(0, -1) : trimmed;
    const parsed = Number(normalized.replace(/[^0-9+\-.eE]/g, ''));
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
};

const parseBoolean = (value: unknown): boolean | null => {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      return null;
    }
    if (value === 1) {
      return true;
    }
    if (value === 0) {
      return false;
    }
  }
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    if (!normalized) {
      return null;
    }
    if (['true', '1', 'yes', 'y', 'on', 'enabled', 'active', 'complete', 'finished'].includes(normalized)) {
      return true;
    }
    if (['false', '0', 'no', 'n', 'off', 'disabled', 'inactive'].includes(normalized)) {
      return false;
    }
  }
  return null;
};

const normalizeStageKey = (value: unknown): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const match = trimmed.match(/orb\s*(\d+)/i);
  if (match) {
    return `ORB${match[1]}`;
  }
  if (/^ORB\d+$/i.test(trimmed)) {
    return trimmed.toUpperCase();
  }
  return trimmed.toUpperCase();
};

const parseStageNameFromMessage = (message: string | null | undefined): string | null => {
  if (!message) {
    return null;
  }
  const match = message.match(/(orb\s*\d+)/i);
  return match ? normalizeStageKey(match[1]) : null;
};

const ensureStage = (
  map: Map<string, StageAccumulator>,
  name: string,
  minutes?: number | null,
  orderHint?: number | null
): StageAccumulator => {
  const existing = map.get(name);
  if (existing) {
    if (minutes !== null && minutes !== undefined && Number.isFinite(minutes) && existing.minutes === null) {
      existing.minutes = minutes;
    }
    if (orderHint !== null && orderHint !== undefined && Number.isFinite(orderHint)) {
      existing.order = orderHint;
    }
    return existing;
  }
  const known = KNOWN_STAGE_ORDER.find((stage) => stage.key === name);
  const resolvedMinutes =
    minutes !== undefined && minutes !== null && Number.isFinite(minutes)
      ? (minutes as number)
      : known?.minutes ?? null;
  const resolvedOrder =
    orderHint !== undefined && orderHint !== null && Number.isFinite(orderHint)
      ? (orderHint as number)
      : known?.order ?? (resolvedMinutes ?? map.size + 1);
  const created: StageAccumulator = {
    key: name,
    minutes: resolvedMinutes,
    enabled: null,
    complete: null,
    candlesProcessed: null,
    atrRatio: null,
    volumeRatio: null,
    breakoutsUp: null,
    breakoutsDown: null,
    retests: null,
    failures: null,
    breakoutThreshold: null,
    retestThreshold: null,
    lastSignalAt: null,
    order: resolvedOrder
  };
  map.set(name, created);
  return created;
};

const assignStageMetric = (stage: StageAccumulator, metricKey: string, rawValue: unknown) => {
  const normalized = metricKey.replace(/[^a-z0-9]+/gi, '_').toLowerCase();
  switch (normalized) {
    case 'complete': {
      const value = parseBoolean(rawValue);
      if (value !== null) {
        stage.complete = value;
      }
      break;
    }
    case 'enabled':
    case 'active': {
      const value = parseBoolean(rawValue);
      if (value !== null) {
        stage.enabled = value;
      }
      break;
    }
    case 'minutes':
    case 'window':
    case 'duration':
    case 'window_minutes': {
      const value = parseNumber(rawValue);
      if (value !== null && stage.minutes === null) {
        stage.minutes = value;
      }
      break;
    }
    case 'candles_processed':
    case 'processed':
    case 'progress':
    case 'candles': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.candlesProcessed = value;
      }
      break;
    }
    case 'atr_ratio':
    case 'atr':
    case 'atr_multiple': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.atrRatio = value;
      }
      break;
    }
    case 'volume_ratio':
    case 'vol_ratio':
    case 'volume': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.volumeRatio = value;
      }
      break;
    }
    case 'breakouts_up':
    case 'breakout_up':
    case 'breakouts_long':
    case 'breakout_long': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.breakoutsUp = value;
      }
      break;
    }
    case 'breakouts_down':
    case 'breakout_down':
    case 'breakouts_short':
    case 'breakout_short': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.breakoutsDown = value;
      }
      break;
    }
    case 'retests':
    case 'retest':
    case 'retest_count': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.retests = value;
      }
      break;
    }
    case 'failures':
    case 'failure_count':
    case 'losers': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.failures = value;
      }
      break;
    }
    case 'breakout_threshold':
    case 'breakout_trigger':
    case 'breakout_level':
    case 'breakout_price': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.breakoutThreshold = value;
      }
      break;
    }
    case 'retest_threshold':
    case 'retest_trigger':
    case 'retest_level':
    case 'retest_price': {
      const value = parseNumber(rawValue);
      if (value !== null) {
        stage.retestThreshold = value;
      }
      break;
    }
    default: {
      break;
    }
  }
};

const mergeStageRecord = (
  map: Map<string, StageAccumulator>,
  stageName: string,
  record: Record<string, unknown>
) => {
  const minutesCandidate = parseNumber(record.minutes ?? record.window_minutes ?? record.duration);
  const orderCandidate = parseNumber(record.order ?? record.sort ?? record.priority ?? minutesCandidate ?? null);
  const stage = ensureStage(map, stageName, minutesCandidate, orderCandidate);
  if (parseBoolean(record.enabled) !== null) {
    stage.enabled = parseBoolean(record.enabled);
  }
  if (parseBoolean(record.active) !== null) {
    stage.enabled = parseBoolean(record.active);
  }
  if (parseBoolean(record.complete) !== null) {
    stage.complete = parseBoolean(record.complete);
  }
  if (parseBoolean(record.finished) !== null) {
    stage.complete = parseBoolean(record.finished);
  }
  for (const [key, value] of Object.entries(record)) {
    if (value === undefined || value === null) {
      continue;
    }
    if (typeof value === 'object' && !Array.isArray(value)) {
      continue;
    }
    assignStageMetric(stage, key, value);
  }
};

const collectStageRecords = (
  map: Map<string, StageAccumulator>,
  source: unknown,
  fallbackStageName?: string | null
) => {
  if (!source) {
    return;
  }
  if (Array.isArray(source)) {
    for (const item of source) {
      if (!isObject(item)) {
        continue;
      }
      const stageName =
        normalizeStageKey(item.stage) ??
        normalizeStageKey(item.name) ??
        (fallbackStageName ? normalizeStageKey(fallbackStageName) : null);
      if (!stageName) {
        continue;
      }
      mergeStageRecord(map, stageName, item);
    }
    return;
  }
  if (isObject(source)) {
    for (const [key, value] of Object.entries(source)) {
      if (Array.isArray(value)) {
        collectStageRecords(map, value, key);
        continue;
      }
      if (isObject(value)) {
        const stageName = normalizeStageKey(value.stage ?? value.name ?? key) ?? normalizeStageKey(key);
        if (stageName) {
          mergeStageRecord(map, stageName, value);
        }
        continue;
      }
      const flattenedMatch = key.match(/^(orb\d+)[_.-]?(.+)$/i);
      if (flattenedMatch) {
        const stageName = normalizeStageKey(flattenedMatch[1]);
        if (!stageName) {
          continue;
        }
        const stage = ensureStage(map, stageName);
        assignStageMetric(stage, flattenedMatch[2], value);
      }
    }
  }
};

const collectStageDataFromLogs = (map: Map<string, StageAccumulator>, logs: RuntimeLogEntry[]) => {
  for (const log of logs) {
    const detailsRaw = log.raw && typeof log.raw === 'object' ? (log.raw as Record<string, unknown>).details : null;
    if (!detailsRaw) {
      continue;
    }
    if (Array.isArray(detailsRaw)) {
      continue;
    }
    if (!isObject(detailsRaw)) {
      continue;
    }
    const stageName =
      normalizeStageKey(detailsRaw.stage) ??
      normalizeStageKey(detailsRaw.name) ??
      parseStageNameFromMessage((log.raw as Record<string, unknown>)?.message as string) ??
      parseStageNameFromMessage(log.message);
    if (!stageName) {
      continue;
    }
    mergeStageRecord(map, stageName, detailsRaw);
    if (log.timestamp) {
      const stage = ensureStage(map, stageName);
      stage.lastSignalAt = stage.lastSignalAt ?? log.timestamp;
    }
  }
};

const deriveDynamicOrbRuntimeData = (phase: KlineRuntimePhaseViewModel): DynamicOrbRuntimeData => {
  const stageMap = new Map<string, StageAccumulator>();

  const rawRecord = (phase.raw ?? null) as Record<string, unknown> | null;
  const summary = rawRecord && isObject(rawRecord.summary) ? (rawRecord.summary as Record<string, unknown>) : null;

  collectStageRecords(stageMap, rawRecord?.stage_cache ?? rawRecord?.stageCache);
  collectStageRecords(stageMap, rawRecord?.metrics);
  collectStageRecords(stageMap, summary?.stage_cache ?? summary?.stageCache);
  collectStageRecords(stageMap, summary?.stages);
  collectStageRecords(stageMap, summary?.cache);

  collectStageDataFromLogs(stageMap, phase.logs);

  const stages = Array.from(stageMap.values())
    .filter((stage) => {
      const enabledTrue = stage.enabled === true;
      const completeTrue = stage.complete === true;
      const progress = (stage.candlesProcessed ?? 0) > 0;
      const hasMetrics = [
        stage.atrRatio,
        stage.volumeRatio,
        stage.breakoutsUp,
        stage.breakoutsDown,
        stage.retests,
        stage.failures,
        stage.breakoutThreshold,
        stage.retestThreshold
      ].some((v) => v !== null && v !== undefined);
      const hasSignals = Boolean(stage.lastSignalAt);
      return enabledTrue || completeTrue || progress || hasMetrics || hasSignals;
    })
    .sort((left, right) => {
      if (left.order !== right.order) {
        return left.order - right.order;
      }
      if (left.minutes !== null && right.minutes !== null && left.minutes !== right.minutes) {
        return left.minutes - right.minutes;
      }
      return left.key.localeCompare(right.key);
    });

  return {
    stages
  };
};

const formatCount = (value: number | null): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (!Number.isFinite(value)) {
    return value.toString();
  }
  return new Intl.NumberFormat('en-US', {
    maximumFractionDigits: 0,
    minimumFractionDigits: 0
  }).format(value);
};

const formatRatio = (value: number | null): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (!Number.isFinite(value)) {
    return value.toString();
  }
  return value.toFixed(Math.abs(value) >= 10 ? 1 : 2);
};

const formatEntryBreakout = (up: number | null, down: number | null): string => {
  const upText = formatCount(up);
  const downText = formatCount(down);
  return `↑${upText} / ↓${downText}`;
};

interface DynamicOrbRuntimePanelProps {
  phase: KlineRuntimePhaseViewModel;
}

const DynamicOrbRuntimePanel = ({ phase }: DynamicOrbRuntimePanelProps) => {
  const { t } = useTranslation();
  const derived = useMemo(() => deriveDynamicOrbRuntimeData(phase), [phase]);

  if (!derived.stages.length) {
    return <div className={styles.runtimePhaseEmpty}>{t('strategies.runtime.dynamic_orb.empty')}</div>;
  }

  return (
    <div className={clsx(styles.dynamicOrbPanel, styles.runtimePhaseLogs)}>
      <div className={styles.runtimePhaseLogsTitle}>{t('strategies.runtime.dynamic_orb.stage_signals_title')}</div>
      <ul className={styles.runtimeLogList}>
        {derived.stages.map((stage, index) => {
          let statusKey: 'complete' | 'pending' | 'disabled' | 'unknown' = 'unknown';
          if (stage.enabled === false) {
            statusKey = 'disabled';
          } else if (stage.complete === true) {
            statusKey = 'complete';
          } else if (stage.complete === false || stage.enabled === true || stage.candlesProcessed !== null) {
            statusKey = 'pending';
          }

          const stageMinutes =
            stage.minutes !== null && Number.isFinite(stage.minutes)
              ? t('strategies.runtime.dynamic_orb.stage_minutes_suffix', { minutes: stage.minutes })
              : null;
          const statusLabel = t(`strategies.runtime.dynamic_orb.stage_status.${statusKey}`);
          const messageParts = [stageMinutes, statusLabel].filter(Boolean);

          return (
            <li key={`${stage.key}-${index}`} className={styles.runtimeLogItem}>
              <div className={styles.runtimeLogHeader}>
                <span className={styles.runtimeLogLevel}>{stage.key}</span>
                {stage.lastSignalAt ? (
                  <span className={styles.runtimeLogTimestamp}>{stage.lastSignalAt}</span>
                ) : null}
              </div>
              <div className={styles.runtimeLogMessage}>{messageParts.join(' · ') || stage.key}</div>
              <dl className={styles.runtimeLogDetails}>
                <div className={styles.runtimeLogDetail}>
                  <dt className={styles.runtimeLogDetailKey}>
                    {t('strategies.runtime.dynamic_orb.thresholds.breakout')}
                  </dt>
                  <dd className={styles.runtimeLogDetailValue}>{formatRatio(stage.breakoutThreshold)}</dd>
                </div>
                <div className={styles.runtimeLogDetail}>
                  <dt className={styles.runtimeLogDetailKey}>
                    {t('strategies.runtime.dynamic_orb.thresholds.retest')}
                  </dt>
                  <dd className={styles.runtimeLogDetailValue}>{formatRatio(stage.retestThreshold)}</dd>
                </div>
                <div className={styles.runtimeLogDetail}>
                  <dt className={styles.runtimeLogDetailKey}>
                    {t('strategies.runtime.dynamic_orb.entries.breakout')}
                  </dt>
                  <dd className={styles.runtimeLogDetailValue}>
                    {formatEntryBreakout(stage.breakoutsUp, stage.breakoutsDown)}
                  </dd>
                </div>
                <div className={styles.runtimeLogDetail}>
                  <dt className={styles.runtimeLogDetailKey}>
                    {t('strategies.runtime.dynamic_orb.entries.retest')}
                  </dt>
                  <dd className={styles.runtimeLogDetailValue}>{formatCount(stage.retests)}</dd>
                </div>
                <div className={styles.runtimeLogDetail}>
                  <dt className={styles.runtimeLogDetailKey}>
                    {t('strategies.runtime.dynamic_orb.entries.failures')}
                  </dt>
                  <dd className={styles.runtimeLogDetailValue}>{formatCount(stage.failures)}</dd>
                </div>
              </dl>
            </li>
          );
        })}
      </ul>
    </div>
  );
};

export default DynamicOrbRuntimePanel;
