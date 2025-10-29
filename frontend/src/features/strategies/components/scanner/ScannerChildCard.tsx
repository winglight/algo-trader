import { useEffect, useId, useMemo, useState, type ChangeEvent } from 'react';
import clsx from 'clsx';
import type { ScannerChildConfigUpdatePayload } from '@services/strategyApi';
import type { ScannerUpdateStatus } from '@store/slices/strategiesSlice';
import {
  ChildFormState,
  ChildParameterRow,
  buildChildParametersFromTemplate,
  buildChildPayload,
  cloneChildState,
  createRowId,
  normalizeChildDraft,
  validateChild,
  formatNumber
} from './ScannerSummaryFormUtils';
import panelStyles from '../StrategyDetailPanel.module.css';
import styles from './ScannerSummarySection.module.css';
import type { StrategyTemplateItem } from '@features/dashboard/types';
import { FieldHelp } from '@components/FieldHelp';
import { getScannerHelpText } from './scannerFieldHelp';

interface ScannerChildCardProps {
  initial: ChildFormState;
  status: ScannerUpdateStatus;
  error?: string;
  onSave: (payload: ScannerChildConfigUpdatePayload) => Promise<void>;
  templates: StrategyTemplateItem[];
}

type ChildDisplayRow = { key: string; value: string };

const buildChildDisplayFromState = (
  state: ChildFormState,
  templateMap: Map<string, StrategyTemplateItem>
) => {
  const parameters: ChildDisplayRow[] = [];
  for (const row of state.parameters) {
    const key = row.key.trim();
    const value = row.value.trim();
    if (!key || !value) {
      continue;
    }
    parameters.push({ key, value });
  }
  const identifier = state.childStrategyType.trim();
  const template = identifier ? templateMap.get(identifier) ?? null : null;
  const templateLabel =
    template?.name?.trim() || template?.description?.trim() || identifier || '—';
  return {
    childStrategyType: templateLabel || '—',
    maxChildren: state.maxChildren.trim() ? formatNumber(Number(state.maxChildren.trim())) : '—',
    selectionLimit: state.maxChildren.trim()
      ? formatNumber(Number(state.maxChildren.trim()))
      : '—',
    parameters
  };
};

const isCustomTemplate = (template: StrategyTemplateItem): boolean => {
  const identifier = template.id.trim().toLowerCase();
  if (!identifier) {
    return false;
  }
  if (identifier.startsWith('custom') || identifier.includes(':custom')) {
    return true;
  }
  const label = template.name?.trim().toLowerCase() ?? '';
  return label.includes('自定义') || label.includes('custom');
};

const ScannerChildCard = ({ initial, status, error, onSave, templates }: ScannerChildCardProps) => {
  const [editing, setEditing] = useState(false);
  const [savedState, setSavedState] = useState<ChildFormState>(() => cloneChildState(initial));
  const [draft, setDraft] = useState<ChildFormState>(() => cloneChildState(initial));
  const [formError, setFormError] = useState<string | null>(null);

  useEffect(() => {
    setSavedState(cloneChildState(initial));
    if (!editing) {
      setDraft(cloneChildState(initial));
      setFormError(null);
    }
  }, [initial, editing]);

  const selectableTemplates = useMemo(() => {
    return templates
      .filter((template) => {
        const identifier = template.id.trim();
        if (!identifier) {
          return false;
        }
        const lowered = identifier.toLowerCase();
        if (lowered.startsWith('scanner_')) {
          return false;
        }
        return !isCustomTemplate(template);
      })
      .map((template) => {
        const identifier = template.id.trim();
        return {
          id: identifier,
          label: template.name?.trim() || identifier
        };
      })
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [templates]);

  const templateMap = useMemo(() => {
    const map = new Map<string, StrategyTemplateItem>();
    templates.forEach((template) => {
      const identifier = template.id.trim();
      if (identifier) {
        map.set(identifier, template);
      }
    });
    return map;
  }, [templates]);

  const childSaving = status === 'pending';
  const displayState = useMemo(
    () => buildChildDisplayFromState(savedState, templateMap),
    [savedState, templateMap]
  );

  const draftSelectionLimit = useMemo(() => {
    const trimmed = draft.maxChildren.trim();
    if (!trimmed) {
      return '—';
    }
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? formatNumber(parsed) : trimmed;
  }, [draft.maxChildren]);

  const optionEntries = useMemo(() => {
    const identifier = draft.childStrategyType.trim();
    if (!identifier) {
      return selectableTemplates;
    }
    if (selectableTemplates.some((entry) => entry.id === identifier)) {
      return selectableTemplates;
    }
    const fallbackLabel = templateMap.get(identifier)?.name?.trim() || identifier;
    return [{ id: identifier, label: fallbackLabel }, ...selectableTemplates];
  }, [draft.childStrategyType, selectableTemplates, templateMap]);

  const handleEdit = () => {
    setDraft(cloneChildState(savedState));
    setFormError(null);
    setEditing(true);
  };

  const handleCancel = () => {
    setDraft(cloneChildState(savedState));
    setFormError(null);
    setEditing(false);
  };

  const handleSave = async () => {
    const validationMessage = validateChild(draft);
    if (validationMessage) {
      setFormError(validationMessage);
      return;
    }
    setFormError(null);
    try {
      await onSave(buildChildPayload(draft));
      const normalized = normalizeChildDraft(draft);
      setSavedState(cloneChildState(normalized));
      setDraft(cloneChildState(normalized));
      setEditing(false);
    } catch (saveError) {
      setFormError(saveError instanceof Error ? saveError.message : String(saveError));
    }
  };

  const updateParameter = (rowId: string, updater: (row: ChildParameterRow) => ChildParameterRow) => {
    setDraft((previous) => ({
      ...previous,
      parameters: previous.parameters.map((row) => (row.id === rowId ? updater(row) : row))
    }));
  };

  const handleRemoveParameter = (rowId: string) => {
    setDraft((previous) => ({
      ...previous,
      parameters: previous.parameters.filter((row) => row.id !== rowId)
    }));
  };

  const handleAddParameter = () => {
    setDraft((previous) => ({
      ...previous,
      parameters: [...previous.parameters, { id: createRowId(), key: '', value: '' }]
    }));
  };

  const handleTemplateChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const nextValue = event.target.value;
    setDraft((previous) => {
      if (previous.childStrategyType === nextValue) {
        return previous;
      }
      const nextTemplate = nextValue ? templateMap.get(nextValue) ?? null : null;
      const templateParameters = buildChildParametersFromTemplate(nextTemplate);
      return {
        ...previous,
        childStrategyType: nextValue,
        parameters: templateParameters.length ? templateParameters : []
      };
    });
    setFormError(null);
  };

  const childStrategyId = useId();
  const maxChildrenId = useId();
  const selectionLimitLabelId = useId();
  const parameterLabelId = useId();

  return (
    <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
      <div className={styles.cardHeader}>
        <div className={panelStyles.sectionHeader}>子策略</div>
        <div className={styles.actionGroup}>
          {editing ? (
            <>
              <button
                type="button"
                className={clsx(styles.actionButton, styles.primaryAction)}
                onClick={handleSave}
                disabled={childSaving}
              >
                {childSaving ? '保存中…' : '保存'}
              </button>
              <button
                type="button"
                className={clsx(styles.actionButton, styles.secondaryAction)}
                onClick={handleCancel}
                disabled={childSaving}
              >
                取消
              </button>
            </>
          ) : (
            <button
              type="button"
              className={clsx(styles.actionButton, styles.secondaryAction)}
              onClick={handleEdit}
              disabled={childSaving}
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
              label="子策略"
              description={getScannerHelpText('child.childStrategyType')}
              htmlFor={childStrategyId}
            />
            <select
              id={childStrategyId}
              className={styles.fieldInput}
              value={draft.childStrategyType}
              onChange={handleTemplateChange}
              disabled={childSaving}
            >
              <option value="">请选择子策略</option>
              {optionEntries.map((entry) => (
                <option key={entry.id} value={entry.id}>
                  {entry.label}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.formField}>
            <FieldHelp
              className={styles.fieldLabel}
              label="最大子策略数"
              description={getScannerHelpText('child.maxChildren')}
              htmlFor={maxChildrenId}
            />
            <input
              id={maxChildrenId}
              className={styles.fieldInput}
              type="number"
              min={1}
              value={draft.maxChildren}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, maxChildren: event.target.value }))
              }
              disabled={childSaving}
            />
          </div>
          <div className={clsx(styles.formField, styles.formFieldStatic)}>
            <FieldHelp
              id={selectionLimitLabelId}
              className={styles.fieldLabel}
              label="选择阈值"
              description={getScannerHelpText('child.selectionLimit')}
            />
            <span
              className={styles.fieldStaticValue}
              data-testid="child-selection-limit-display"
              aria-labelledby={selectionLimitLabelId}
            >
              {draftSelectionLimit}
            </span>
          </div>
          <div className={styles.formFieldFull}>
            <FieldHelp
              id={parameterLabelId}
              className={styles.fieldLabel}
              label="参数配置"
              description={getScannerHelpText('child.parameters')}
            />
            <div
              className={styles.filterEditor}
              role="group"
              aria-labelledby={parameterLabelId}
            >
              {draft.parameters.map((row) => (
                <div key={row.id} className={styles.filterEditorRow}>
                  <input
                    className={styles.fieldInput}
                    value={row.key}
                    onChange={(event) =>
                      updateParameter(row.id, (current) => ({ ...current, key: event.target.value }))
                    }
                    disabled={childSaving}
                    placeholder="参数名"
                  />
                  <input
                    className={styles.fieldInput}
                    value={row.value}
                    onChange={(event) =>
                      updateParameter(row.id, (current) => ({ ...current, value: event.target.value }))
                    }
                    disabled={childSaving}
                    placeholder="参数值"
                  />
                  <button
                    type="button"
                    className={styles.removeRowButton}
                    onClick={() => handleRemoveParameter(row.id)}
                    disabled={childSaving}
                  >
                    删除
                  </button>
                </div>
              ))}
              <button
                type="button"
                className={styles.addRowButton}
                onClick={handleAddParameter}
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
              <dd>{displayState.childStrategyType}</dd>
            </div>
            <div>
              <dt>最大子策略数</dt>
              <dd>{displayState.maxChildren}</dd>
            </div>
            <div>
              <dt>选择阈值</dt>
              <dd>{displayState.selectionLimit}</dd>
            </div>
          </dl>
          {displayState.parameters.length ? (
            <div className={styles.childParameterGrid}>
              {displayState.parameters.map((entry) => (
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
  );
};

export default ScannerChildCard;
