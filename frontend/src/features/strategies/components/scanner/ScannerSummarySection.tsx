import { useEffect, useMemo } from 'react';
import clsx from 'clsx';
import type {
  ScannerFilterDefinition,
  ScannerRuntimeState,
  StrategyDetailSummary,
  StrategyItem,
  StrategyTemplateItem
} from '@features/dashboard/types';
import type { ScannerUpdateStatus } from '@store/slices/strategiesSlice';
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
  templates: StrategyTemplateItem[];
  onRunScan?: () => void;
  onToggleStreaming?: (next: boolean) => void;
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
  templates,
  onRunScan,
  onToggleStreaming,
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

  const latestSelections = Array.isArray(runtime?.selections) ? runtime!.selections!.slice(0, 3) : [];
  const runMetadata =
    runtime?.metadata && typeof runtime.metadata === 'object'
      ? (runtime.metadata as Record<string, unknown>)
      : null;
  const manualNotes = runMetadata && 'note' in runMetadata ? formatValue(runMetadata.note) : null;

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
