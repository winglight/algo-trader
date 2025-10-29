import { useEffect, useId, useMemo, useState } from 'react';
import clsx from 'clsx';
import type { ScannerScheduleUpdatePayload } from '@services/strategyApi';
import type { ScannerUpdateStatus } from '@store/slices/strategiesSlice';
import {
  WEEKDAY_LABELS,
  ScheduleFormState,
  buildSchedulePayload,
  buildScheduleDisplay,
  cloneScheduleState,
  normalizeScheduleDraft,
  validateSchedule
} from './ScannerSummaryFormUtils';
import { FieldHelp } from '@components/FieldHelp';
import { getScannerHelpText } from './scannerFieldHelp';
import panelStyles from '../StrategyDetailPanel.module.css';
import styles from './ScannerSummarySection.module.css';

interface ScannerScheduleCardProps {
  initial: ScheduleFormState;
  status: ScannerUpdateStatus;
  error?: string;
  onSave: (payload: ScannerScheduleUpdatePayload) => Promise<void>;
}

const FREQUENCY_OPTIONS = [
  { value: 'hourly', label: '每小时' },
  { value: 'daily', label: '每天' },
  { value: 'weekly', label: '每周' },
  { value: 'monthly', label: '每月' }
];

const buildTimezoneOptions = () => {
  const offsets: Array<{ value: string; label: string }> = [];
  for (let hour = -12; hour <= 14; hour += 1) {
    if (hour === 0) {
      offsets.push({ value: 'UTC', label: 'UTC±00:00' });
      continue;
    }
    const sign = hour > 0 ? '+' : '-';
    const absolute = Math.abs(hour).toString().padStart(2, '0');
    const label = `UTC${sign}${absolute}:00`;
    const value = hour > 0 ? `Etc/GMT-${absolute.replace(/^0/, '')}` : `Etc/GMT+${absolute.replace(/^0/, '')}`;
    offsets.push({ value, label });
  }
  return offsets;
};

const TIMEZONE_OPTIONS = buildTimezoneOptions();

const ScannerScheduleCard = ({ initial, status, error, onSave }: ScannerScheduleCardProps) => {
  const [editing, setEditing] = useState(false);
  const [savedState, setSavedState] = useState<ScheduleFormState>(() => cloneScheduleState(initial));
  const [draft, setDraft] = useState<ScheduleFormState>(() => cloneScheduleState(initial));
  const [formError, setFormError] = useState<string | null>(null);

  useEffect(() => {
    setSavedState(cloneScheduleState(initial));
    if (!editing) {
      setDraft(cloneScheduleState(initial));
      setFormError(null);
    }
  }, [initial, editing]);

  const scheduleSaving = status === 'pending';
  const scheduleDisplay = useMemo(() => buildScheduleDisplay(savedState), [savedState]);
  const frequencyOptions = useMemo(() => {
    if (draft.frequency && !FREQUENCY_OPTIONS.some((option) => option.value === draft.frequency)) {
      return [...FREQUENCY_OPTIONS, { value: draft.frequency, label: draft.frequency }];
    }
    return FREQUENCY_OPTIONS;
  }, [draft.frequency]);

  const timezoneOptions = useMemo(() => {
    const trimmed = draft.timezone.trim();
    if (trimmed && !TIMEZONE_OPTIONS.some((option) => option.value === trimmed)) {
      return [...TIMEZONE_OPTIONS, { value: trimmed, label: trimmed }];
    }
    return TIMEZONE_OPTIONS;
  }, [draft.timezone]);

  const showOffset = draft.frequency === 'hourly' || draft.frequency === 'daily';
  const showWeekdays = draft.frequency === 'weekly';
  const showDayOfMonth = draft.frequency === 'monthly';

  const toggleWeekday = (weekday: number) => {
    setDraft((previous) => {
      const exists = previous.weekdays.includes(weekday);
      const nextWeekdays = exists
        ? previous.weekdays.filter((value) => value !== weekday)
        : [...previous.weekdays, weekday];
      nextWeekdays.sort((a, b) => a - b);
      return { ...previous, weekdays: nextWeekdays };
    });
  };

  const frequencyId = useId();
  const timeOfDayId = useId();
  const timezoneId = useId();
  const offsetId = useId();
  const dayOfMonthId = useId();
  const weekdaysLabelId = useId();
  const weekdaysGroupId = `${weekdaysLabelId}-group`;
  const weekdayBaseId = useId();
  const weekdayOptionIds = useMemo(
    () => WEEKDAY_LABELS.map((_, index) => `${weekdayBaseId}-${index}`),
    [weekdayBaseId]
  );

  const handleEdit = () => {
    setDraft(cloneScheduleState(savedState));
    setFormError(null);
    setEditing(true);
  };

  const handleCancel = () => {
    setDraft(cloneScheduleState(savedState));
    setFormError(null);
    setEditing(false);
  };

  const handleSave = async () => {
    const validationMessage = validateSchedule(draft);
    if (validationMessage) {
      setFormError(validationMessage);
      return;
    }
    setFormError(null);
    try {
      await onSave(buildSchedulePayload(draft));
      const normalized = normalizeScheduleDraft(draft);
      setSavedState(cloneScheduleState(normalized));
      setDraft(cloneScheduleState(normalized));
      setEditing(false);
    } catch (saveError) {
      setFormError(saveError instanceof Error ? saveError.message : String(saveError));
    }
  };

  return (
    <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
      <div className={styles.cardHeader}>
        <div className={panelStyles.sectionHeader}>Scanner 调度</div>
        <div className={styles.actionGroup}>
          {editing ? (
            <>
              <button
                type="button"
                className={clsx(styles.actionButton, styles.primaryAction)}
                onClick={handleSave}
                disabled={scheduleSaving}
              >
                {scheduleSaving ? '保存中…' : '保存'}
              </button>
              <button
                type="button"
                className={clsx(styles.actionButton, styles.secondaryAction)}
                onClick={handleCancel}
                disabled={scheduleSaving}
              >
                取消
              </button>
            </>
          ) : (
            <button
              type="button"
              className={clsx(styles.actionButton, styles.secondaryAction)}
              onClick={handleEdit}
              disabled={scheduleSaving}
            >
              编辑
            </button>
          )}
        </div>
      </div>
      {formError ? (
        <div className={styles.statusError} role="alert">
          {formError}
        </div>
      ) : null}
      {!editing && status === 'success' ? <div className={styles.statusSuccess}>保存成功</div> : null}
      {!editing && status === 'error' && error ? (
        <div className={styles.statusError} role="alert">
          {error}
        </div>
      ) : null}
      {editing ? (
        <div className={styles.formGrid}>
          <div className={styles.formField}>
            <FieldHelp
              className={styles.fieldLabel}
              label="执行频率"
              description={getScannerHelpText('schedule.frequency')}
              htmlFor={frequencyId}
            />
            <select
              id={frequencyId}
              className={styles.fieldInput}
              value={draft.frequency}
              onChange={(event) => {
                const nextFrequency = event.target.value;
                setDraft((previous) => {
                  const nextState = { ...previous, frequency: nextFrequency };
                  if (nextFrequency !== 'weekly' && previous.weekdays.length) {
                    nextState.weekdays = [];
                  }
                  if (nextFrequency !== 'monthly' && previous.dayOfMonth) {
                    nextState.dayOfMonth = '';
                  }
                  if (nextFrequency !== 'hourly' && nextFrequency !== 'daily' && previous.offsetSeconds) {
                    nextState.offsetSeconds = '';
                  }
                  return nextState;
                });
              }}
              disabled={scheduleSaving}
            >
              <option value="">请选择频率</option>
              {frequencyOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.formField}>
            <FieldHelp
              className={styles.fieldLabel}
              label="触发时间"
              description={getScannerHelpText('schedule.timeOfDay')}
              htmlFor={timeOfDayId}
            />
            <input
              id={timeOfDayId}
              className={styles.fieldInput}
              type="time"
              step={60}
              value={draft.timeOfDay}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, timeOfDay: event.target.value }))
              }
              disabled={scheduleSaving}
            />
          </div>
          <div className={styles.formField}>
            <FieldHelp
              className={styles.fieldLabel}
              label="时区"
              description={getScannerHelpText('schedule.timezone')}
              htmlFor={timezoneId}
            />
            <select
              id={timezoneId}
              className={styles.fieldInput}
              value={draft.timezone}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, timezone: event.target.value }))
              }
              disabled={scheduleSaving}
            >
              <option value="">请选择时区</option>
              {timezoneOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          {showOffset ? (
            <div className={styles.formField}>
              <FieldHelp
                className={styles.fieldLabel}
                label="偏移（秒）"
                description={getScannerHelpText('schedule.offsetSeconds')}
                htmlFor={offsetId}
              />
              <input
                id={offsetId}
                className={styles.fieldInput}
                type="number"
                value={draft.offsetSeconds}
                onChange={(event) =>
                  setDraft((previous) => ({ ...previous, offsetSeconds: event.target.value }))
                }
                disabled={scheduleSaving}
              />
            </div>
          ) : null}
          {showWeekdays ? (
            <div className={styles.formField}>
              <FieldHelp
                id={weekdaysLabelId}
                className={styles.fieldLabel}
                label="工作日"
                description={getScannerHelpText('schedule.weekdays')}
              />
              <div
                className={styles.weekdayOptions}
                role="group"
                aria-labelledby={weekdaysLabelId}
                id={weekdaysGroupId}
              >
                {WEEKDAY_LABELS.map((label, index) => {
                  const optionId = weekdayOptionIds[index];
                  return (
                    <label key={label} className={styles.weekdayOption} htmlFor={optionId}>
                      <input
                        id={optionId}
                        type="checkbox"
                        checked={draft.weekdays.includes(index)}
                        onChange={() => toggleWeekday(index)}
                        disabled={scheduleSaving}
                      />
                      <span>{label}</span>
                    </label>
                  );
                })}
              </div>
            </div>
          ) : null}
          {showDayOfMonth ? (
            <div className={styles.formField}>
              <FieldHelp
                className={styles.fieldLabel}
                label="月度日"
                description={getScannerHelpText('schedule.dayOfMonth')}
                htmlFor={dayOfMonthId}
              />
              <input
                id={dayOfMonthId}
                className={styles.fieldInput}
                type="number"
                min={1}
                max={31}
                value={draft.dayOfMonth}
                onChange={(event) =>
                  setDraft((previous) => ({ ...previous, dayOfMonth: event.target.value }))
                }
                disabled={scheduleSaving}
              />
            </div>
          ) : null}
        </div>
      ) : (
        <dl className={styles.definitionList}>
          <div>
            <dt>执行频率</dt>
            <dd>{scheduleDisplay.frequency}</dd>
          </div>
          <div>
            <dt>触发时间</dt>
            <dd>{scheduleDisplay.timeOfDay}</dd>
          </div>
          <div>
            <dt>时区</dt>
            <dd>{scheduleDisplay.timezone}</dd>
          </div>
          <div>
            <dt>偏移（秒）</dt>
            <dd>{scheduleDisplay.offset}</dd>
          </div>
          <div>
            <dt>工作日</dt>
            <dd>{scheduleDisplay.weekdays}</dd>
          </div>
          <div>
            <dt>月度日</dt>
            <dd>{scheduleDisplay.dayOfMonth}</dd>
          </div>
        </dl>
      )}
    </section>
  );
};

export default ScannerScheduleCard;
