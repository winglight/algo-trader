import type { StrategyDetailSummary, StrategyTemplateItem } from '@features/dashboard/types';
import type {
  ScannerChildConfigUpdatePayload,
  ScannerProfileUpdatePayload,
  ScannerScheduleUpdatePayload
} from '@services/strategyApi';

export const WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
export const DEFAULT_TIMEZONE = 'UTC';

export type ScheduleFormState = {
  frequency: string;
  timeOfDay: string;
  timezone: string;
  offsetSeconds: string;
  weekdays: number[];
  dayOfMonth: string;
};

export type ProfileFilterRow = { id: string; key: string; value: string };

export type ProfileFormState = {
  instrument: string;
  location: string;
  scanCode: string;
  numberOfRows: string;
  filters: ProfileFilterRow[];
};

export type ChildParameterRow = { id: string; key: string; value: string };

export type ChildFormState = {
  childStrategyType: string;
  maxChildren: string;
  selectionLimit: string;
  parameters: ChildParameterRow[];
};

export const createRowId = () => `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

export const parseWeekdays = (input: unknown): number[] => {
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

export const toTimeInputValue = (value: string | null | undefined): string => {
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

export const stringifyValue = (value: unknown): string => {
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

export const cloneScheduleState = (state: ScheduleFormState): ScheduleFormState => ({
  frequency: state.frequency,
  timeOfDay: state.timeOfDay,
  timezone: state.timezone,
  offsetSeconds: state.offsetSeconds,
  weekdays: [...state.weekdays],
  dayOfMonth: state.dayOfMonth
});

export const cloneProfileState = (state: ProfileFormState): ProfileFormState => ({
  instrument: state.instrument,
  location: state.location,
  scanCode: state.scanCode,
  numberOfRows: state.numberOfRows,
  filters: state.filters.map((row) => ({ ...row }))
});

export const cloneChildState = (state: ChildFormState): ChildFormState => ({
  childStrategyType: state.childStrategyType,
  maxChildren: state.maxChildren,
  selectionLimit: state.selectionLimit,
  parameters: state.parameters.map((row) => ({ ...row }))
});

export const buildScheduleFormState = (
  summary: StrategyDetailSummary | null | undefined
): ScheduleFormState => {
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

export const buildProfileFormState = (
  summary: StrategyDetailSummary | null | undefined
): ProfileFormState => {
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

export const buildChildFormState = (
  summary: StrategyDetailSummary | null | undefined
): ChildFormState => {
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

export const buildChildParametersFromTemplate = (
  template: StrategyTemplateItem | null | undefined
): ChildParameterRow[] => {
  if (!template || !Array.isArray(template.parameters) || !template.parameters.length) {
    return [];
  }
  const rows: ChildParameterRow[] = [];
  for (const parameter of template.parameters) {
    if (!parameter || typeof parameter !== 'object') {
      continue;
    }
    const key = typeof parameter.name === 'string' ? parameter.name.trim() : '';
    if (!key) {
      continue;
    }
    const defaultCandidate =
      parameter.defaultValue !== undefined && parameter.defaultValue !== null
        ? parameter.defaultValue
        : parameter.value;
    if (defaultCandidate === undefined || defaultCandidate === null) {
      continue;
    }
    const value = stringifyValue(defaultCandidate);
    if (!value.trim()) {
      continue;
    }
    rows.push({ id: createRowId(), key, value });
  }
  return rows;
};

export const buildSchedulePayload = (draft: ScheduleFormState): ScannerScheduleUpdatePayload => {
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

export const buildProfilePayload = (draft: ProfileFormState): ScannerProfileUpdatePayload => {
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

export const buildChildPayload = (draft: ChildFormState): ScannerChildConfigUpdatePayload => {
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

export const validateSchedule = (draft: ScheduleFormState): string | null => {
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

export const validateProfile = (draft: ProfileFormState): string | null => {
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

export const validateChild = (draft: ChildFormState): string | null => {
  if (!draft.childStrategyType.trim()) {
    return '子策略必选';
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

export const normalizeScheduleDraft = (draft: ScheduleFormState): ScheduleFormState => ({
  frequency: draft.frequency.trim(),
  timeOfDay: toTimeInputValue(draft.timeOfDay.trim()),
  timezone: draft.timezone.trim(),
  offsetSeconds: draft.offsetSeconds.trim(),
  weekdays: [...draft.weekdays].sort((a, b) => a - b),
  dayOfMonth: draft.dayOfMonth.trim()
});

export const normalizeProfileDraft = (draft: ProfileFormState): ProfileFormState => ({
  instrument: draft.instrument.trim(),
  location: draft.location.trim(),
  scanCode: draft.scanCode.trim(),
  numberOfRows: draft.numberOfRows.trim(),
  filters: draft.filters
    .map((row) => ({ ...row, key: row.key.trim(), value: row.value.trim() }))
    .filter((row) => row.key || row.value)
});

export const normalizeChildDraft = (draft: ChildFormState): ChildFormState => ({
  childStrategyType: draft.childStrategyType.trim(),
  maxChildren: draft.maxChildren.trim(),
  selectionLimit: draft.selectionLimit.trim(),
  parameters: draft.parameters
    .map((row) => ({ ...row, key: row.key.trim(), value: row.value.trim() }))
    .filter((row) => row.key || row.value)
});

export const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString('zh-CN', { hour12: false });
};

export const formatNumber = (value: unknown): string => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value.toLocaleString('zh-CN');
  }
  if (typeof value === 'string' && value.trim()) {
    return value;
  }
  return '—';
};

export const formatValue = (value: unknown): string => {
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

export const buildScheduleDisplay = (state: ScheduleFormState) => {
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

export const buildProfileDisplay = (summary: StrategyDetailSummary | null | undefined) => {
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

export const buildChildDisplay = (summary: StrategyDetailSummary | null | undefined) => {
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
