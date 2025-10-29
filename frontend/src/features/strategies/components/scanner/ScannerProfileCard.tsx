import { useEffect, useId, useMemo, useState } from 'react';
import clsx from 'clsx';
import type { ScannerFilterDefinition } from '@features/dashboard/types';
import type { ScannerProfileUpdatePayload } from '@services/strategyApi';
import type { ScannerUpdateStatus } from '@store/slices/strategiesSlice';
import {
  ProfileFormState,
  ProfileFilterRow,
  type ProfileStructuredFilterState,
  buildProfilePayload,
  cloneProfileState,
  createRowId,
  normalizeProfileDraft,
  validateProfile,
  type ScannerProfileOptions,
  formatNumber
} from './ScannerSummaryFormUtils';
import panelStyles from '../StrategyDetailPanel.module.css';
import styles from './ScannerSummarySection.module.css';
import { FieldHelp } from '@components/FieldHelp';
import { createScannerFieldHelpRegistry, getScannerHelpText } from './scannerFieldHelp';

interface ScannerProfileCardProps {
  initial: ProfileFormState;
  status: ScannerUpdateStatus;
  error?: string;
  options: ScannerProfileOptions;
  optionsLoading?: boolean;
  optionsError?: string | null;
  definitions: ScannerFilterDefinition[];
  onSave: (payload: ScannerProfileUpdatePayload) => Promise<void>;
}

type ProfileDisplayRow = { key: string; value: string };
type StructuredDisplayRow = { key: string; label: string; value: string };

const parseBooleanLabel = (value: string): string | null => {
  const normalized = value.trim().toLowerCase();
  if (!normalized) {
    return null;
  }
  if (['true', '1', 'yes', 'on'].includes(normalized)) {
    return '是';
  }
  if (['false', '0', 'no', 'off'].includes(normalized)) {
    return '否';
  }
  return null;
};

const resolveStructuredState = (
  state: ProfileFormState,
  definitions: ScannerFilterDefinition[]
): Array<{ definition: ScannerFilterDefinition; state: ProfileStructuredFilterState }> => {
  const entries = new Map<string, ProfileStructuredFilterState>();
  for (const entry of state.structuredFilters) {
    entries.set(entry.key, entry);
  }
  return definitions.map((definition) => ({
    definition,
    state: entries.get(definition.key) ?? { key: definition.key, value: '' }
  }));
};

const formatStructuredDisplayValue = (
  value: string,
  definition: ScannerFilterDefinition
): string => {
  const trimmed = value.trim();
  if (!trimmed) {
    return '—';
  }
  const booleanLabel = parseBooleanLabel(trimmed);
  if (booleanLabel !== null) {
    return booleanLabel;
  }
  const numeric = Number(trimmed);
  const type = (definition.type ?? '').toLowerCase();
  if (
    Number.isFinite(numeric) &&
    ['number', 'float', 'double', 'decimal', 'range', 'slider', 'integer', 'int'].includes(type)
  ) {
    return formatNumber(numeric);
  }
  if (definition.options?.length) {
    const matched = definition.options.find((option) => {
      const optionLabel = option.label?.trim();
      return String(option.value) === trimmed || optionLabel === trimmed;
    });
    if (matched) {
      return matched.label ?? String(matched.value);
    }
  }
  return trimmed;
};

const buildProfileDisplayFromState = (
  state: ProfileFormState,
  definitions: ScannerFilterDefinition[]
) => {
  const numberOfRowsValue = state.numberOfRows.trim();
  const rowsDisplay = numberOfRowsValue ? formatNumber(Number(numberOfRowsValue)) : '—';
  const filters: ProfileDisplayRow[] = [];
  for (const row of state.filters) {
    const key = row.key.trim();
    const value = row.value.trim();
    if (!key || !value) {
      continue;
    }
    filters.push({ key, value });
  }
  const structured: StructuredDisplayRow[] = resolveStructuredState(state, definitions).map(
    ({ definition, state: entry }) => ({
      key: definition.key,
      label: definition.label ?? definition.key,
      value: formatStructuredDisplayValue(entry.value, definition)
    })
  );
  return {
    instrument: state.instrument.trim() || '—',
    location: state.location.trim() || '—',
    scanCode: state.scanCode.trim() || '—',
    numberOfRows: rowsDisplay,
    structured,
    filters
  };
};

const mergeOptionList = (base: readonly string[], candidates: readonly string[]): string[] => {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const value of base) {
    const trimmed = value.trim();
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed);
      result.push(trimmed);
    }
  }
  for (const value of candidates) {
    const trimmed = value.trim();
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed);
      result.push(trimmed);
    }
  }
  return result;
};

const ScannerProfileCard = ({
  initial,
  status,
  error,
  options,
  optionsLoading = false,
  optionsError = null,
  definitions,
  onSave
}: ScannerProfileCardProps) => {
  const [editing, setEditing] = useState(false);
  const [savedState, setSavedState] = useState<ProfileFormState>(() => cloneProfileState(initial));
  const [draft, setDraft] = useState<ProfileFormState>(() => cloneProfileState(initial));
  const [formError, setFormError] = useState<string | null>(null);

  useEffect(() => {
    setSavedState(cloneProfileState(initial));
    if (!editing) {
      setDraft(cloneProfileState(initial));
      setFormError(null);
    }
  }, [initial, editing]);

  const profileSaving = status === 'pending';
  const resolvedDefinitions = useMemo(
    () => definitions.map((definition) => ({ ...definition, key: definition.key.trim() })),
    [definitions]
  );
  const fieldHelpRegistry = useMemo(
    () => createScannerFieldHelpRegistry(resolvedDefinitions),
    [resolvedDefinitions]
  );
  const displayState = useMemo(
    () => buildProfileDisplayFromState(savedState, resolvedDefinitions),
    [savedState, resolvedDefinitions]
  );

  const instrumentOptions = useMemo(
    () => mergeOptionList(options.instruments, [initial.instrument, savedState.instrument, draft.instrument]),
    [options.instruments, initial.instrument, savedState.instrument, draft.instrument]
  );
  const locationOptions = useMemo(
    () => mergeOptionList(options.locations, [initial.location, savedState.location, draft.location]),
    [options.locations, initial.location, savedState.location, draft.location]
  );
  const scanCodeOptions = useMemo(
    () => mergeOptionList(options.scanCodes, [initial.scanCode, savedState.scanCode, draft.scanCode]),
    [options.scanCodes, initial.scanCode, savedState.scanCode, draft.scanCode]
  );
  const allowedOptions = useMemo<ScannerProfileOptions>(
    () => ({ instruments: instrumentOptions, locations: locationOptions, scanCodes: scanCodeOptions }),
    [instrumentOptions, locationOptions, scanCodeOptions]
  );

  const instrumentId = useId();
  const locationId = useId();
  const scanCodeId = useId();
  const numberOfRowsId = useId();
  const filterEditorLabelId = useId();
  const structuredBaseId = useId();
  const structuredFieldIds = useMemo(() => {
    const entries = new Map<string, string>();
    resolvedDefinitions.forEach((definition, index) => {
      entries.set(definition.key, `${structuredBaseId}-${index}`);
    });
    return entries;
  }, [resolvedDefinitions, structuredBaseId]);

  const handleEdit = () => {
    setDraft(cloneProfileState(savedState));
    setFormError(null);
    setEditing(true);
  };

  const handleCancel = () => {
    setDraft(cloneProfileState(savedState));
    setFormError(null);
    setEditing(false);
  };

  const handleSave = async () => {
    const validationMessage = validateProfile(draft, allowedOptions, resolvedDefinitions);
    if (validationMessage) {
      setFormError(validationMessage);
      return;
    }
    setFormError(null);
    try {
      await onSave(buildProfilePayload(draft, allowedOptions, resolvedDefinitions));
      const normalized = normalizeProfileDraft(draft);
      setSavedState(cloneProfileState(normalized));
      setDraft(cloneProfileState(normalized));
      setEditing(false);
    } catch (saveError) {
      setFormError(saveError instanceof Error ? saveError.message : String(saveError));
    }
  };

  const updateFilterRow = (rowId: string, updater: (row: ProfileFilterRow) => ProfileFilterRow) => {
    setDraft((previous) => ({
      ...previous,
      filters: previous.filters.map((row) => (row.id === rowId ? updater(row) : row))
    }));
  };

  const handleRemoveFilter = (rowId: string) => {
    setDraft((previous) => ({
      ...previous,
      filters: previous.filters.filter((row) => row.id !== rowId)
    }));
  };

  const handleAddFilter = () => {
    setDraft((previous) => ({
      ...previous,
      filters: [...previous.filters, { id: createRowId(), key: '', value: '' }]
    }));
  };

  const structuredFilters = useMemo(
    () => resolveStructuredState(draft, resolvedDefinitions),
    [draft, resolvedDefinitions]
  );

  const handleStructuredChange = (key: string, nextValue: string) => {
    setDraft((previous) => ({
      ...previous,
      structuredFilters: previous.structuredFilters.some((entry) => entry.key === key)
        ? previous.structuredFilters.map((entry) =>
            entry.key === key ? { ...entry, value: nextValue } : entry
          )
        : [...previous.structuredFilters, { key, value: nextValue }]
    }));
  };

  const renderStructuredInput = (
    definition: ScannerFilterDefinition,
    state: ProfileStructuredFilterState
  ) => {
    const label = definition.label ?? definition.key;
    const normalizedType = (definition.type ?? '').toLowerCase();
    const placeholder = definition.placeholder ?? '';
    const description = definition.description ?? '';
    const fieldId = structuredFieldIds.get(definition.key) ?? `${structuredBaseId}-${definition.key}`;
    const helpText = getScannerHelpText(`profile.filters.${definition.key}`, {
      registry: fieldHelpRegistry,
      fallback: description
    });
    if (['boolean', 'bool'].includes(normalizedType)) {
      const checked = parseBooleanLabel(state.value) === '是';
      return (
        <div key={definition.key} className={styles.formFieldFull}>
          <FieldHelp
            className={styles.fieldLabel}
            label={label}
            description={helpText}
            htmlFor={fieldId}
          />
          <div className={styles.structuredToggle}>
            <input
              id={fieldId}
              type="checkbox"
              checked={checked}
              onChange={(event) =>
                handleStructuredChange(definition.key, event.target.checked ? 'true' : 'false')
              }
              disabled={profileSaving}
            />
            <span>{checked ? '开启' : '关闭'}</span>
          </div>
          {description ? <div className={styles.fieldDescription}>{description}</div> : null}
        </div>
      );
    }
    if (['range', 'slider'].includes(normalizedType)) {
      const numericValue = Number(state.value.trim());
      const resolvedValue = Number.isFinite(numericValue)
        ? numericValue
        : definition.min ?? definition.max ?? 0;
      const displayValue = Number.isFinite(numericValue)
        ? formatNumber(numericValue)
        : '—';
      const step = definition.step ?? 1;
      return (
        <div key={definition.key} className={styles.formFieldFull}>
          <FieldHelp
            className={styles.fieldLabel}
            label={label}
            description={helpText}
            htmlFor={fieldId}
          />
          <div className={styles.rangeField}>
            <input
              id={fieldId}
              type="range"
              className={styles.rangeInput}
              min={definition.min ?? undefined}
              max={definition.max ?? undefined}
              step={step}
              value={resolvedValue}
              onChange={(event) => handleStructuredChange(definition.key, event.target.value)}
              disabled={profileSaving}
            />
            <span className={styles.rangeValue}>{displayValue}</span>
          </div>
          {description ? <div className={styles.fieldDescription}>{description}</div> : null}
        </div>
      );
    }
    if (['number', 'float', 'double', 'decimal', 'integer', 'int'].includes(normalizedType)) {
      const step = definition.step ?? (['integer', 'int'].includes(normalizedType) ? 1 : undefined);
      return (
        <div key={definition.key} className={styles.formFieldFull}>
          <FieldHelp
            className={styles.fieldLabel}
            label={label}
            description={helpText}
            htmlFor={fieldId}
          />
          <input
            id={fieldId}
            className={styles.fieldInput}
            type="number"
            value={state.value}
            min={definition.min ?? undefined}
            max={definition.max ?? undefined}
            step={step}
            onChange={(event) => handleStructuredChange(definition.key, event.target.value)}
            disabled={profileSaving}
            placeholder={placeholder}
          />
          {description ? <div className={styles.fieldDescription}>{description}</div> : null}
        </div>
      );
    }
    if (definition.options?.length) {
      return (
        <div key={definition.key} className={styles.formFieldFull}>
          <FieldHelp
            className={styles.fieldLabel}
            label={label}
            description={helpText}
            htmlFor={fieldId}
          />
          <select
            id={fieldId}
            className={styles.fieldInput}
            value={state.value}
            onChange={(event) => handleStructuredChange(definition.key, event.target.value)}
            disabled={profileSaving}
          >
            <option value="">请选择 {label}</option>
            {definition.options.map((option) => (
              <option key={`${definition.key}-${String(option.value)}`} value={String(option.value)}>
                {option.label ?? String(option.value)}
              </option>
            ))}
          </select>
          {description ? <div className={styles.fieldDescription}>{description}</div> : null}
        </div>
      );
    }
    return (
      <div key={definition.key} className={styles.formFieldFull}>
        <FieldHelp
          className={styles.fieldLabel}
          label={label}
          description={helpText}
          htmlFor={fieldId}
        />
        <input
          id={fieldId}
          className={styles.fieldInput}
          value={state.value}
          onChange={(event) => handleStructuredChange(definition.key, event.target.value)}
          disabled={profileSaving}
          placeholder={placeholder || `输入 ${label}`}
        />
        {description ? <div className={styles.fieldDescription}>{description}</div> : null}
      </div>
    );
  };

  return (
    <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
      <div className={styles.cardHeader}>
        <div className={panelStyles.sectionHeader}>IB 订阅参数</div>
        <div className={styles.actionGroup}>
          {editing ? (
            <>
              <button
                type="button"
                className={clsx(styles.actionButton, styles.primaryAction)}
                onClick={handleSave}
                disabled={profileSaving}
              >
                {profileSaving ? '保存中…' : '保存'}
              </button>
              <button
                type="button"
                className={clsx(styles.actionButton, styles.secondaryAction)}
                onClick={handleCancel}
                disabled={profileSaving}
              >
                取消
              </button>
            </>
          ) : (
            <button
              type="button"
              className={clsx(styles.actionButton, styles.secondaryAction)}
              onClick={handleEdit}
              disabled={profileSaving}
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
      {!formError && optionsError ? (
        <div className={styles.statusError} role="alert">
          {optionsError}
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
              label="Instrument"
              description={getScannerHelpText('profile.instrument', { registry: fieldHelpRegistry })}
              htmlFor={instrumentId}
            />
            <select
              id={instrumentId}
              className={styles.fieldInput}
              value={draft.instrument}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, instrument: event.target.value }))
              }
              disabled={profileSaving || optionsLoading}
            >
              <option value="">请选择 Instrument</option>
              {instrumentOptions.map((option) => (
                <option key={option} value={option}>
                  {option}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.formField}>
            <FieldHelp
              className={styles.fieldLabel}
              label="Location"
              description={getScannerHelpText('profile.location', { registry: fieldHelpRegistry })}
              htmlFor={locationId}
            />
            <select
              id={locationId}
              className={styles.fieldInput}
              value={draft.location}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, location: event.target.value }))
              }
              disabled={profileSaving || optionsLoading}
            >
              <option value="">请选择 Location</option>
              {locationOptions.map((option) => (
                <option key={option} value={option}>
                  {option}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.formField}>
            <FieldHelp
              className={styles.fieldLabel}
              label="Scan Code"
              description={getScannerHelpText('profile.scanCode', { registry: fieldHelpRegistry })}
              htmlFor={scanCodeId}
            />
            <select
              id={scanCodeId}
              className={styles.fieldInput}
              value={draft.scanCode}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, scanCode: event.target.value }))
              }
              disabled={profileSaving || optionsLoading}
            >
              <option value="">请选择 Scan Code</option>
              {scanCodeOptions.map((option) => (
                <option key={option} value={option}>
                  {option}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.formField}>
            <FieldHelp
              className={styles.fieldLabel}
              label="Number of Rows"
              description={getScannerHelpText('profile.numberOfRows', { registry: fieldHelpRegistry })}
              htmlFor={numberOfRowsId}
            />
            <input
              id={numberOfRowsId}
              className={styles.fieldInput}
              type="number"
              min={1}
              value={draft.numberOfRows}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, numberOfRows: event.target.value }))
              }
              disabled={profileSaving}
            />
          </div>
          {structuredFilters.map(({ definition, state }) =>
            renderStructuredInput(definition, state)
          )}
          <div className={styles.formFieldFull}>
            <FieldHelp
              id={filterEditorLabelId}
              className={styles.fieldLabel}
              label="过滤条件"
              description={getScannerHelpText('profile.filters', { registry: fieldHelpRegistry })}
            />
            <div
              className={styles.filterEditor}
              role="group"
              aria-labelledby={filterEditorLabelId}
            >
              {draft.filters.map((row) => (
                <div key={row.id} className={styles.filterEditorRow}>
                  <input
                    className={styles.fieldInput}
                    value={row.key}
                    onChange={(event) =>
                      updateFilterRow(row.id, (current) => ({ ...current, key: event.target.value }))
                    }
                    disabled={profileSaving}
                    placeholder="键"
                  />
                  <input
                    className={styles.fieldInput}
                    value={row.value}
                    onChange={(event) =>
                      updateFilterRow(row.id, (current) => ({ ...current, value: event.target.value }))
                    }
                    disabled={profileSaving}
                    placeholder="值"
                  />
                  <button
                    type="button"
                    className={styles.removeRowButton}
                    onClick={() => handleRemoveFilter(row.id)}
                    disabled={profileSaving}
                  >
                    删除
                  </button>
                </div>
              ))}
              <button
                type="button"
                className={styles.addRowButton}
                onClick={handleAddFilter}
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
              <dd>{displayState.instrument}</dd>
            </div>
            <div>
              <dt>Location</dt>
              <dd>{displayState.location}</dd>
            </div>
            <div>
              <dt>Scan Code</dt>
              <dd>{displayState.scanCode}</dd>
            </div>
            <div>
              <dt>Number of Rows</dt>
              <dd>{displayState.numberOfRows}</dd>
            </div>
            {displayState.structured.map((entry) => (
              <div key={entry.key}>
                <dt>{entry.label}</dt>
                <dd>{entry.value}</dd>
              </div>
            ))}
          </dl>
          {displayState.filters.length ? (
            <div className={styles.filterGrid}>
              {displayState.filters.map((entry) => (
                <div key={entry.key} className={styles.filterItem}>
                  <span className={styles.filterKey}>{entry.key}</span>
                  <span className={styles.filterValue}>{entry.value}</span>
                </div>
              ))}
            </div>
          ) : (
            <div className={styles.emptyHint}>未配置额外过滤条件。</div>
          )}
        </>
      )}
    </section>
  );
};

export default ScannerProfileCard;
