import { ChangeEvent, FormEvent, useEffect, useMemo, useState } from 'react';
import { useTranslation } from '@i18n';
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
    label: typeof parameter.label === 'string' ? parameter.label : '',
    type: typeof parameter.type === 'string' ? parameter.type : '',
    value: formatParameterValue(rawValue),
    description: typeof parameter.description === 'string' ? parameter.description : '',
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
      label:
        typeof parameter.label === 'string' && parameter.label.trim()
          ? parameter.label.trim()
          : parameter.name.trim(),
      type:
        typeof parameter.type === 'string' && parameter.type.trim()
          ? parameter.type.trim()
          : null,
      value: parseParameterValue(parameter.value),
      description:
        typeof parameter.description === 'string' && parameter.description.trim()
          ? parameter.description.trim()
          : null,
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

const normalizeTemplateIdentifier = (
  value: unknown,
  options: { transform?: boolean } = {}
): string | null => {
  const { transform = true } = options;

  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  if (!transform || /^[A-Za-z0-9_]+$/.test(trimmed)) {
    return trimmed;
  }
  const segments = trimmed.split('.');
  const lastSegment = segments[segments.length - 1] || trimmed;
  const withoutSuffix = lastSegment.replace(/Strategy$/i, '');
  const snakeCase = toSnakeCase(withoutSuffix || lastSegment);
  return snakeCase || trimmed;
};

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
  const { t } = useTranslation();
  const [formState, setFormState] = useState<FormState>(defaultFormState);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [metadataAppliedFor, setMetadataAppliedFor] = useState<string | null>(null);

  const availableTemplates = useMemo(() => {
    const merged: StrategyTemplateItem[] = [];

    templates.forEach((template) => {
      const identifier = normalizeTemplateIdentifier(template?.id, { transform: false });
      if (!identifier) {
        return;
      }
      const name = template.name?.trim() || identifier;
      merged.push({
        id: identifier,
        name,
        description: template.description ?? null,
        parameters: template.parameters ?? null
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
      const existingIndex = merged.findIndex((template) => template.id === baseId);
      const existing = existingIndex >= 0 ? merged[existingIndex] : null;
      const name = metadata.strategyName?.trim() || metadata.baseClass?.trim() || existing?.name || baseId;
      const parameters = metadata.parameters?.length ? metadata.parameters : existing?.parameters ?? null;
      const description = metadata.description ?? existing?.description ?? null;
      const nextTemplate: StrategyTemplateItem = {
        id: baseId,
        name,
        description,
        parameters
      };

      if (existingIndex >= 0) {
        merged[existingIndex] = nextTemplate;
      } else {
        merged.push(nextTemplate);
      }
    });

    return merged.sort((a, b) => (a.name || a.id).localeCompare(b.name || b.id));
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
      title={strategy ? t('modals.strategy_editor.title_edit') : t('modals.strategy_editor.title_new')}
      size="lg"
      onClose={onClose}
    >
      <form className={styles.form} onSubmit={handleSubmit}>
        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>{t('modals.strategy_editor.sections.basic.title')}</h3>
          </div>
          <div className={styles.fieldGrid}>
            <label className={styles.field}>
              <span className={styles.label}>{t('modals.strategy_editor.fields.name.label')}</span>
              <input
                className={styles.input}
                value={formState.name}
                onChange={handleBasicChange('name')}
                placeholder={t('modals.strategy_editor.fields.name.placeholder')}
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>{t('modals.strategy_editor.fields.symbol.label')}</span>
              <input
                className={styles.input}
                value={formState.symbol}
                onChange={handleBasicChange('symbol')}
                placeholder={t('modals.strategy_editor.fields.symbol.placeholder')}
              />
            </label>
            <label className={styles.field}>
              <span className={styles.label}>{t('modals.strategy_editor.fields.mode.label')}</span>
              <select className={styles.select} value={formState.mode} onChange={handleBasicChange('mode')}>
                <option value="live">{t('modals.strategy_editor.mode.live')}</option>
                <option value="paper">{t('modals.strategy_editor.mode.paper')}</option>
                <option value="backtest">{t('modals.strategy_editor.mode.backtest')}</option>
              </select>
            </label>
            <label className={styles.field}>
              <span className={styles.label}>{t('modals.strategy_editor.fields.template.label')}</span>
              <div className={styles.templateActions}>
                <select
                  className={styles.select}
                  value={formState.templateId}
                  onChange={handleTemplateChange}
                >
                  <option value="">{t('modals.strategy_editor.template.manual')}</option>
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
                  {t('modals.strategy_editor.actions.refresh')}
                </button>
                {templatesLoading ? <span className={styles.templateStatus}>{t('modals.strategy_editor.status.loading_templates')}</span> : null}
              </div>
            </label>
            <label className={styles.field}>
              <span className={styles.label}>{t('modals.strategy_editor.fields.file.label')}</span>
              <div className={styles.templateActions}>
                <select
                  className={styles.select}
                  value={selectedFileValue}
                  onChange={handleFileSelectChange}
                >
                  <option value="__new__">{t('modals.strategy_editor.file.create_new')}</option>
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
                  {t('modals.strategy_editor.actions.refresh')}
                </button>
                {filesLoading ? <span className={styles.templateStatus}>{t('modals.strategy_editor.status.loading_files')}</span> : null}
              </div>
              <span className={styles.fileHint}>
                {selectedFileValue === '__new__'
                  ? t('modals.strategy_editor.file_hint.new', { path: strategyFileDisplayPath })
                  : t('modals.strategy_editor.file_hint.selected', { path: strategyFileDisplayPath })}
              </span>
            </label>
          </div>
          <label className={styles.field}>
            <span className={styles.label}>{t('modals.strategy_editor.fields.description.label')}</span>
            <textarea
              className={styles.textarea}
              value={formState.description}
              onChange={handleBasicChange('description')}
              placeholder={t('modals.strategy_editor.fields.description.placeholder')}
            />
          </label>
          <div className={styles.fieldGrid}>
            <label className={styles.switchGroup}>
              <input
                type="checkbox"
                checked={formState.enabled}
                onChange={handleBasicChange('enabled')}
              />
              <span className={styles.switchLabel}>{t('modals.strategy_editor.switches.enabled')}</span>
            </label>
            <label className={styles.switchGroup}>
              <input
                type="checkbox"
                checked={formState.active}
                onChange={handleBasicChange('active')}
              />
              <span className={styles.switchLabel}>{t('modals.strategy_editor.switches.active')}</span>
            </label>
            <label className={styles.switchGroup}>
              <input
                type="checkbox"
                checked={formState.skipWeekends}
                onChange={handleBasicChange('skipWeekends')}
              />
              <span className={styles.switchLabel}>{t('modals.strategy_editor.switches.skip_weekends')}</span>
            </label>
          </div>
          <label className={styles.field}>
            <span className={styles.label}>{t('modals.strategy_editor.fields.tags.label')}</span>
            <input
              className={styles.input}
              value={formState.tags}
              onChange={handleBasicChange('tags')}
              placeholder={t('modals.strategy_editor.fields.tags.placeholder')}
            />
            <span className={styles.tagsHint}>{t('modals.strategy_editor.fields.tags.hint')}</span>
          </label>
        </section>

        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>{t('modals.strategy_editor.sections.windows.title')}</h3>
            <button type="button" className={styles.addButton} onClick={handleAddWindow}>
              {t('modals.strategy_editor.actions.add_window')}
            </button>
          </div>
          <div className={styles.windowList}>
            {formState.windows.map((window, index) => (
              <div key={window.id} className={styles.windowRow}>
                <label className={styles.field}>
                  <span className={styles.label}>{t('modals.strategy_editor.fields.window_start.label')}</span>
                  <input
                    className={styles.input}
                    value={window.start}
                    onChange={handleWindowChange(window.id, 'start')}
                    placeholder={t('modals.strategy_editor.fields.window_start.placeholder')}
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>{t('modals.strategy_editor.fields.window_end.label')}</span>
                  <input
                    className={styles.input}
                    value={window.end}
                    onChange={handleWindowChange(window.id, 'end')}
                    placeholder={t('modals.strategy_editor.fields.window_end.placeholder')}
                  />
                </label>
                {formState.windows.length > 1 ? (
                  <button
                    type="button"
                    className={styles.removeButton}
                    onClick={() => handleRemoveWindow(window.id)}
                  >
                    {t('modals.strategy_editor.actions.remove')}
                  </button>
                ) : (
                  <div />
                )}
                {index === 0 ? (
                  <span className={styles.sectionHint}>{t('modals.strategy_editor.sections.windows.format_hint')}</span>
                ) : null}
              </div>
            ))}
          </div>
        </section>

        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <h3 className={styles.sectionTitle}>{t('modals.strategy_editor.sections.parameters.title')}</h3>
            <button type="button" className={styles.addButton} onClick={handleAddParameter}>
              {t('modals.strategy_editor.actions.add_parameter')}
            </button>
          </div>
          {selectedTemplate && !formState.parameters.length ? (
            <div className={styles.sectionHint}>
              {t('modals.strategy_editor.parameters.template_empty_hint', { name: selectedTemplate.name })}
            </div>
          ) : null}
          <div className={styles.parameterList}>
            {formState.parameters.map((parameter) => (
              <div key={parameter.id} className={styles.parameterCard}>
                <div className={styles.parameterHeader}>
                  <div>
                    <p className={styles.parameterTitle}>{parameter.label || parameter.name || t('modals.strategy_editor.parameters.default_label')}</p>
                    <p className={styles.parameterMeta}>{parameter.type || t('modals.strategy_editor.parameters.type_unset')}</p>
                  </div>
                  <button
                    type="button"
                    className={styles.removeButton}
                    onClick={() => handleRemoveParameter(parameter.id)}
                  >
                    {t('modals.strategy_editor.actions.remove')}
                  </button>
                </div>
                <label className={styles.field}>
                  <span className={styles.label}>{t('modals.strategy_editor.fields.param_name.label')}</span>
                  <input
                    className={styles.input}
                    value={parameter.name}
                    onChange={handleParameterChange(parameter.id, 'name')}
                    placeholder={t('modals.strategy_editor.fields.param_name.placeholder')}
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>{t('modals.strategy_editor.fields.param_label.label')}</span>
                  <input
                    className={styles.input}
                    value={parameter.label}
                    onChange={handleParameterChange(parameter.id, 'label')}
                    placeholder={t('modals.strategy_editor.fields.param_label.placeholder')}
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>{t('modals.strategy_editor.fields.param_type.label')}</span>
                  <input
                    className={styles.input}
                    value={parameter.type}
                    onChange={handleParameterChange(parameter.id, 'type')}
                    placeholder={t('modals.strategy_editor.fields.param_type.placeholder')}
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>{t('modals.strategy_editor.fields.param_value.label')}</span>
                  <input
                    className={styles.input}
                    value={parameter.value}
                    onChange={handleParameterChange(parameter.id, 'value')}
                    placeholder={t('modals.strategy_editor.fields.param_value.placeholder')}
                  />
                </label>
                <label className={styles.field}>
                  <span className={styles.label}>{t('modals.strategy_editor.fields.param_desc.label')}</span>
                  <textarea
                    className={styles.textarea}
                    value={parameter.description}
                    onChange={handleParameterChange(parameter.id, 'description')}
                    placeholder={t('modals.strategy_editor.fields.param_desc.placeholder')}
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
            {t('modals.common.cancel')}
          </button>
          <button
            type="submit"
            className={`${styles.footerButton} ${styles.submitButton}`}
            disabled={submitting}
          >
            {submitting ? t('modals.strategy_editor.actions.saving') : t('modals.strategy_editor.actions.save')}
          </button>
        </div>
      </form>
    </Modal>
  );
}

export default StrategyEditorModal;
