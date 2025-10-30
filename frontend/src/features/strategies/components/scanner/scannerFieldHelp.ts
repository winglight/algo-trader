import type { ScannerFilterDefinition } from '@features/dashboard/types';

export type ScannerFieldHelpId =
  | 'schedule.frequency'
  | 'schedule.timeOfDay'
  | 'schedule.timezone'
  | 'schedule.offsetSeconds'
  | 'schedule.weekdays'
  | 'schedule.dayOfMonth'
  | 'profile.instrument'
  | 'profile.location'
  | 'profile.scanCode'
  | 'profile.numberOfRows'
  | 'profile.filters'
  | 'child.childStrategyType'
  | 'child.maxChildren'
  | 'child.selectionLimit'
  | 'child.parameters';

export type ScannerFieldHelpRegistry = Record<string, string> &
  Partial<Record<ScannerFieldHelpId, string>>;

const buildFrequencyHelp = () =>
  [
    '控制扫描任务的基础执行节奏。',
    'Hourly 以整点为基准，可配合偏移秒调整触发时间；Daily 在指定时刻触发；Weekly 仅在选中的工作日运行；Monthly 会在指定日历日运行。',
    '根据 IB 限流建议，请避免把频率设置得过高。'
  ].join(' ');

const buildTimeOfDayHelp = () =>
  [
    '定义在所选时区内的触发时间 (HH:MM)。',
    'Daily/Weekly/Monthly 会在该时刻尝试发起订阅，Hourly 会把它视为每日的起点。',
    '若仅需要开盘后延迟，可改用“偏移秒”字段。'
  ].join(' ');

const buildTimezoneHelp = () =>
  [
    '决定如何解释触发时间并用于计算下一次调度。',
    '支持标准 IANA/Etc 时区字符串，例如 America/New_York、UTC 或 Etc/GMT-8。',
    '若 IB 账户位于其他时区，需同步调整此字段以避免盘前/收盘错位。'
  ].join(' ');

const buildOffsetHelp = () =>
  [
    '在 Hourly/Daily 模式下追加的秒级偏移，可用于绕开开盘拥堵或等待数据准备。',
    '正数表示延后触发，负数表示提前请求。',
    'Weekly/Monthly 会忽略此字段。'
  ].join(' ');

const buildWeekdayHelp = () =>
  [
    '仅在 Weekly 频率下启用，对应周一(0)至周日(6) 的工作日索引。',
    '至少选择一个工作日，系统会在这些日期的指定时间触发扫描。'
  ].join(' ');

const buildDayOfMonthHelp = () =>
  [
    'Monthly 频率下的日历日 (1~31)。',
    '若当月无该日期，系统会在月底最后一个可用交易日运行。'
  ].join(' ');

const buildInstrumentHelp = () =>
  [
    'IB Scanner 的 instrument / secType 字段，决定订阅的合约类别。',
    '常见值包括 STK(股票)、FUT(期货)、IND(指数) 等。',
    '必须与下方 Location、Scan Code 组合匹配，才能返回有效候选。'
  ].join(' ');

const buildLocationHelp = () =>
  [
    'IB location_code，限定交易所或地区范围。',
    '例如 STK.US.MAJOR 代表美国主要股票市场，FUT.GLOBEX 代表 CME Globex 期货。',
    '精确的 Location 能降低噪音与请求体积。'
  ].join(' ');

const buildScanCodeHelp = () =>
  [
    'IB scan_code，定义排名算法与筛选类别（如 TOP_PERC_GAIN、HOT_BY_VOLUME 等）。',
    '不同 Scan Code 会影响可用过滤字段与排序逻辑。',
    '请根据策略目标选择与 instrument/location 相符的代码。'
  ].join(' ');

const buildNumberOfRowsHelp = () =>
  [
    '限制 IB 返回的候选行数，默认 50。',
    'IB API 通常允许 1~50 行，个别扫描可能放宽至 100，但数量越多延迟越大。',
    '建议与子策略最大并发数保持一致，以免产生多余候选。'
  ].join(' ');

const buildFiltersHelp = () =>
  [
    '用于补充未在上方结构化字段中覆盖的自定义过滤条件。',
    '从下拉列表中选择 IB 预定义字段后，界面会根据字段类型展示数值输入、滑块、布尔开关或枚举选项，并自动应用范围校验。',
    '历史配置若包含已失效的键名，会提示“字段 ×× 暂不受支持”，需切换为列表中的合法字段。',
    '可通过“添加过滤条件”按钮维护多组条件，未选择字段的行不会提交到后端。'
  ].join(' ');

const buildChildStrategyHelp = () =>
  [
    '选择扫描结果要启动的子策略模板。',
    '下拉列表会过滤掉 Scanner 自身与自定义占位模板，建议选择能直接交易候选的策略。',
    '切换模板时会自动加载模板定义的默认参数。'
  ].join(' ');

const buildMaxChildrenHelp = () =>
  [
    '限制同一时间允许运行的子策略实例数量。',
    '一旦活跃子策略超过该值，控制器会回收最早的实例。',
    '请确保该值与账户持仓、风控限制及 IB 并发连接相匹配。'
  ].join(' ');

const buildSelectionLimitHelp = () =>
  [
    '展示根据“最大子策略数”推导出的单次扫描选股上限。',
    '当配置未显式提供 selection_limit 时，系统会使用 max_children 作为默认值。',
    '如果后端返回更小的 selection_limit，这里会反映最终生效的数字。'
  ].join(' ');

const buildChildParametersHelp = () =>
  [
    '为选定子策略模板追加键值参数。',
    '模板提供的预设会自动填充，手动新增的行将覆盖运行时传递的参数。',
    '可为空，但缺少关键参数可能导致子策略无法启动。'
  ].join(' ');

export const BASE_SCANNER_FIELD_HELP: Record<ScannerFieldHelpId, string> = {
  'schedule.frequency': buildFrequencyHelp(),
  'schedule.timeOfDay': buildTimeOfDayHelp(),
  'schedule.timezone': buildTimezoneHelp(),
  'schedule.offsetSeconds': buildOffsetHelp(),
  'schedule.weekdays': buildWeekdayHelp(),
  'schedule.dayOfMonth': buildDayOfMonthHelp(),
  'profile.instrument': buildInstrumentHelp(),
  'profile.location': buildLocationHelp(),
  'profile.scanCode': buildScanCodeHelp(),
  'profile.numberOfRows': buildNumberOfRowsHelp(),
  'profile.filters': buildFiltersHelp(),
  'child.childStrategyType': buildChildStrategyHelp(),
  'child.maxChildren': buildMaxChildrenHelp(),
  'child.selectionLimit': buildSelectionLimitHelp(),
  'child.parameters': buildChildParametersHelp()
};

const formatNumericRange = (min?: number | null, max?: number | null) => {
  const parts: string[] = [];
  if (typeof min === 'number') {
    parts.push(`≥ ${min}`);
  }
  if (typeof max === 'number') {
    parts.push(`≤ ${max}`);
  }
  return parts.length ? parts.join('，') : '';
};

const describeFilterType = (definition: ScannerFilterDefinition): string | null => {
  const type = definition.type?.toLowerCase().trim();
  if (!type) {
    return null;
  }
  if (['int', 'integer', 'number', 'float', 'double'].includes(type)) {
    return '请输入数字值，可结合最小/最大限制。';
  }
  if (['bool', 'boolean'].includes(type)) {
    return '布尔开关字段，可选 true/false。';
  }
  if (['enum', 'select', 'choice'].includes(type) && definition.options?.length) {
    return '请从下拉列表选择可用选项。';
  }
  if (['string', 'text'].includes(type)) {
    return '支持文本输入，建议遵循 IB 要求的格式。';
  }
  return `字段类型：${definition.type}`;
};

const formatOptions = (definition: ScannerFilterDefinition): string | null => {
  if (!definition.options?.length) {
    return null;
  }
  const labels = definition.options
    .map((option) => {
      const value = String(option.value);
      const label = option.label?.trim();
      return label ? `${label}(${value})` : value;
    })
    .join('、');
  return `可选值：${labels}`;
};

const formatDefinitionValue = (value: unknown): string => {
  if (value === null || value === undefined) {
    return '';
  }
  if (Array.isArray(value) || (typeof value === 'object' && value)) {
    try {
      return JSON.stringify(value);
    } catch (error) {
      return String(value);
    }
  }
  return String(value);
};

const describeDefaultValue = (definition: ScannerFilterDefinition): string | null => {
  const value = definition.defaultValue;
  if (value === undefined || value === null || value === '') {
    return null;
  }
  return `默认值：${formatDefinitionValue(value)}。`;
};

const describePlaceholder = (definition: ScannerFilterDefinition): string | null => {
  const placeholder = definition.placeholder?.trim();
  return placeholder ? `占位提示：${placeholder}。` : null;
};

const describeFilterDefinition = (definition: ScannerFilterDefinition): string => {
  const label = definition.label?.trim() || definition.key;
  const description = definition.description?.trim();
  const range = formatNumericRange(definition.min ?? null, definition.max ?? null);
  const pieces: string[] = [];
  pieces.push(`${label}（字段 ${definition.key}）`);
  if (description) {
    pieces.push(description);
  } else {
    pieces.push('IB 预定义筛选字段。');
  }
  const typeHint = describeFilterType(definition);
  if (typeHint) {
    pieces.push(typeHint);
  }
  const rangeHint = range ? `取值范围：${range}。` : null;
  if (rangeHint) {
    pieces.push(rangeHint);
  }
  const optionsHint = formatOptions(definition);
  if (optionsHint) {
    pieces.push(`${optionsHint}。`);
  }
  const defaultHint = describeDefaultValue(definition);
  if (defaultHint) {
    pieces.push(defaultHint);
  }
  const placeholderHint = describePlaceholder(definition);
  if (placeholderHint) {
    pieces.push(placeholderHint);
  }
  if (definition.required) {
    pieces.push('此字段为必填项。');
  }
  return pieces.join(' ');
};

export const createScannerFieldHelpRegistry = (
  definitions?: ScannerFilterDefinition[] | null,
  base: ScannerFieldHelpRegistry = BASE_SCANNER_FIELD_HELP
): ScannerFieldHelpRegistry => {
  const registry: ScannerFieldHelpRegistry = { ...base };
  if (definitions) {
    definitions.forEach((definition) => {
      if (!definition?.key) {
        return;
      }
      const key = `profile.filters.${definition.key}`;
      registry[key] = describeFilterDefinition(definition);
    });
  }
  return registry;
};

export const getScannerHelpText = (
  id: string,
  options?: {
    registry?: ScannerFieldHelpRegistry;
    definitions?: ScannerFilterDefinition[] | null;
    fallback?: string;
  }
): string => {
  const registry = options?.registry ?? createScannerFieldHelpRegistry(options?.definitions);
  const fallback = options?.fallback ?? '';
  return registry[id] ?? fallback;
};

export const SCANNER_FIELD_HELP: ScannerFieldHelpRegistry = createScannerFieldHelpRegistry();

export const getScannerFilterHelp = (
  definitionKey: string,
  options?: {
    registry?: ScannerFieldHelpRegistry;
    definitions?: ScannerFilterDefinition[] | null;
    fallback?: string;
  }
): string => {
  if (!definitionKey) {
    return options?.fallback ?? '';
  }
  const identifier = `profile.filters.${definitionKey}`;
  return getScannerHelpText(identifier, options);
};
