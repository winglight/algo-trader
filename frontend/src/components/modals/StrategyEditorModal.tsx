import { ChangeEvent, FormEvent, useEffect, useMemo, useState } from 'react';
import Modal from './Modal';
import styles from './StrategyEditorModal.module.css';
import type {
  StrategyFileItem,
  StrategyItem,
  StrategyParameterConfig,
  StrategyScheduleWindow,
  StrategyTemplateItem
} from '@features/dashboard/types';
import type { SaveStrategyArgs } from '@store/thunks/strategies';

interface StrategyEditorModalProps {
  open: boolean;
  strategy: StrategyItem | null;
  templates: StrategyTemplateItem[];
  templatesLoading: boolean;
  files: StrategyFileItem[];
  filesLoading: boolean;
  submitting: boolean;
  error?: string | null;
  onRefreshTemplates: () => void;
  onRefreshFiles: () => void;
  onSubmit: (values: SaveStrategyArgs) => void;
  onClose: () => void;
}

interface WindowDraft extends StrategyScheduleWindow {
  id: string;
}

interface ParameterDraft {
  id: string;
  name: string;
  label: string;
  type: string;
  value: string;
  description: string;
  defaultValue?: unknown;
  options?: StrategyParameterConfig['options'];
  min?: number | null;
  max?: number | null;
  step?: number | null;
}

interface FormState {
  name: string;
  symbol: string;
  mode: StrategyItem['mode'];
  templateId: string;
  description: string;
  skipWeekends: boolean;
  windows: WindowDraft[];
  parameters: ParameterDraft[];
  enabled: boolean;
  active: boolean;
  tags: string;
  strategyFile: string;
  fileMode: 'new' | 'existing';
  autoGenerateFile: boolean;
}

const createId = (): string => Math.random().toString(36).slice(2, 10);

const DEFAULT_WINDOW: StrategyScheduleWindow = { start: '00:00', end: '23:59' };
const EMPTY_WINDOW: StrategyScheduleWindow = { start: '', end: '' };

const createWindowDraft = (
  window?: StrategyScheduleWindow | null,
  fallback: StrategyScheduleWindow = EMPTY_WINDOW
): WindowDraft => ({
  id: createId(),
  start: window?.start ?? fallback.start,
  end: window?.end ?? fallback.end
});

const formatParameterValue = (value: unknown): string => {
  if (value === null || value === undefined) {
    return '';
  }
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'boolean') {
    return value ? 'true' : 'false';
  }
  return String(value);
};

const toParameterDraft = (parameter: StrategyParameterConfig): ParameterDraft => {
  const rawValue =
    parameter.value === null || parameter.value === undefined
      ? parameter.defaultValue
      : parameter.value;

  return {
    id: `${parameter.name}-${createId()}`,
    name: parameter.name,
    label: parameter.label ?? '',
    type: parameter.type ?? '',
    value: formatParameterValue(rawValue),
    description: parameter.description ?? '',
    defaultValue: parameter.defaultValue,
    options: parameter.options ?? null,
    min: parameter.min ?? null,
    max: parameter.max ?? null,
    step: parameter.step ?? null
  };
};

const createEmptyParameter = (): ParameterDraft => ({
  id: createId(),
  name: '',
  label: '',
  type: '',
  value: '',
  description: '',
  defaultValue: null,
  options: null,
  min: null,
  max: null,
  step: null
});

const parseParameterValue = (value: string): unknown => {
  const trimmed = value.trim();
  if (!trimmed.length) {
    return null;
  }
  if (trimmed === 'true' || trimmed === 'false') {
    return trimmed === 'true';
  }
  const parsed = Number(trimmed);
  if (!Number.isNaN(parsed)) {
    return parsed;
  }
  return trimmed;
};

const normalizeScheduleWindows = (windows: WindowDraft[]): StrategyScheduleWindow[] => {
  return windows
    .filter((window) => window.start.trim() && window.end.trim())
    .map((window) => ({ start: window.start.trim(), end: window.end.trim() }));
};

const normalizeParameters = (parameters: ParameterDraft[]): StrategyParameterConfig[] => {
  return parameters
    .filter((parameter) => parameter.name.trim())
    .map((parameter) => ({
      name: parameter.name.trim(),
      label: parameter.label.trim() || parameter.name.trim(),
      type: parameter.type.trim() ? parameter.type.trim() : null,
      value: parseParameterValue(parameter.value),
      description: parameter.description.trim() ? parameter.description.trim() : null,
      defaultValue: parameter.defaultValue ?? null,
      options: parameter.options ?? null,
      min: parameter.min ?? null,
      max: parameter.max ?? null,
      step: parameter.step ?? null
    }));
};

const defaultFormState: FormState = {
  name: '',
  symbol: '',
  mode: 'paper',
  templateId: '',
  description: '',
  skipWeekends: true,
  windows: [createWindowDraft(null, DEFAULT_WINDOW)],
  parameters: [],
  enabled: true,
  active: false,
  tags: '',
  strategyFile: '',
  fileMode: 'new',
  autoGenerateFile: true
};

const STRATEGY_FILE_BASE = 'src/strategies';

const DOM_TEMPLATE_ID = 'dom_structure';
const CANDLE_TEMPLATE_ID = 'CandleSubscriptionStrategy';
const ALLOWED_TEMPLATE_IDS = new Set([DOM_TEMPLATE_ID, CANDLE_TEMPLATE_ID]);

const TEMPLATE_ALIAS_MAP: Record<string, string> = {
  [DOM_TEMPLATE_ID]: DOM_TEMPLATE_ID,
  [CANDLE_TEMPLATE_ID]: CANDLE_TEMPLATE_ID,
  DomStructureStrategy: DOM_TEMPLATE_ID,
  DomStrategy: DOM_TEMPLATE_ID,
  DOMSubscriptionStrategy: DOM_TEMPLATE_ID,
  dom_momentum: DOM_TEMPLATE_ID,
  DomMomentumStrategy: DOM_TEMPLATE_ID,
  'src.strategies.templates.DomStructureStrategy': DOM_TEMPLATE_ID,
  'src.strategies.dom_strategy.DomStrategy': DOM_TEMPLATE_ID,
  'src.strategies.templates.DomMomentumStrategy': DOM_TEMPLATE_ID,
  'src.strategies.dom.DOMSubscriptionStrategy': DOM_TEMPLATE_ID,
  dom_subscription_strategy: DOM_TEMPLATE_ID,
  mean_reversion: CANDLE_TEMPLATE_ID,
  MeanReversionStrategy: CANDLE_TEMPLATE_ID,
  mean_reversion_strategy: CANDLE_TEMPLATE_ID,
  'src.strategies.templates.MeanReversionStrategy': CANDLE_TEMPLATE_ID,
  'src.strategies.candle.CandleSubscriptionStrategy': CANDLE_TEMPLATE_ID
};

const normalizeTemplateIdentifier = (value: unknown): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const alias = TEMPLATE_ALIAS_MAP[trimmed];
  if (alias) {
    return alias;
  }
  return ALLOWED_TEMPLATE_IDS.has(trimmed) ? trimmed : null;
};

const FALLBACK_TEMPLATE_OPTIONS: StrategyTemplateItem[] = [
  {
    id: DOM_TEMPLATE_ID,
    name: 'DOM 基础模板',
    description: '结构化 DOM 策略模板，默认参数与 DomStrategy 一致',
    parameters: null
  },
  {
    id: CANDLE_TEMPLATE_ID,
    name: 'K 线基础模板',
    description: '基于 CandleSubscriptionStrategy 的行情订阅策略模板',
    parameters: null
  }
];

const resolveTemplateIdFromMetadata = (
  metadata: StrategyFileItem['metadata'] | null | undefined
): string | null => {
  if (!metadata) {
    return null;
  }
  const candidates = [
    metadata.strategyType,
    metadata.baseClassPath,
    metadata.baseClass,
    metadata.className,
    metadata.qualifiedName
  ];
  for (const candidate of candidates) {
    const identifier = normalizeTemplateIdentifier(candidate);
    if (identifier) {
      return identifier;
    }
  }
  return null;
};

const createWindowDraftsFromMetadata = (
  metadata: StrategyFileItem['metadata'] | null | undefined
): WindowDraft[] => {
  if (!metadata?.schedule) {
    return [createWindowDraft(null, DEFAULT_WINDOW)];
  }
  const windowsSource = metadata.schedule.windows?.length
    ? metadata.schedule.windows
    : [DEFAULT_WINDOW];
  return windowsSource.map((window) => {
    if (!window) {
      return createWindowDraft(null, DEFAULT_WINDOW);
    }
    const start =
      typeof window.start === 'string' ? window.start : window.start != null ? String(window.start) : '';
    const end = typeof window.end === 'string' ? window.end : window.end != null ? String(window.end) : '';
    const normalized: StrategyScheduleWindow = {
      start: start || DEFAULT_WINDOW.start,
      end: end || DEFAULT_WINDOW.end
    };
    return createWindowDraft(normalized, DEFAULT_WINDOW);
  });
};

const applyMetadataToFormState = (
  previous: FormState,
  metadata: StrategyFileItem['metadata'] | null | undefined,
  options: { forceName?: boolean } = {}
): FormState => {
  if (!metadata) {
    return previous;
  }

  const templateId = resolveTemplateIdFromMetadata(metadata);
  const parametersDraft = Array.isArray(metadata.parameters)
    ? metadata.parameters.map((parameter) => toParameterDraft(parameter))
    : metadata.parameters === null
      ? []
      : previous.parameters;
  const windows = createWindowDraftsFromMetadata(metadata);

  const nextState: FormState = {
    ...previous,
    templateId: templateId ?? previous.templateId,
    description: metadata.description ?? previous.description,
    parameters: parametersDraft,
    skipWeekends:
      typeof metadata.schedule?.skipWeekends === 'boolean'
        ? metadata.schedule.skipWeekends
        : previous.skipWeekends,
    windows
  };

  if (metadata.strategyName) {
    const trimmed = metadata.strategyName.trim();
    if (
      options.forceName ||
      !previous.name.trim() ||
      (previous.strategyFile && previous.name === toStrategyNameFromFile(previous.strategyFile))
    ) {
      nextState.name = trimmed;
    }
  }

  if (Array.isArray(metadata.parameters)) {
    const symbolParameter = metadata.parameters.find((parameter) => parameter.name === 'symbol');
    if (symbolParameter && symbolParameter.value !== undefined && symbolParameter.value !== null) {
      const rawValue = symbolParameter.value;
      if (typeof rawValue === 'string') {
        nextState.symbol = rawValue;
      } else if (typeof rawValue === 'number') {
        nextState.symbol = String(rawValue);
      } else if (typeof rawValue === 'boolean') {
        nextState.symbol = rawValue ? 'true' : 'false';
      } else {
        nextState.symbol = String(rawValue);
      }
    }
  }

  return nextState;
};

const toSnakeCase = (value: string): string => {
  const trimmed = value.trim();
  if (!trimmed) {
    return '';
  }
  let result = '';
  let previousIsLower = false;
  for (const char of trimmed.replace(/[\s-]+/g, '_')) {
    if (/^[A-Z]$/.test(char) && previousIsLower) {
      result += '_';
    }
    if (/^[A-Za-z0-9]$/.test(char)) {
      result += char.toLowerCase();
      previousIsLower = /[a-z0-9]/.test(char);
    } else if (char === '_' && !result.endsWith('_')) {
      result += '_';
      previousIsLower = false;
    }
  }
  return result.replace(/^_+|_+$/g, '') || 'strategy';
};

const toFileName = (value: string): string => {
  const stem = toSnakeCase(value);
  return stem ? `${stem}.py` : '';
};

const normalizeExistingFilePath = (filePath: string | null | undefined): string => {
  if (!filePath) {
    return '';
  }
  const trimmed = filePath.trim();
  if (!trimmed) {
    return '';
  }
  if (trimmed.startsWith(`${STRATEGY_FILE_BASE}/`)) {
    return trimmed.slice(STRATEGY_FILE_BASE.length + 1);
  }
  return trimmed;
};

const toStrategyNameFromFile = (filePath: string): string => {
  const fileName = filePath.split(/[\\/]/).pop() ?? filePath;
  const stem = fileName.replace(/\.py$/i, '');
  const tokens = stem.split(/[_-]+/).filter(Boolean);
  if (!tokens.length) {
    return stem;
  }
  return tokens
    .map((token) => token.charAt(0).toUpperCase() + token.slice(1))
    .join('');
};

function StrategyEditorModal({
  open,
  strategy,
  templates,
  templatesLoading,
  files,
  filesLoading,
  submitting,
  error,
  onRefreshTemplates,
  onRefreshFiles,
  onSubmit,
  onClose
}: StrategyEditorModalProps) {
  const [formState, setFormState] = useState<FormState>(defaultFormState);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [metadataAppliedFor, setMetadataAppliedFor] = useState<string | null>(null);

  const availableTemplates = useMemo(() => {
    const map = new Map<string, StrategyTemplateItem>();
    for (const template of FALLBACK_TEMPLATE_OPTIONS) {
      map.set(template.id, { ...template });
    }

    templates.forEach((template) => {
      const identifier =
        normalizeTemplateIdentifier(template?.id) ?? normalizeTemplateIdentifier(template?.name) ?? null;
      if (!identifier) {
        return;
      }
      const existing = map.get(identifier);
      map.set(identifier, {
        id: identifier,
        name: existing?.name ?? template.name ?? identifier,
        description: template.description ?? existing?.description ?? null,
        parameters: template.parameters ?? existing?.parameters ?? null
      });
    });

    files.forEach((file) => {
      const metadata = file.metadata ?? null;
      if (!metadata) {
        return;
      }
      const baseId = resolveTemplateIdFromMetadata(metadata);
      if (!baseId) {
        return;
      }
      const existing = map.get(baseId);
      const name = existing?.name ?? metadata.baseClass?.trim() ?? baseId;
      const parameters = metadata.parameters?.length ? metadata.parameters : existing?.parameters ?? null;
      const description = metadata.description ?? existing?.description ?? null;
      map.set(baseId, {
        id: baseId,
        name,
        description,
        parameters
      });
    });

    return Array.from(map.values());
  }, [files, templates]);

  useEffect(() => {
    if (!open) {
      setFormState(defaultFormState);
      setValidationError(null);
      setMetadataAppliedFor(null);
      return;
    }

    const scheduleWindows = strategy?.schedule?.windows?.length
      ? strategy.schedule.windows.map((window) => createWindowDraft(window, EMPTY_WINDOW))
      : [createWindowDraft(null, DEFAULT_WINDOW)];

    const parameters = strategy?.parameters?.length
      ? strategy.parameters.map((parameter) => toParameterDraft(parameter))
      : [];

    const normalizedExistingFilePath = normalizeExistingFilePath(
      (strategy as { filePath?: string | null } | null)?.filePath ?? null
    );
    const derivedFileMode = normalizedExistingFilePath ? 'existing' : 'new';
    const derivedStrategyFile =
      normalizedExistingFilePath || (strategy?.name ? toFileName(strategy.name) : '');

    setFormState({
      name: strategy?.name ?? '',
      symbol: strategy?.symbol ?? '',
      mode: strategy?.mode ?? 'paper',
      templateId: strategy?.templateId ?? '',
      description: strategy?.description ?? '',
      skipWeekends: strategy?.schedule?.skipWeekends ?? true,
      windows: scheduleWindows,
      parameters,
      enabled: typeof strategy?.enabled === 'boolean' ? strategy.enabled : strategy?.status !== 'stopped',
      active: typeof strategy?.active === 'boolean' ? strategy.active : strategy?.status === 'running',
      tags: strategy?.tags?.join(', ') ?? '',
      strategyFile: derivedStrategyFile,
      fileMode: derivedFileMode,
      autoGenerateFile: !normalizedExistingFilePath
    });
    setValidationError(null);
    setMetadataAppliedFor(null);
  }, [open, strategy]);

  const selectedTemplate = useMemo(
    () => availableTemplates.find((template) => template.id === formState.templateId) ?? null,
    [availableTemplates, formState.templateId]
  );

  useEffect(() => {
    if (!open) {
      return;
    }
    if (formState.templateId || !availableTemplates.length) {
      return;
    }
    setFormState((previous) => {
      if (previous.templateId || !availableTemplates.length) {
        return previous;
      }
      return { ...previous, templateId: availableTemplates[0].id };
    });
  }, [open, availableTemplates, formState.templateId]);

  useEffect(() => {
    if (!open) {
      return;
    }
    if (formState.fileMode !== 'existing') {
      return;
    }
    if (!formState.strategyFile) {
      return;
    }
    if (metadataAppliedFor === formState.strategyFile) {
      return;
    }
    const metadata = files.find((file) => file.path === formState.strategyFile)?.metadata ?? null;
    if (!metadata) {
      return;
    }
    setFormState((previous) => applyMetadataToFormState(previous, metadata));
    setMetadataAppliedFor(formState.strategyFile);
  }, [open, formState.strategyFile, formState.fileMode, files, metadataAppliedFor]);

  const resolvedStrategyFile = useMemo(() => {
    if (formState.fileMode === 'existing') {
      return formState.strategyFile;
    }
    if (formState.strategyFile) {
      return formState.strategyFile;
    }
    return formState.name ? toFileName(formState.name) : '';
  }, [formState.fileMode, formState.strategyFile, formState.name]);

  const strategyFileDisplayPath = resolvedStrategyFile
    ? `${STRATEGY_FILE_BASE}/${resolvedStrategyFile}`
    : `${STRATEGY_FILE_BASE}/...`;

  const handleBasicChange = (field: keyof FormState) => (
    event: ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>
  ) => {
    const target = event.target;
    const value = target.type === 'checkbox'
      ? (target as HTMLInputElement).checked
      : target.value;
    setFormState((previous) => {
      const nextState: FormState = {
        ...previous,
        [field]: value
      };
      if (field === 'name') {
        const nameValue = typeof value === 'string' ? value : String(value ?? '');
        const normalizedName = nameValue ? toStrategyNameFromFile(toFileName(nameValue)) : '';
        nextState.name = normalizedName;
        if (previous.fileMode === 'new' || previous.autoGenerateFile) {
          nextState.strategyFile = normalizedName ? toFileName(normalizedName) : '';
          nextState.autoGenerateFile = true;
        }
      }
      return nextState;
    });
  };

  const handleTemplateChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const templateId = event.target.value;
    setFormState((previous) => {
      const template = availableTemplates.find((item) => item.id === templateId) ?? null;
      const parameters = templateId
        ? template?.parameters?.map((parameter) => toParameterDraft(parameter)) ?? []
        : previous.parameters;
      return {
        ...previous,
        templateId,
        parameters
      };
    });
  };

  const handleFileSelectChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const fileValue = event.target.value;
    if (fileValue === '__new__') {
      setFormState((previous) => ({
        ...previous,
        fileMode: 'new',
        autoGenerateFile: true,
        strategyFile: previous.name ? toFileName(previous.name) : '',
        windows: previous.windows.length ? previous.windows : [createWindowDraft(null, DEFAULT_WINDOW)]
      }));
      setMetadataAppliedFor(null);
      return;
    }
    setFormState((previous) => {
      const matching = files.find((file) => file.path === fileValue);
      const derivedName = matching
        ? toStrategyNameFromFile(matching.path)
        : toStrategyNameFromFile(fileValue);
      let nextState: FormState = {
        ...previous,
        fileMode: 'existing',
        autoGenerateFile: false,
        strategyFile: fileValue,
        name: derivedName
      };
      if (matching?.metadata) {
        nextState = applyMetadataToFormState(nextState, matching.metadata, { forceName: true });
      } else if (!nextState.windows.length) {
        nextState.windows = [createWindowDraft(null, DEFAULT_WINDOW)];
      }
      return nextState;
    });
    setMetadataAppliedFor(fileValue);
  };

  const handleWindowChange = (id: string, field: keyof StrategyScheduleWindow) => (
    event: ChangeEvent<HTMLInputElement>
  ) => {
    const value = event.target.value;
    setFormState((previous) => ({
      ...previous,
      windows: previous.windows.map((window) =>
        window.id === id
          ? {
              ...window,
              [field]: value
            }
          : window
      )
    }));
  };

  const handleAddWindow = () => {
    setFormState((previous) => ({
      ...previous,
      windows: [...previous.windows, createWindowDraft(null, EMPTY_WINDOW)]
    }));
  };

  const handleRemoveWindow = (id: string) => {
    setFormState((previous) => ({
      ...previous,
      windows: previous.windows.filter((window) => window.id !== id)
    }));
  };

  const handleParameterChange = (id: string, field: keyof ParameterDraft) => (
    event: ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>
  ) => {
    const value = event.target.value;
    setFormState((previous) => ({
      ...previous,
      parameters: previous.parameters.map((parameter) =>
        parameter.id === id
          ? {
              ...parameter,
              [field]: value
            }
          : parameter
      )
    }));
  };

  const handleAddParameter = () => {
    setFormState((previous) => ({
      ...previous,
      parameters: [...previous.parameters, createEmptyParameter()]
    }));
  };

  const handleRemoveParameter = (id: string) => {
    setFormState((previous) => ({
      ...previous,
      parameters: previous.parameters.filter((parameter) => parameter.id !== id)
    }));
  };

  const tagsList = useMemo(() => {
    return formState.tags
      .split(',')
      .map((tag) => tag.trim())
      .filter((tag) => tag.length > 0);
  }, [formState.tags]);

  const selectedFileValue = formState.fileMode === 'existing' ? formState.strategyFile : '__new__';

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!formState.name.trim()) {
      setValidationError('请输入策略名称');
      return;
    }
    if (!formState.symbol.trim()) {
      setValidationError('请输入交易合约代码');
      return;
    }
    const windows = normalizeScheduleWindows(formState.windows);
    if (!windows.length) {
      setValidationError('至少需要设置一个交易时段');
      return;
    }

    const parameters = normalizeParameters(formState.parameters);
    const description = formState.description.trim();

    if (!formState.templateId.trim()) {
      setValidationError('请选择一个策略模板');
      return;
    }

    const payload: SaveStrategyArgs = {
      id: strategy?.id,
      name: formState.name.trim(),
      symbol: formState.symbol.trim(),
      mode: formState.mode,
      templateId: formState.templateId || null,
      description: description || undefined,
      skipWeekends: formState.skipWeekends,
      windows,
      parameters,
      enabled: formState.enabled,
      active: formState.active,
      tags: tagsList
    };

    const filePath = resolvedStrategyFile.trim();
    if (filePath) {
      payload.filePath = filePath;
    }

    onSubmit(payload);
  };

  return (
    <Modal
      open={open}
      title={strategy ? '编辑策略' : '新增策略'}
      size="lg"
      onClose={onClose}
    >
      <form className={styles.form} onSubmit={handleSubmit}>
        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>基本信息</h3>
          </div>
          <div className={styles.fieldGrid}>
            <label className={styles.field}>
              <span className={styles.label}>策略名称</span>
              <input
                className={styles.input}
                value={formState.name}
                onChange={handleBasicChange('name')}
                placeholder="例如：趋势策略 A"
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>交易合约</span>
              <input
                className={styles.input}
                value={formState.symbol}
                onChange={handleBasicChange('symbol')}
                placeholder="例如：MNQ"
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>运行模式</span>
              <select className={styles.select} value={formState.mode} onChange={handleBasicChange('mode')}>
                <option value="live">实盘</option>
                <option value="paper">模拟盘</option>
                <option value="backtest">回测</option>
              </select>
            </label>
            <label className={styles.field}>
              <span className={styles.label}>策略模板</span>
              <div className={styles.templateActions}>
                <select
                  className={styles.select}
                  value={formState.templateId}
                  onChange={handleTemplateChange}
                >
                  <option value="">手动配置</option>
                  {availableTemplates.map((template) => (
                    <option key={template.id} value={template.id}>
                      {template.name}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className={styles.refreshButton}
                  onClick={onRefreshTemplates}
                  disabled={templatesLoading}
                >
                  刷新
                </button>
                {templatesLoading ? <span className={styles.templateStatus}>加载模板中...</span> : null}
              </div>
            </label>
            <label className={styles.field}>
              <span className={styles.label}>策略文件</span>
              <div className={styles.templateActions}>
                <select
                  className={styles.select}
                  value={selectedFileValue}
                  onChange={handleFileSelectChange}
                >
                  <option value="__new__">创建新文件</option>
                  {files.map((file) => (
                    <option key={file.path} value={file.path}>
                      {file.path}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className={styles.refreshButton}
                  onClick={onRefreshFiles}
                  disabled={filesLoading}
                >
                  刷新
                </button>
                {filesLoading ? <span className={styles.templateStatus}>加载文件中...</span> : null}
              </div>
              <span className={styles.fileHint}>
                {selectedFileValue === '__new__'
                  ? `将创建文件：${strategyFileDisplayPath}`
                  : `已选择：${strategyFileDisplayPath}`}
              </span>
            </label>
          </div>
          <label className={styles.field}>
            <span className={styles.label}>策略说明</span>
            <textarea
              className={styles.textarea}
              value={formState.description}
              onChange={handleBasicChange('description')}
              placeholder="简要描述策略逻辑与风险提示"
            />
          </label>
          <div className={styles.fieldGrid}>
            <label className={styles.switchGroup}>
              <input
                type="checkbox"
                checked={formState.enabled}
                onChange={handleBasicChange('enabled')}
              />
              <span className={styles.switchLabel}>启用策略</span>
            </label>
            <label className={styles.switchGroup}>
              <input
                type="checkbox"
                checked={formState.active}
                onChange={handleBasicChange('active')}
              />
              <span className={styles.switchLabel}>立即进入运行态</span>
            </label>
            <label className={styles.switchGroup}>
              <input
                type="checkbox"
                checked={formState.skipWeekends}
                onChange={handleBasicChange('skipWeekends')}
              />
              <span className={styles.switchLabel}>周末暂停</span>
            </label>
          </div>
          <label className={styles.field}>
            <span className={styles.label}>标签</span>
            <input
              className={styles.input}
              value={formState.tags}
              onChange={handleBasicChange('tags')}
              placeholder="使用逗号分隔，例如：趋势,短线"
            />
            <span className={styles.tagsHint}>标签用于筛选与统计展示，可留空。</span>
          </label>
        </section>

        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>交易时段</h3>
            <button type="button" className={styles.addButton} onClick={handleAddWindow}>
              新增时段
            </button>
          </div>
          <div className={styles.windowList}>
            {formState.windows.map((window, index) => (
              <div key={window.id} className={styles.windowRow}>
                <label className={styles.field}>
                  <span className={styles.label}>开始时间</span>
                  <input
                    className={styles.input}
                    value={window.start}
                    onChange={handleWindowChange(window.id, 'start')}
                    placeholder="09:30"
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>结束时间</span>
                  <input
                    className={styles.input}
                    value={window.end}
                    onChange={handleWindowChange(window.id, 'end')}
                    placeholder="16:00"
                  />
                </label>
                {formState.windows.length > 1 ? (
                  <button
                    type="button"
                    className={styles.removeButton}
                    onClick={() => handleRemoveWindow(window.id)}
                  >
                    删除
                  </button>
                ) : (
                  <div />
                )}
                {index === 0 ? (
                  <span className={styles.sectionHint}>时间格式支持 HH:mm 或 HH:mm:ss</span>
                ) : null}
              </div>
            ))}
          </div>
        </section>

        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>参数配置</h3>
            <button type="button" className={styles.addButton} onClick={handleAddParameter}>
              新增参数
            </button>
          </div>
          {selectedTemplate && !formState.parameters.length ? (
            <div className={styles.sectionHint}>
              模板 {selectedTemplate.name} 未提供可编辑参数，可根据实际需求新增。
            </div>
          ) : null}
          <div className={styles.parameterList}>
            {formState.parameters.map((parameter) => (
              <div key={parameter.id} className={styles.parameterCard}>
                <div className={styles.parameterHeader}>
                  <div>
                    <p className={styles.parameterTitle}>{parameter.label || parameter.name || '参数'}</p>
                    <p className={styles.parameterMeta}>{parameter.type || '未指定类型'}</p>
                  </div>
                  <button
                    type="button"
                    className={styles.removeButton}
                    onClick={() => handleRemoveParameter(parameter.id)}
                  >
                    移除
                  </button>
                </div>
                <label className={styles.field}>
                  <span className={styles.label}>名称</span>
                  <input
                    className={styles.input}
                    value={parameter.name}
                    onChange={handleParameterChange(parameter.id, 'name')}
                    placeholder="参数标识"
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>显示名称</span>
                  <input
                    className={styles.input}
                    value={parameter.label}
                    onChange={handleParameterChange(parameter.id, 'label')}
                    placeholder="界面展示名称"
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>类型</span>
                  <input
                    className={styles.input}
                    value={parameter.type}
                    onChange={handleParameterChange(parameter.id, 'type')}
                    placeholder="例如：number / string / boolean"
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>取值</span>
                  <input
                    className={styles.input}
                    value={parameter.value}
                    onChange={handleParameterChange(parameter.id, 'value')}
                    placeholder="请输入参数数值"
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>描述</span>
                  <textarea
                    className={styles.textarea}
                    value={parameter.description}
                    onChange={handleParameterChange(parameter.id, 'description')}
                    placeholder="参数用途说明"
                  />
                </label>
              </div>
            ))}
          </div>
        </section>

        {validationError ? <div className={styles.error}>{validationError}</div> : null}
        {error ? <div className={styles.error}>{error}</div> : null}

        <div className={styles.footer}>
          <button type="button" className={`${styles.footerButton} ${styles.cancelButton}`} onClick={onClose}>
            取消
          </button>
          <button
            type="submit"
            className={`${styles.footerButton} ${styles.submitButton}`}
            disabled={submitting}
          >
            {submitting ? '保存中…' : '保存'}
          </button>
        </div>
      </form>
    </Modal>
  );
}

export default StrategyEditorModal;
