import { useCallback, useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import type {
  ScannerFilterDefinition,
  ScannerRuntimeState,
  StrategyDetailSummary,
  StrategyItem,
  StrategyTemplateItem
} from '@features/dashboard/types';
import type { RequestStatus, ScannerUpdateStatus } from '@store/slices/strategiesSlice';
import type {
  ScannerChildConfigUpdatePayload,
  ScannerProfileUpdatePayload,
  ScannerScheduleUpdatePayload
} from '@services/strategyApi';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { loadScannerMetadata } from '@store/thunks/strategies';
import {
  buildChildFormState,
  buildChildParametersFromTemplate,
  buildProfileFormState,
  buildScheduleFormState,
  formatNumber,
  formatTimestamp,
  formatValue
} from './ScannerSummaryFormUtils';
import ScannerChildCard from './ScannerChildCard';
import ScannerProfileCard from './ScannerProfileCard';
import ScannerScheduleCard from './ScannerScheduleCard';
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
  scheduleStatus: ScannerUpdateStatus;
  scheduleError?: string;
  profileStatus: ScannerUpdateStatus;
  profileError?: string;
  childStatus: ScannerUpdateStatus;
  childError?: string;
  childRunStatusMap?: Record<string, RequestStatus>;
  childRunErrorMap?: Record<string, string | undefined>;
  templates: StrategyTemplateItem[];
  onRunScan?: () => void;
  onToggleStreaming?: (next: boolean) => void;
  onRunChildStrategies?: (symbols: string[]) => Promise<void>;
  onSaveSchedule: (payload: ScannerScheduleUpdatePayload) => Promise<void>;
  onSaveProfile: (payload: ScannerProfileUpdatePayload) => Promise<void>;
  onSaveChildConfig: (payload: ScannerChildConfigUpdatePayload) => Promise<void>;
}

const ScannerSummarySection = ({
  strategy,
  summary,
  runtime,
  refreshedAt,
  streamingEnabled,
  controlsDisabled,
  controlsDisabledReason,
  scheduleStatus,
  scheduleError,
  profileStatus,
  profileError,
  childStatus,
  childError,
  childRunStatusMap = {},
  childRunErrorMap = {},
  templates,
  onRunScan,
  onToggleStreaming,
  onRunChildStrategies,
  onSaveSchedule,
  onSaveProfile,
  onSaveChildConfig
}: ScannerSummarySectionProps) => {
  const dispatch = useAppDispatch();
  const metadata = useAppSelector((state) => state.strategies.scannerMetadata);
  const metadataStatus = useAppSelector((state) => state.strategies.scannerMetadataStatus);
  const metadataError = useAppSelector((state) => state.strategies.scannerMetadataError);

  useEffect(() => {
    if (metadataStatus === 'idle') {
      dispatch(loadScannerMetadata());
    }
  }, [dispatch, metadataStatus]);

  const mergeDefinitions = (
    metadataDefs?: ScannerFilterDefinition[] | null,
    summaryDefs?: ScannerFilterDefinition[] | null
  ): ScannerFilterDefinition[] => {
    const order: string[] = [];
    const registry = new Map<string, ScannerFilterDefinition>();
    const sources: Array<ScannerFilterDefinition[] | null | undefined> = [metadataDefs, summaryDefs];
    for (const source of sources) {
      if (!source) {
        continue;
      }
      for (const definition of source) {
        if (!definition || typeof definition !== 'object') {
          continue;
        }
        const key = typeof definition.key === 'string' ? definition.key.trim() : '';
        if (!key) {
          continue;
        }
        const existing = registry.get(key) ?? null;
        const merged: ScannerFilterDefinition = {
          ...(existing ?? {}),
          ...definition,
          key
        };
        if (!existing) {
          order.push(key);
        }
        registry.set(key, merged);
      }
    }
    return order.map((key) => registry.get(key)!).filter((entry): entry is ScannerFilterDefinition => Boolean(entry));
  };

  const scheduleInitial = useMemo(() => buildScheduleFormState(summary), [summary]);
  const profileDefinitions = useMemo(
    () => mergeDefinitions(metadata?.filterDefinitions, summary?.scannerFilterDefinitions),
    [metadata?.filterDefinitions, summary?.scannerFilterDefinitions]
  );
  const profileInitial = useMemo(
    () => buildProfileFormState(summary, profileDefinitions),
    [summary, profileDefinitions]
  );
  const childInitial = useMemo(() => {
    const base = buildChildFormState(summary);
    if (!base.childStrategyType.trim() || base.parameters.length) {
      return base;
    }
    const template = templates.find(
      (candidate) => candidate.id.trim() === base.childStrategyType.trim()
    );
    const templateParameters = buildChildParametersFromTemplate(template);
    if (!templateParameters.length) {
      return base;
    }
    return {
      ...base,
      parameters: templateParameters
    };
  }, [summary, templates]);

  const profileOptions = metadata ?? {
    instruments: [],
    locations: [],
    scanCodes: [],
    filterDefinitions: []
  };
  const metadataLoading = metadataStatus === 'loading';

  const latestSelections = useMemo(
    () => (Array.isArray(runtime?.selections) ? runtime!.selections!.slice(0, 10) : []),
    [runtime?.selections]
  );
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const [bulkRunPending, setBulkRunPending] = useState(false);
  const runMetadata =
    runtime?.metadata && typeof runtime.metadata === 'object'
      ? (runtime.metadata as Record<string, unknown>)
      : null;
  const manualNotes = runMetadata && 'note' in runMetadata ? formatValue(runMetadata.note) : null;

  const selectionEntries = useMemo(
    () =>
      latestSelections
        .map((selection) => {
          const key = typeof selection.symbol === 'string' ? selection.symbol.trim().toUpperCase() : '';
          return key
            ? {
                key,
                selection
              }
            : null;
        })
        .filter(
          (
            entry
          ): entry is { key: string; selection: (typeof latestSelections)[number] } => entry !== null
        ),
    [latestSelections]
  );

  useEffect(() => {
    const validKeys = new Set(selectionEntries.map((entry) => entry.key));
    setSelectedKeys((previous) => previous.filter((key) => validKeys.has(key)));
  }, [selectionEntries]);

  const toggleSelection = useCallback((key: string) => {
    setSelectedKeys((previous) => {
      if (previous.includes(key)) {
        return previous.filter((existing) => existing !== key);
      }
      return [...previous, key];
    });
  }, []);

  const isSymbolPending = useCallback(
    (key: string) => (childRunStatusMap?.[key] ?? 'idle') === 'loading',
    [childRunStatusMap]
  );

  const anySelectedPending = selectedKeys.some((key) => isSymbolPending(key));

  const handleRunSelected = useCallback(async () => {
    if (!onRunChildStrategies || controlsDisabled || !selectedKeys.length) {
      return;
    }
    setBulkRunPending(true);
    try {
      await onRunChildStrategies(selectedKeys);
    } catch (error) {
      // handled via global toasts/state
    } finally {
      setBulkRunPending(false);
    }
  }, [onRunChildStrategies, controlsDisabled, selectedKeys]);

  const handleRunSingle = useCallback(
    async (key: string) => {
      if (!onRunChildStrategies || controlsDisabled) {
        return;
      }
      try {
        await onRunChildStrategies([key]);
      } catch (error) {
        // errors surfaced via slice state
      }
    },
    [onRunChildStrategies, controlsDisabled]
  );

  const disableBulkRun =
    controlsDisabled ||
    !onRunChildStrategies ||
    !selectedKeys.length ||
    bulkRunPending ||
    anySelectedPending;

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
      <ScannerScheduleCard
        initial={scheduleInitial}
        status={scheduleStatus}
        error={scheduleError}
        onSave={onSaveSchedule}
      />
      <ScannerProfileCard
        initial={profileInitial}
        status={profileStatus}
        error={profileError}
        options={profileOptions}
        optionsLoading={metadataLoading}
        optionsError={metadataError}
        definitions={profileDefinitions}
        onSave={onSaveProfile}
      />
      <ScannerChildCard
        initial={childInitial}
        status={childStatus}
        error={childError}
        onSave={onSaveChildConfig}
        templates={templates}
      />

      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={styles.resultsHeader}>
          <div>
            <div className={panelStyles.sectionHeader}>最新扫描</div>
            <div className={styles.resultsMeta}>
              <span>父策略：{strategy?.status ?? 'unknown'}</span>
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
            <button
              type="button"
              className={clsx(styles.controlButton, styles.primaryControl)}
              disabled={disableBulkRun}
              onClick={handleRunSelected}
            >
              {bulkRunPending || anySelectedPending ? '运行中…' : '运行所选子策略'}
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
        {selectionEntries.length ? (
          <ul className={styles.selectionList}>
            {selectionEntries.map(({ key, selection }, index) => {
              const status = childRunStatusMap?.[key] ?? 'idle';
              const errorMessage = childRunErrorMap?.[key];
              const selected = selectedKeys.includes(key);
              return (
                <li key={`${selection.symbol}-${index}`} className={styles.selectionItem}>
                  <div className={styles.selectionHeader}>
                    <label className={styles.selectionCheckbox}>
                      <input
                        type="checkbox"
                        checked={selected}
                        onChange={() => toggleSelection(key)}
                        disabled={controlsDisabled}
                      />
                      <span className={styles.selectionSymbol}>{selection.symbol}</span>
                    </label>
                    <div className={styles.selectionControls}>
                      {selection.rank != null ? (
                        <span className={styles.selectionRank}>#{selection.rank}</span>
                      ) : null}
                      <button
                        type="button"
                        className={styles.selectionAction}
                        onClick={() => {
                          void handleRunSingle(key);
                        }}
                        disabled={controlsDisabled || status === 'loading' || !onRunChildStrategies}
                      >
                        {status === 'loading' ? '运行中…' : '运行'}
                      </button>
                    </div>
                  </div>
                  <div className={styles.selectionMeta}>
                    <span>Score：{formatNumber(selection.score)}</span>
                    {selection.details && typeof selection.details === 'object' ? (
                      <span>
                        {Object.entries(selection.details as Record<string, unknown>)
                          .slice(0, 2)
                          .map(([detailKey, value]) => `${detailKey}: ${formatValue(value)}`)
                          .join(' · ')}
                      </span>
                    ) : null}
                  </div>
                  {status === 'succeeded' ? (
                    <div className={styles.selectionStatus}>子策略已触发</div>
                  ) : null}
                  {status === 'failed' && errorMessage ? (
                    <div className={styles.selectionError}>{errorMessage}</div>
                  ) : null}
                </li>
              );
            })}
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
