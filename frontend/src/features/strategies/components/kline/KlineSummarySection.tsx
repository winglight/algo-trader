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
  timezoneNotice?: string | null;
  timezoneOptions: Array<{ label: string; value: string }>;
  timezoneDraft: string;
  isTimezoneEditing: boolean;
  timezoneDisabled?: boolean;
  canEditTimezone?: boolean;
  onTimezoneStartEdit: () => void;
  onTimezoneChange: (value: string) => void;
  onTimezoneSave: () => void;
  onTimezoneCancel: () => void;
  timezoneSelectRef?: RefObject<HTMLSelectElement>;
  description: string;
  dataSourceLabel: string;
  intervalLabel?: string | null;
  lookbackLabel?: string | null;
  aggregationLabel?: string | null;
  intervalOptions: Array<{ label: string; value: string }>;
  lookbackOptions: Array<{ label: string; value: string }>;
  aggregationOptions: Array<{ label: string; value: string }>;
  intervalValue: string;
  lookbackValue: string;
  aggregationValue: string;
  isIntervalEditing: boolean;
  isLookbackEditing: boolean;
  isAggregationEditing: boolean;
  intervalDisabled?: boolean;
  lookbackDisabled?: boolean;
  aggregationDisabled?: boolean;
  onIntervalStartEdit: () => void;
  onLookbackStartEdit: () => void;
  onAggregationStartEdit: () => void;
  onIntervalChange: (value: string) => void;
  onLookbackChange: (value: string) => void;
  onAggregationChange: (value: string) => void;
  onIntervalSave: () => void;
  onLookbackSave: () => void;
  onAggregationSave: () => void;
  onIntervalCancel: () => void;
  onLookbackCancel: () => void;
  onAggregationCancel: () => void;
  canEditInterval?: boolean;
  canEditLookback?: boolean;
  canEditAggregation?: boolean;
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
  timezoneNotice = null,
  timezoneOptions,
  timezoneDraft,
  isTimezoneEditing,
  timezoneDisabled = false,
  canEditTimezone = true,
  onTimezoneStartEdit,
  onTimezoneChange,
  onTimezoneSave,
  onTimezoneCancel,
  timezoneSelectRef,
  description,
  dataSourceLabel,
  intervalLabel,
  lookbackLabel,
  aggregationLabel,
  intervalOptions,
  lookbackOptions,
  aggregationOptions,
  intervalValue,
  lookbackValue,
  aggregationValue,
  isIntervalEditing,
  isLookbackEditing,
  isAggregationEditing,
  intervalDisabled = false,
  lookbackDisabled = false,
  aggregationDisabled = false,
  onIntervalStartEdit,
  onLookbackStartEdit,
  onAggregationStartEdit,
  onIntervalChange,
  onLookbackChange,
  onAggregationChange,
  onIntervalSave,
  onLookbackSave,
  onAggregationSave,
  onIntervalCancel,
  onLookbackCancel,
  onAggregationCancel,
  canEditInterval = true,
  canEditLookback = true,
  canEditAggregation = true,
  optimizerAssessment,
  placeholder = '例如：MNQ'
}: KlineSummarySectionProps) => {
  const scheduleHint =
    scheduleWindows.length > 0
      ? `${scheduleWindows[0]!.start} → ${scheduleWindows[0]!.end}`
      : '默认全天';

  const summaryToneClassName = summaryTone ? toneClassNameMap[summaryTone] : undefined;

  const renderEditableSelect = (
    props: {
      label: string;
      value: string;
      options: Array<{ label: string; value: string }>;
      disabled: boolean;
      isEditing: boolean;
      canEdit: boolean;
      onStartEdit: () => void;
      onChange: (value: string) => void;
      onSave: () => void;
      onCancel: () => void;
      testId: string;
      displayValue: string | null | undefined;
      editorRef?: RefObject<HTMLSelectElement>;
    }
  ) => {
    const {
      label,
      value,
      options,
      disabled,
      isEditing,
      canEdit,
      onStartEdit,
      onChange,
      onSave,
      onCancel,
      testId,
      displayValue,
      editorRef
    } = props;
    return (
      <div className={styles.field}>
        <div className={panelStyles.detailLabel}>{label}</div>
        <div
          className={clsx(
            panelStyles.detailValue,
            canEdit && panelStyles.detailValueEditable,
            isEditing && panelStyles.detailValueEditing,
            !canEdit && styles.readonlyValue
          )}
          onDoubleClick={canEdit ? onStartEdit : undefined}
        >
          {isEditing ? (
            <select
              ref={editorRef}
              className={panelStyles.detailInlineInput}
              value={value}
              onChange={(event: ChangeEvent<HTMLSelectElement>) => onChange(event.target.value)}
              onKeyDown={(event: KeyboardEvent<HTMLSelectElement>) => {
                if (event.key === 'Enter') {
                  event.preventDefault();
                  onSave();
                } else if (event.key === 'Escape') {
                  event.preventDefault();
                  onCancel();
                }
              }}
              onBlur={onCancel}
              disabled={disabled}
              aria-label={label}
              data-testid={testId}
            >
              {options.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          ) : (
            displayValue ?? '未配置'
          )}
        </div>
      </div>
    );
  };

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
        {renderEditableSelect({
          label: 'Kline Interval',
          value: intervalValue,
          options: intervalOptions,
          disabled: intervalDisabled,
          isEditing: isIntervalEditing,
          canEdit: canEditInterval,
          onStartEdit: onIntervalStartEdit,
          onChange: onIntervalChange,
          onSave: onIntervalSave,
          onCancel: onIntervalCancel,
          testId: 'kline-interval-select',
          displayValue: intervalLabel
        })}
        {renderEditableSelect({
          label: 'Lookback Window',
          value: lookbackValue,
          options: lookbackOptions,
          disabled: lookbackDisabled,
          isEditing: isLookbackEditing,
          canEdit: canEditLookback,
          onStartEdit: onLookbackStartEdit,
          onChange: onLookbackChange,
          onSave: onLookbackSave,
          onCancel: onLookbackCancel,
          testId: 'kline-lookback-select',
          displayValue: lookbackLabel
        })}
        {renderEditableSelect({
          label: 'Aggregation',
          value: aggregationValue,
          options: aggregationOptions,
          disabled: aggregationDisabled,
          isEditing: isAggregationEditing,
          canEdit: canEditAggregation,
          onStartEdit: onAggregationStartEdit,
          onChange: onAggregationChange,
          onSave: onAggregationSave,
          onCancel: onAggregationCancel,
          testId: 'kline-aggregation-select',
          displayValue: aggregationLabel
        })}
        <div className={styles.field}>
        <div className={panelStyles.detailLabel}>交易时段</div>
        <div className={panelStyles.detailValue}>{scheduleHint}</div>
      </div>
      {renderEditableSelect({
        label: 'Timezone',
        value: timezoneDraft,
        options: timezoneOptions,
        disabled: timezoneDisabled,
        isEditing: isTimezoneEditing,
        canEdit: canEditTimezone,
        onStartEdit: onTimezoneStartEdit,
        onChange: onTimezoneChange,
        onSave: onTimezoneSave,
        onCancel: onTimezoneCancel,
        testId: 'kline-timezone-select',
        displayValue: timezone,
        editorRef: timezoneSelectRef
      })}
      {timezoneNotice ? (
        <div className={clsx(panelStyles.statusMessage, panelStyles.statusWarning)}>
          {timezoneNotice}
        </div>
      ) : null}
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
