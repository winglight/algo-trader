import { useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import type {
  ScannerRuntimeState,
  StrategyDetailSummary,
  StrategyItem
} from '@features/dashboard/types';
import type { ScannerUpdateStatus } from '@store/slices/strategiesSlice';
import type {
  ScannerChildConfigUpdatePayload,
  ScannerProfileUpdatePayload,
  ScannerScheduleUpdatePayload
} from '@services/strategyApi';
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
  onRunScan?: () => void;
  onToggleStreaming?: (next: boolean) => void;
  onSaveSchedule: (payload: ScannerScheduleUpdatePayload) => Promise<void>;
  onSaveProfile: (payload: ScannerProfileUpdatePayload) => Promise<void>;
  onSaveChildConfig: (payload: ScannerChildConfigUpdatePayload) => Promise<void>;
}

const WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const DEFAULT_TIMEZONE = 'UTC';

type ScheduleFormState = {
  frequency: string;
  timeOfDay: string;
  timezone: string;
  offsetSeconds: string;
  weekdays: number[];
  dayOfMonth: string;
};

type ProfileFilterRow = { id: string; key: string; value: string };

type ProfileFormState = {
  instrument: string;
  location: string;
  scanCode: string;
  numberOfRows: string;
  filters: ProfileFilterRow[];
};

type ChildParameterRow = { id: string; key: string; value: string };

type ChildFormState = {
  childStrategyType: string;
  maxChildren: string;
  selectionLimit: string;
  parameters: ChildParameterRow[];
};

const createRowId = () => `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

const parseWeekdays = (input: unknown): number[] => {
  if (!Array.isArray(input)) {
    return [];
  }
  const values: number[] = [];
  for (const candidate of input) {
    let normalized: number | null = null;
    if (typeof candidate === 'number' && Number.isFinite(candidate)) {
      normalized = Math.floor(candidate);
    } else if (typeof candidate === 'string') {
      const trimmed = candidate.trim();
      if (!trimmed) {
        continue;
      }
      const parsed = Number(trimmed);
      if (Number.isFinite(parsed)) {
        normalized = Math.floor(parsed);
      }
    }
    if (normalized === null) {
      continue;
    }
    if (normalized >= 0 && normalized <= 6 && !values.includes(normalized)) {
      values.push(normalized);
    }
  }
  return values.sort((a, b) => a - b);
};

const toTimeInputValue = (value: string | null | undefined): string => {
  if (!value) {
    return '';
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return '';
  }
  const match = trimmed.match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
  if (!match) {
    return trimmed;
  }
  const hours = match[1].padStart(2, '0');
  const minutes = match[2];
  return `${hours}:${minutes}`;
};

const stringifyValue = (value: unknown): string => {
  if (value == null) {
    return '';
  }
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch (error) {
    return String(value);
  }
};

const cloneScheduleState = (state: ScheduleFormState): ScheduleFormState => ({
  frequency: state.frequency,
  timeOfDay: state.timeOfDay,
  timezone: state.timezone,
  offsetSeconds: state.offsetSeconds,
  weekdays: [...state.weekdays],
  dayOfMonth: state.dayOfMonth
});

const cloneProfileState = (state: ProfileFormState): ProfileFormState => ({
  instrument: state.instrument,
  location: state.location,
  scanCode: state.scanCode,
  numberOfRows: state.numberOfRows,
  filters: state.filters.map((row) => ({ ...row }))
});

const cloneChildState = (state: ChildFormState): ChildFormState => ({
  childStrategyType: state.childStrategyType,
  maxChildren: state.maxChildren,
  selectionLimit: state.selectionLimit,
  parameters: state.parameters.map((row) => ({ ...row }))
});

const buildScheduleFormState = (summary: StrategyDetailSummary | null | undefined): ScheduleFormState => {
  const schedule = summary?.scannerSchedule ?? null;
  const record = schedule && typeof schedule === 'object' ? (schedule as Record<string, unknown>) : {};
  const frequency = typeof record.frequency === 'string' ? record.frequency : '';
  const rawTime =
    typeof record.time_of_day === 'string'
      ? record.time_of_day
      : typeof (record as { timeOfDay?: unknown }).timeOfDay === 'string'
        ? ((record as { timeOfDay?: string }).timeOfDay as string)
        : '';
  const timezone = typeof record.timezone === 'string' ? record.timezone : '';
  const offsetValueRaw =
    typeof record.offset_seconds === 'number'
      ? String(record.offset_seconds)
      : typeof record.offset_seconds === 'string'
        ? record.offset_seconds
        : typeof (record as { offsetSeconds?: unknown }).offsetSeconds === 'number'
          ? String((record as { offsetSeconds?: number }).offsetSeconds)
          : typeof (record as { offsetSeconds?: unknown }).offsetSeconds === 'string'
            ? ((record as { offsetSeconds?: string }).offsetSeconds as string)
            : '';
  const weekdaysSource =
    Array.isArray(record.weekdays)
      ? record.weekdays
      : Array.isArray((record as { weekDays?: unknown }).weekDays)
        ? ((record as { weekDays?: unknown }).weekDays as unknown[])
        : [];
  const dayOfMonthValue =
    typeof record.day_of_month === 'number'
      ? String(record.day_of_month)
      : typeof (record as { dayOfMonth?: unknown }).dayOfMonth === 'number'
        ? String((record as { dayOfMonth?: number }).dayOfMonth)
        : typeof record.day_of_month === 'string'
          ? record.day_of_month
          : typeof (record as { dayOfMonth?: unknown }).dayOfMonth === 'string'
            ? ((record as { dayOfMonth?: string }).dayOfMonth as string)
            : '';
  return {
    frequency,
    timeOfDay: toTimeInputValue(rawTime),
    timezone,
    offsetSeconds: offsetValueRaw,
    weekdays: parseWeekdays(weekdaysSource),
    dayOfMonth: dayOfMonthValue
  };
};

const buildProfileFormState = (summary: StrategyDetailSummary | null | undefined): ProfileFormState => {
  const profile = summary?.scannerProfile ?? null;
  if (!profile || typeof profile !== 'object') {
    return { instrument: '', location: '', scanCode: '', numberOfRows: '', filters: [] };
  }
  const record = profile as Record<string, unknown>;
  const instrument =
    typeof record.instrument === 'string'
      ? record.instrument
      : typeof (record as { sec_type?: unknown }).sec_type === 'string'
        ? ((record as { sec_type?: string }).sec_type as string)
        : typeof (record as { secType?: unknown }).secType === 'string'
          ? ((record as { secType?: string }).secType as string)
          : '';
  const location =
    typeof record.location_code === 'string'
      ? record.location_code
      : typeof (record as { locationCode?: unknown }).locationCode === 'string'
        ? ((record as { locationCode?: string }).locationCode as string)
        : '';
  const scanCode =
    typeof record.scan_code === 'string'
      ? record.scan_code
      : typeof (record as { scanCode?: unknown }).scanCode === 'string'
        ? ((record as { scanCode?: string }).scanCode as string)
        : '';
  const numberOfRows =
    typeof record.number_of_rows === 'number'
      ? String(record.number_of_rows)
      : typeof record.number_of_rows === 'string'
        ? record.number_of_rows
        : typeof (record as { numberOfRows?: unknown }).numberOfRows === 'number'
          ? String((record as { numberOfRows?: number }).numberOfRows)
          : typeof (record as { numberOfRows?: unknown }).numberOfRows === 'string'
            ? ((record as { numberOfRows?: string }).numberOfRows as string)
            : '';
  const filters: ProfileFilterRow[] = [];
  const filtersRecord =
    record.filters && typeof record.filters === 'object' && !Array.isArray(record.filters)
      ? (record.filters as Record<string, unknown>)
      : null;
  if (filtersRecord) {
    for (const [key, value] of Object.entries(filtersRecord)) {
      filters.push({ id: createRowId(), key, value: stringifyValue(value) });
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
    filters.push({ id: createRowId(), key, value: stringifyValue(value) });
  }
  return { instrument, location, scanCode, numberOfRows, filters };
};

const buildChildFormState = (summary: StrategyDetailSummary | null | undefined): ChildFormState => {
  const childStrategyType = typeof summary?.childStrategyType === 'string' ? summary.childStrategyType : '';
  const maxChildren =
    typeof summary?.maxChildren === 'number'
      ? String(summary.maxChildren)
      : summary?.maxChildren && typeof summary.maxChildren === 'string'
        ? summary.maxChildren
        : '';
  const selectionLimit =
    typeof summary?.selectionLimit === 'number'
      ? String(summary.selectionLimit)
      : summary?.selectionLimit && typeof summary.selectionLimit === 'string'
        ? summary.selectionLimit
        : '';
  const parametersRecord =
    summary?.childParameters && typeof summary.childParameters === 'object'
      ? (summary.childParameters as Record<string, unknown>)
      : null;
  const parameters: ChildParameterRow[] = [];
  if (parametersRecord) {
    for (const [key, value] of Object.entries(parametersRecord)) {
      parameters.push({ id: createRowId(), key, value: stringifyValue(value) });
    }
  }
  return { childStrategyType, maxChildren, selectionLimit, parameters };
};

const buildSchedulePayload = (draft: ScheduleFormState): ScannerScheduleUpdatePayload => {
  const payload: ScannerScheduleUpdatePayload = {
    frequency: draft.frequency.trim()
  };
  const timeValue = draft.timeOfDay.trim();
  payload.timeOfDay = timeValue ? timeValue : null;
  const timezoneValue = draft.timezone.trim();
  payload.timezone = timezoneValue || DEFAULT_TIMEZONE;
  const offsetValue = draft.offsetSeconds.trim();
  payload.offsetSeconds = offsetValue ? Number(offsetValue) : null;
  payload.weekdays = draft.weekdays.length ? [...draft.weekdays].sort((a, b) => a - b) : null;
  const dayValue = draft.dayOfMonth.trim();
  payload.dayOfMonth = dayValue ? Number(dayValue) : null;
  return payload;
};

const buildProfilePayload = (draft: ProfileFormState): ScannerProfileUpdatePayload => {
  const filters: Record<string, unknown> = {};
  for (const row of draft.filters) {
    const key = row.key.trim();
    const value = row.value.trim();
    if (!key || !value) {
      continue;
    }
    filters[key] = value;
  }
  return {
    instrument: draft.instrument.trim(),
    location: draft.location.trim(),
    scanCode: draft.scanCode.trim(),
    numberOfRows: draft.numberOfRows.trim() ? Number(draft.numberOfRows.trim()) : null,
    filters: Object.keys(filters).length ? filters : null
  };
};

const buildChildPayload = (draft: ChildFormState): ScannerChildConfigUpdatePayload => {
  const parameters: Record<string, unknown> = {};
  for (const row of draft.parameters) {
    const key = row.key.trim();
    const value = row.value.trim();
    if (!key || !value) {
      continue;
    }
    parameters[key] = value;
  }
  return {
    childStrategyType: draft.childStrategyType.trim(),
    maxChildren: draft.maxChildren.trim() ? Number(draft.maxChildren.trim()) : null,
    selectionLimit: draft.selectionLimit.trim() ? Number(draft.selectionLimit.trim()) : null,
    parameters: Object.keys(parameters).length ? parameters : null
  };
};

const validateSchedule = (draft: ScheduleFormState): string | null => {
  if (!draft.frequency.trim()) {
    return '请填写执行频率';
  }
  if (draft.timeOfDay.trim() && !/^\d{2}:\d{2}$/.test(draft.timeOfDay.trim())) {
    return '时间格式应为 HH:MM';
  }
  if (!draft.timezone.trim()) {
    return '请填写时区';
  }
  if (draft.offsetSeconds.trim() && !/^-?\d+$/.test(draft.offsetSeconds.trim())) {
    return '偏移需为整数';
  }
  if (draft.dayOfMonth.trim()) {
    const day = Number(draft.dayOfMonth.trim());
    if (!Number.isInteger(day) || day < 1 || day > 31) {
      return '月度日需在 1~31 之间';
    }
  }
  return null;
};

const validateProfile = (draft: ProfileFormState): string | null => {
  if (!draft.instrument.trim()) {
    return 'Instrument 字段必填';
  }
  if (!draft.location.trim()) {
    return 'Location 字段必填';
  }
  if (!draft.scanCode.trim()) {
    return 'Scan Code 字段必填';
  }
  if (draft.numberOfRows.trim()) {
    const rows = Number(draft.numberOfRows.trim());
    if (!Number.isInteger(rows) || rows <= 0) {
      return 'Number of Rows 需为正整数';
    }
  }
  for (const row of draft.filters) {
    const hasKey = !!row.key.trim();
    const hasValue = !!row.value.trim();
    if (hasKey !== hasValue) {
      return '过滤条件需同时填写键和值';
    }
  }
  return null;
};

const validateChild = (draft: ChildFormState): string | null => {
  if (!draft.childStrategyType.trim()) {
    return '子策略模板标识必填';
  }
  if (draft.maxChildren.trim()) {
    const value = Number(draft.maxChildren.trim());
    if (!Number.isInteger(value) || value <= 0) {
      return '最大子策略数需为正整数';
    }
  }
  if (draft.selectionLimit.trim()) {
    const value = Number(draft.selectionLimit.trim());
    if (!Number.isInteger(value) || value <= 0) {
      return '选择阈值需为正整数';
    }
  }
  for (const row of draft.parameters) {
    const hasKey = !!row.key.trim();
    const hasValue = !!row.value.trim();
    if (hasKey !== hasValue) {
      return '参数项需同时填写键和值';
    }
  }
  return null;
};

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

const buildScheduleDisplay = (state: ScheduleFormState) => {
  const weekdayLabel = state.weekdays.length
    ? state.weekdays.map((index) => WEEKDAY_LABELS[index] ?? `周${index + 1}`).join('、')
    : '默认工作日';
  return {
    frequency: state.frequency ? state.frequency.toUpperCase() : '未配置',
    timeOfDay: state.timeOfDay || '未配置',
    timezone: state.timezone || DEFAULT_TIMEZONE,
    offset: state.offsetSeconds ? formatNumber(Number(state.offsetSeconds)) : '—',
    weekdays: weekdayLabel,
    dayOfMonth: state.dayOfMonth ? `每月 ${state.dayOfMonth} 日` : '—'
  };
};

const buildProfileDisplay = (summary: StrategyDetailSummary | null | undefined) => {
  const profile = summary?.scannerProfile ?? null;
  if (!profile || typeof profile !== 'object') {
    return {
      instrument: '—',
      location: '—',
      scanCode: '—',
      numberOfRows: '—',
      filters: [] as Array<{ key: string; value: string }>
    };
  }
  const record = profile as Record<string, unknown>;
  const instrument =
    typeof record.instrument === 'string'
      ? record.instrument
      : typeof (record as { sec_type?: unknown }).sec_type === 'string'
        ? ((record as { sec_type?: string }).sec_type as string)
        : typeof (record as { secType?: unknown }).secType === 'string'
          ? ((record as { secType?: string }).secType as string)
          : '—';
  const location =
    typeof record.location_code === 'string'
      ? record.location_code
      : typeof (record as { locationCode?: unknown }).locationCode === 'string'
        ? ((record as { locationCode?: string }).locationCode as string)
        : '—';
  const scanCode =
    typeof record.scan_code === 'string'
      ? record.scan_code
      : typeof (record as { scanCode?: unknown }).scanCode === 'string'
        ? ((record as { scanCode?: string }).scanCode as string)
        : '—';
  const numberOfRows =
    typeof record.number_of_rows === 'number'
      ? formatNumber(record.number_of_rows)
      : typeof record.number_of_rows === 'string'
        ? record.number_of_rows
        : typeof (record as { numberOfRows?: unknown }).numberOfRows === 'number'
          ? formatNumber((record as { numberOfRows?: number }).numberOfRows as number)
          : typeof (record as { numberOfRows?: unknown }).numberOfRows === 'string'
            ? ((record as { numberOfRows?: string }).numberOfRows as string)
            : '—';
  const filters: Array<{ key: string; value: string }> = [];
  const filtersRecord =
    record.filters && typeof record.filters === 'object' && !Array.isArray(record.filters)
      ? (record.filters as Record<string, unknown>)
      : null;
  if (filtersRecord) {
    for (const [key, value] of Object.entries(filtersRecord)) {
      filters.push({ key, value: formatValue(value) });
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
    filters.push({ key, value: formatValue(value) });
  }
  return { instrument, location, scanCode, numberOfRows, filters };
};

const buildChildDisplay = (summary: StrategyDetailSummary | null | undefined) => {
  const parameters =
    summary?.childParameters && typeof summary.childParameters === 'object'
      ? (summary.childParameters as Record<string, unknown>)
      : null;
  const entries: Array<{ key: string; value: string }> = [];
  if (parameters) {
    for (const [key, value] of Object.entries(parameters)) {
      entries.push({ key, value: formatValue(value) });
    }
  }
  return {
    childStrategyType: summary?.childStrategyType ?? '—',
    maxChildren: formatNumber(summary?.maxChildren ?? null),
    selectionLimit: formatNumber(summary?.selectionLimit ?? null),
    parameters: entries
  };
};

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
  onRunScan,
  onToggleStreaming,
  onSaveSchedule,
  onSaveProfile,
  onSaveChildConfig
}: ScannerSummarySectionProps) => {
  const scheduleInitial = useMemo(() => buildScheduleFormState(summary), [summary]);
  const profileInitial = useMemo(() => buildProfileFormState(summary), [summary]);
  const childInitial = useMemo(() => buildChildFormState(summary), [summary]);
  const scheduleDisplay = useMemo(() => buildScheduleDisplay(scheduleInitial), [scheduleInitial]);
  const profileDisplay = useMemo(() => buildProfileDisplay(summary), [summary]);
  const childDisplay = useMemo(() => buildChildDisplay(summary), [summary]);

  const [editingSchedule, setEditingSchedule] = useState(false);
  const [editingProfile, setEditingProfile] = useState(false);
  const [editingChild, setEditingChild] = useState(false);

  const [scheduleDraft, setScheduleDraft] = useState<ScheduleFormState>(() => cloneScheduleState(scheduleInitial));
  const [profileDraft, setProfileDraft] = useState<ProfileFormState>(() => cloneProfileState(profileInitial));
  const [childDraft, setChildDraft] = useState<ChildFormState>(() => cloneChildState(childInitial));

  const [scheduleFormError, setScheduleFormError] = useState<string | null>(null);
  const [profileFormError, setProfileFormError] = useState<string | null>(null);
  const [childFormError, setChildFormError] = useState<string | null>(null);

  useEffect(() => {
    if (!editingSchedule) {
      setScheduleDraft(cloneScheduleState(scheduleInitial));
      setScheduleFormError(null);
    }
  }, [scheduleInitial, editingSchedule]);

  useEffect(() => {
    if (!editingProfile) {
      setProfileDraft(cloneProfileState(profileInitial));
      setProfileFormError(null);
    }
  }, [profileInitial, editingProfile]);

  useEffect(() => {
    if (!editingChild) {
      setChildDraft(cloneChildState(childInitial));
      setChildFormError(null);
    }
  }, [childInitial, editingChild]);

  const latestSelections = Array.isArray(runtime?.selections) ? runtime!.selections!.slice(0, 3) : [];
  const runMetadata =
    runtime?.metadata && typeof runtime.metadata === 'object' ? (runtime.metadata as Record<string, unknown>) : null;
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

  const toggleWeekday = (weekday: number) => {
    setScheduleDraft((previous) => {
      const exists = previous.weekdays.includes(weekday);
      const nextWeekdays = exists
        ? previous.weekdays.filter((value) => value !== weekday)
        : [...previous.weekdays, weekday];
      nextWeekdays.sort((a, b) => a - b);
      return { ...previous, weekdays: nextWeekdays };
    });
  };

  const handleScheduleSave = async () => {
    const validationMessage = validateSchedule(scheduleDraft);
    if (validationMessage) {
      setScheduleFormError(validationMessage);
      return;
    }
    setScheduleFormError(null);
    try {
      await onSaveSchedule(buildSchedulePayload(scheduleDraft));
      setEditingSchedule(false);
    } catch (error) {
      setScheduleFormError(error instanceof Error ? error.message : String(error));
    }
  };

  const handleProfileSave = async () => {
    const validationMessage = validateProfile(profileDraft);
    if (validationMessage) {
      setProfileFormError(validationMessage);
      return;
    }
    setProfileFormError(null);
    try {
      await onSaveProfile(buildProfilePayload(profileDraft));
      setEditingProfile(false);
    } catch (error) {
      setProfileFormError(error instanceof Error ? error.message : String(error));
    }
  };

  const handleChildSave = async () => {
    const validationMessage = validateChild(childDraft);
    if (validationMessage) {
      setChildFormError(validationMessage);
      return;
    }
    setChildFormError(null);
    try {
      await onSaveChildConfig(buildChildPayload(childDraft));
      setEditingChild(false);
    } catch (error) {
      setChildFormError(error instanceof Error ? error.message : String(error));
    }
  };

  const scheduleSaving = scheduleStatus === 'pending';
  const profileSaving = profileStatus === 'pending';
  const childSaving = childStatus === 'pending';

  return (
    <div className={styles.scannerStack}>
      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={styles.cardHeader}>
          <div className={panelStyles.sectionHeader}>Scanner 调度</div>
          <div className={styles.actionGroup}>
            {editingSchedule ? (
              <>
                <button
                  type="button"
                  className={clsx(styles.actionButton, styles.primaryAction)}
                  onClick={handleScheduleSave}
                  disabled={scheduleSaving}
                >
                  {scheduleSaving ? '保存中…' : '保存'}
                </button>
                <button
                  type="button"
                  className={clsx(styles.actionButton, styles.secondaryAction)}
                  onClick={() => {
                    setScheduleDraft(cloneScheduleState(scheduleInitial));
                    setScheduleFormError(null);
                    setEditingSchedule(false);
                  }}
                  disabled={scheduleSaving}
                >
                  取消
                </button>
              </>
            ) : (
              <button
                type="button"
                className={clsx(styles.actionButton, styles.secondaryAction)}
                onClick={() => {
                  setScheduleDraft(cloneScheduleState(scheduleInitial));
                  setScheduleFormError(null);
                  setEditingSchedule(true);
                }}
                disabled={scheduleSaving}
              >
                编辑
              </button>
            )}
          </div>
        </div>
        {scheduleFormError ? (
          <div className={styles.statusError} role="alert">
            {scheduleFormError}
          </div>
        ) : null}
        {!editingSchedule && scheduleStatus === 'success' ? (
          <div className={styles.statusSuccess}>保存成功</div>
        ) : null}
        {!editingSchedule && scheduleStatus === 'error' && scheduleError ? (
          <div className={styles.statusError} role="alert">
            {scheduleError}
          </div>
        ) : null}
        {editingSchedule ? (
          <div className={styles.formGrid}>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>执行频率</span>
              <input
                className={styles.fieldInput}
                value={scheduleDraft.frequency}
                onChange={(event) =>
                  setScheduleDraft((previous) => ({ ...previous, frequency: event.target.value }))
                }
                disabled={scheduleSaving}
                placeholder="例如：daily"
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>触发时间</span>
              <input
                className={styles.fieldInput}
                type="time"
                step={60}
                value={scheduleDraft.timeOfDay}
                onChange={(event) =>
                  setScheduleDraft((previous) => ({ ...previous, timeOfDay: event.target.value }))
                }
                disabled={scheduleSaving}
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>时区</span>
              <input
                className={styles.fieldInput}
                value={scheduleDraft.timezone}
                onChange={(event) =>
                  setScheduleDraft((previous) => ({ ...previous, timezone: event.target.value }))
                }
                disabled={scheduleSaving}
                placeholder="例如：America/New_York"
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>偏移（秒）</span>
              <input
                className={styles.fieldInput}
                type="number"
                value={scheduleDraft.offsetSeconds}
                onChange={(event) =>
                  setScheduleDraft((previous) => ({ ...previous, offsetSeconds: event.target.value }))
                }
                disabled={scheduleSaving}
              />
            </label>
            <div className={styles.formField}>
              <span className={styles.fieldLabel}>工作日</span>
              <div className={styles.weekdayOptions}>
                {WEEKDAY_LABELS.map((label, index) => (
                  <label key={label} className={styles.weekdayOption}>
                    <input
                      type="checkbox"
                      checked={scheduleDraft.weekdays.includes(index)}
                      onChange={() => toggleWeekday(index)}
                      disabled={scheduleSaving}
                    />
                    <span>{label}</span>
                  </label>
                ))}
              </div>
            </div>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>月度日</span>
              <input
                className={styles.fieldInput}
                type="number"
                min={1}
                max={31}
                value={scheduleDraft.dayOfMonth}
                onChange={(event) =>
                  setScheduleDraft((previous) => ({ ...previous, dayOfMonth: event.target.value }))
                }
                disabled={scheduleSaving}
              />
            </label>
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

      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={styles.cardHeader}>
          <div className={panelStyles.sectionHeader}>IB 订阅参数</div>
          <div className={styles.actionGroup}>
            {editingProfile ? (
              <>
                <button
                  type="button"
                  className={clsx(styles.actionButton, styles.primaryAction)}
                  onClick={handleProfileSave}
                  disabled={profileSaving}
                >
                  {profileSaving ? '保存中…' : '保存'}
                </button>
                <button
                  type="button"
                  className={clsx(styles.actionButton, styles.secondaryAction)}
                  onClick={() => {
                    setProfileDraft(cloneProfileState(profileInitial));
                    setProfileFormError(null);
                    setEditingProfile(false);
                  }}
                  disabled={profileSaving}
                >
                  取消
                </button>
              </>
            ) : (
              <button
                type="button"
                className={clsx(styles.actionButton, styles.secondaryAction)}
                onClick={() => {
                  setProfileDraft(cloneProfileState(profileInitial));
                  setProfileFormError(null);
                  setEditingProfile(true);
                }}
                disabled={profileSaving}
              >
                编辑
              </button>
            )}
          </div>
        </div>
        {profileFormError ? (
          <div className={styles.statusError} role="alert">
            {profileFormError}
          </div>
        ) : null}
        {!editingProfile && profileStatus === 'success' ? (
          <div className={styles.statusSuccess}>保存成功</div>
        ) : null}
        {!editingProfile && profileStatus === 'error' && profileError ? (
          <div className={styles.statusError} role="alert">
            {profileError}
          </div>
        ) : null}
        {editingProfile ? (
          <div className={styles.formGrid}>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>Instrument</span>
              <input
                className={styles.fieldInput}
                value={profileDraft.instrument}
                onChange={(event) =>
                  setProfileDraft((previous) => ({ ...previous, instrument: event.target.value }))
                }
                disabled={profileSaving}
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>Location</span>
              <input
                className={styles.fieldInput}
                value={profileDraft.location}
                onChange={(event) =>
                  setProfileDraft((previous) => ({ ...previous, location: event.target.value }))
                }
                disabled={profileSaving}
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>Scan Code</span>
              <input
                className={styles.fieldInput}
                value={profileDraft.scanCode}
                onChange={(event) =>
                  setProfileDraft((previous) => ({ ...previous, scanCode: event.target.value }))
                }
                disabled={profileSaving}
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>Number of Rows</span>
              <input
                className={styles.fieldInput}
                type="number"
                min={1}
                value={profileDraft.numberOfRows}
                onChange={(event) =>
                  setProfileDraft((previous) => ({ ...previous, numberOfRows: event.target.value }))
                }
                disabled={profileSaving}
              />
            </label>
            <div className={styles.formFieldFull}>
              <span className={styles.fieldLabel}>过滤条件</span>
              <div className={styles.filterEditor}>
                {profileDraft.filters.map((row) => (
                  <div key={row.id} className={styles.filterEditorRow}>
                    <input
                      className={styles.fieldInput}
                      value={row.key}
                      onChange={(event) =>
                        setProfileDraft((previous) => ({
                          ...previous,
                          filters: previous.filters.map((entry) =>
                            entry.id === row.id ? { ...entry, key: event.target.value } : entry
                          )
                        }))
                      }
                      disabled={profileSaving}
                      placeholder="键"
                    />
                    <input
                      className={styles.fieldInput}
                      value={row.value}
                      onChange={(event) =>
                        setProfileDraft((previous) => ({
                          ...previous,
                          filters: previous.filters.map((entry) =>
                            entry.id === row.id ? { ...entry, value: event.target.value } : entry
                          )
                        }))
                      }
                      disabled={profileSaving}
                      placeholder="值"
                    />
                    <button
                      type="button"
                      className={styles.removeRowButton}
                      onClick={() =>
                        setProfileDraft((previous) => ({
                          ...previous,
                          filters: previous.filters.filter((entry) => entry.id !== row.id)
                        }))
                      }
                      disabled={profileSaving}
                    >
                      删除
                    </button>
                  </div>
                ))}
                <button
                  type="button"
                  className={styles.addRowButton}
                  onClick={() =>
                    setProfileDraft((previous) => ({
                      ...previous,
                      filters: [...previous.filters, { id: createRowId(), key: '', value: '' }]
                    }))
                  }
                  disabled={profileSaving}
                >
                  添加过滤条件
                </button>
              </div>
            </div>
          </div>
        ) : (
          <>
            <dl className={styles.definitionList}>
              <div>
                <dt>Instrument</dt>
                <dd>{profileDisplay.instrument}</dd>
              </div>
              <div>
                <dt>Location</dt>
                <dd>{profileDisplay.location}</dd>
              </div>
              <div>
                <dt>Scan Code</dt>
                <dd>{profileDisplay.scanCode}</dd>
              </div>
              <div>
                <dt>Number of Rows</dt>
                <dd>{profileDisplay.numberOfRows}</dd>
              </div>
            </dl>
            {profileDisplay.filters.length ? (
              <div className={styles.filterList}>
                {profileDisplay.filters.map((entry) => (
                  <span key={`${entry.key}-${entry.value}`} className={styles.filterBadge}>
                    <span className={styles.filterKey}>{entry.key}</span>
                    <span className={styles.filterValue}>{entry.value}</span>
                  </span>
                ))}
              </div>
            ) : (
              <div className={styles.emptyHint}>未配置额外过滤条件。</div>
            )}
          </>
        )}
      </section>

      <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
        <div className={styles.cardHeader}>
          <div className={panelStyles.sectionHeader}>子策略模板</div>
          <div className={styles.actionGroup}>
            {editingChild ? (
              <>
                <button
                  type="button"
                  className={clsx(styles.actionButton, styles.primaryAction)}
                  onClick={handleChildSave}
                  disabled={childSaving}
                >
                  {childSaving ? '保存中…' : '保存'}
                </button>
                <button
                  type="button"
                  className={clsx(styles.actionButton, styles.secondaryAction)}
                  onClick={() => {
                    setChildDraft(cloneChildState(childInitial));
                    setChildFormError(null);
                    setEditingChild(false);
                  }}
                  disabled={childSaving}
                >
                  取消
                </button>
              </>
            ) : (
              <button
                type="button"
                className={clsx(styles.actionButton, styles.secondaryAction)}
                onClick={() => {
                  setChildDraft(cloneChildState(childInitial));
                  setChildFormError(null);
                  setEditingChild(true);
                }}
                disabled={childSaving}
              >
                编辑
              </button>
            )}
          </div>
        </div>
        {childFormError ? (
          <div className={styles.statusError} role="alert">
            {childFormError}
          </div>
        ) : null}
        {!editingChild && childStatus === 'success' ? (
          <div className={styles.statusSuccess}>保存成功</div>
        ) : null}
        {!editingChild && childStatus === 'error' && childError ? (
          <div className={styles.statusError} role="alert">
            {childError}
          </div>
        ) : null}
        {editingChild ? (
          <div className={styles.formGrid}>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>模板标识</span>
              <input
                className={styles.fieldInput}
                value={childDraft.childStrategyType}
                onChange={(event) =>
                  setChildDraft((previous) => ({ ...previous, childStrategyType: event.target.value }))
                }
                disabled={childSaving}
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>最大子策略数</span>
              <input
                className={styles.fieldInput}
                type="number"
                min={1}
                value={childDraft.maxChildren}
                onChange={(event) =>
                  setChildDraft((previous) => ({ ...previous, maxChildren: event.target.value }))
                }
                disabled={childSaving}
              />
            </label>
            <label className={styles.formField}>
              <span className={styles.fieldLabel}>选择阈值</span>
              <input
                className={styles.fieldInput}
                type="number"
                min={1}
                value={childDraft.selectionLimit}
                onChange={(event) =>
                  setChildDraft((previous) => ({ ...previous, selectionLimit: event.target.value }))
                }
                disabled={childSaving}
              />
            </label>
            <div className={styles.formFieldFull}>
              <span className={styles.fieldLabel}>参数配置</span>
              <div className={styles.filterEditor}>
                {childDraft.parameters.map((row) => (
                  <div key={row.id} className={styles.filterEditorRow}>
                    <input
                      className={styles.fieldInput}
                      value={row.key}
                      onChange={(event) =>
                        setChildDraft((previous) => ({
                          ...previous,
                          parameters: previous.parameters.map((entry) =>
                            entry.id === row.id ? { ...entry, key: event.target.value } : entry
                          )
                        }))
                      }
                      disabled={childSaving}
                      placeholder="参数名"
                    />
                    <input
                      className={styles.fieldInput}
                      value={row.value}
                      onChange={(event) =>
                        setChildDraft((previous) => ({
                          ...previous,
                          parameters: previous.parameters.map((entry) =>
                            entry.id === row.id ? { ...entry, value: event.target.value } : entry
                          )
                        }))
                      }
                      disabled={childSaving}
                      placeholder="参数值"
                    />
                    <button
                      type="button"
                      className={styles.removeRowButton}
                      onClick={() =>
                        setChildDraft((previous) => ({
                          ...previous,
                          parameters: previous.parameters.filter((entry) => entry.id !== row.id)
                        }))
                      }
                      disabled={childSaving}
                    >
                      删除
                    </button>
                  </div>
                ))}
                <button
                  type="button"
                  className={styles.addRowButton}
                  onClick={() =>
                    setChildDraft((previous) => ({
                      ...previous,
                      parameters: [...previous.parameters, { id: createRowId(), key: '', value: '' }]
                    }))
                  }
                  disabled={childSaving}
                >
                  添加参数
                </button>
              </div>
            </div>
          </div>
        ) : (
          <>
            <dl className={styles.definitionList}>
              <div>
                <dt>模板标识</dt>
                <dd>{childDisplay.childStrategyType ?? '—'}</dd>
              </div>
              <div>
                <dt>最大子策略数</dt>
                <dd>{childDisplay.maxChildren}</dd>
              </div>
              <div>
                <dt>选择阈值</dt>
                <dd>{childDisplay.selectionLimit}</dd>
              </div>
            </dl>
            {childDisplay.parameters.length ? (
              <div className={styles.childParameterGrid}>
                {childDisplay.parameters.map((entry) => (
                  <div key={entry.key} className={styles.childParameterItem}>
                    <span className={styles.childParameterKey}>{entry.key}</span>
                    <span className={styles.childParameterValue}>{entry.value}</span>
                  </div>
                ))}
              </div>
            ) : (
              <div className={styles.emptyHint}>子策略参数未配置。</div>
            )}
          </>
        )}
      </section>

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
