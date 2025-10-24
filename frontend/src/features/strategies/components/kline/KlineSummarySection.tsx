import type {
  ChangeEvent,
  KeyboardEvent,
  RefObject
} from 'react';
import clsx from 'clsx';
import type { StrategyScheduleWindow } from '@features/dashboard/types';
import panelStyles from '../StrategyDetailPanel.module.css';
import styles from './KlineSummarySection.module.css';

interface OptimizerAssessment {
  issues: string[];
  filePath: string | null;
}

interface KlineSummarySectionProps {
  summarySymbol: string;
  resolvedSymbol: string;
  isEditing: boolean;
  summarySaving: boolean;
  summaryMessage: string | null;
  summaryTone: 'info' | 'success' | 'error' | 'neutral';
  onStartEdit: () => void;
  onSymbolChange: (event: ChangeEvent<HTMLInputElement>) => void;
  onSymbolBlur: () => void;
  onSymbolKeyDown: (event: KeyboardEvent<HTMLInputElement>) => void;
  symbolEditorRef: RefObject<HTMLInputElement>;
  canEditSymbol: boolean;
  scheduleWindows: StrategyScheduleWindow[];
  timezone: string;
  description: string;
  dataSourceLabel: string;
  intervalLabel?: string | null;
  lookbackLabel?: string | null;
  aggregationLabel?: string | null;
  optimizerAssessment?: OptimizerAssessment | null;
  placeholder?: string;
}

const toneClassNameMap: Record<string, string | undefined> = {
  success: panelStyles.statusSuccess,
  error: panelStyles.statusError
};

const KlineSummarySection = ({
  summarySymbol,
  resolvedSymbol,
  isEditing,
  summarySaving,
  summaryMessage,
  summaryTone,
  onStartEdit,
  onSymbolChange,
  onSymbolBlur,
  onSymbolKeyDown,
  symbolEditorRef,
  canEditSymbol,
  scheduleWindows,
  timezone,
  description,
  dataSourceLabel,
  intervalLabel,
  lookbackLabel,
  aggregationLabel,
  optimizerAssessment,
  placeholder = '例如：MNQ'
}: KlineSummarySectionProps) => {
  const scheduleHint =
    scheduleWindows.length > 0
      ? `${scheduleWindows[0]!.start} → ${scheduleWindows[0]!.end}`
      : '默认全天';

  const summaryToneClassName = summaryTone ? toneClassNameMap[summaryTone] : undefined;

  return (
    <section className={clsx(panelStyles.sectionCard, styles.klineCard)}>
      <div className={panelStyles.sectionHeader}>K 线策略概览</div>
      <div className={styles.klineGrid}>
        <div className={styles.field}>
          <div className={panelStyles.detailLabel}>Primary Symbol</div>
          <div className={panelStyles.detailValueRow}>
            <div
              className={clsx(
                panelStyles.detailValue,
                panelStyles.detailValueEditable,
                isEditing && panelStyles.detailValueEditing,
                !canEditSymbol && styles.readonlyValue
              )}
              onDoubleClick={canEditSymbol ? onStartEdit : undefined}
            >
              {isEditing ? (
                <input
                  ref={symbolEditorRef}
                  className={panelStyles.detailInlineInput}
                  value={summarySymbol}
                  onChange={onSymbolChange}
                  onBlur={onSymbolBlur}
                  onKeyDown={onSymbolKeyDown}
                  disabled={summarySaving || !canEditSymbol}
                  placeholder={placeholder}
                />
              ) : (
                resolvedSymbol.trim() || '—'
              )}
            </div>
            <button
              type="button"
              className={panelStyles.detailEditButton}
              onClick={onStartEdit}
              disabled={summarySaving || isEditing || !canEditSymbol}
              aria-label="编辑主符号"
            >
              编辑
            </button>
          </div>
        </div>
        <div className={styles.field}>
          <div className={panelStyles.detailLabel}>Data Feed</div>
          <div className={panelStyles.detailValue}>{dataSourceLabel || 'Market Data Feed'}</div>
        </div>
        <div className={styles.field}>
          <div className={panelStyles.detailLabel}>Kline Interval</div>
          <div className={panelStyles.detailValue}>{intervalLabel || '未配置'}</div>
        </div>
        <div className={styles.field}>
          <div className={panelStyles.detailLabel}>Lookback Window</div>
          <div className={panelStyles.detailValue}>{lookbackLabel || '未配置'}</div>
        </div>
        <div className={styles.field}>
          <div className={panelStyles.detailLabel}>Aggregation</div>
          <div className={panelStyles.detailValue}>{aggregationLabel || '未配置'}</div>
        </div>
        <div className={styles.field}>
          <div className={panelStyles.detailLabel}>交易时段</div>
          <div className={panelStyles.detailValue}>{scheduleHint}</div>
        </div>
        <div className={styles.field}>
          <div className={panelStyles.detailLabel}>Timezone</div>
          <div className={panelStyles.detailValue}>{timezone}</div>
        </div>
      </div>
      <div className={styles.descriptionBlock}>
        <div className={panelStyles.detailLabel}>策略描述</div>
        <div className={panelStyles.detailValue}>{description || '暂无描述'}</div>
      </div>
      {scheduleWindows.length > 1 ? (
        <div className={panelStyles.scheduleList}>
          {scheduleWindows.slice(1).map((window) => (
            <span key={`${window.start}-${window.end}`} className={panelStyles.scheduleBadge}>
              {window.start} → {window.end}
            </span>
          ))}
        </div>
      ) : null}
      {summaryMessage ? (
        <div className={clsx(panelStyles.statusMessage, summaryToneClassName)}>{summaryMessage}</div>
      ) : null}
      {optimizerAssessment ? (
        <div
          className={clsx(
            panelStyles.statusMessage,
            optimizerAssessment.issues.length
              ? panelStyles.statusError
              : panelStyles.statusSuccess
          )}
        >
          {optimizerAssessment.issues.length
            ? optimizerAssessment.issues.join('；')
            : optimizerAssessment.filePath
              ? `优化器输出已保存：${optimizerAssessment.filePath}`
              : '优化器输出已保存'}
        </div>
      ) : null}
    </section>
  );
};

export default KlineSummarySection;
