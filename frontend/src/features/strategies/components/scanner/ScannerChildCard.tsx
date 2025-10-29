import { useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import type { ScannerChildConfigUpdatePayload } from '@services/strategyApi';
import type { ScannerUpdateStatus } from '@store/slices/strategiesSlice';
import {
  ChildFormState,
  ChildParameterRow,
  buildChildPayload,
  cloneChildState,
  createRowId,
  normalizeChildDraft,
  validateChild,
  formatNumber
} from './ScannerSummaryFormUtils';
import panelStyles from '../StrategyDetailPanel.module.css';
import styles from './ScannerSummarySection.module.css';

interface ScannerChildCardProps {
  initial: ChildFormState;
  status: ScannerUpdateStatus;
  error?: string;
  onSave: (payload: ScannerChildConfigUpdatePayload) => Promise<void>;
}

type ChildDisplayRow = { key: string; value: string };

const buildChildDisplayFromState = (state: ChildFormState) => {
  const parameters: ChildDisplayRow[] = [];
  for (const row of state.parameters) {
    const key = row.key.trim();
    const value = row.value.trim();
    if (!key || !value) {
      continue;
    }
    parameters.push({ key, value });
  }
  return {
    childStrategyType: state.childStrategyType.trim() || '—',
    maxChildren: state.maxChildren.trim() ? formatNumber(Number(state.maxChildren.trim())) : '—',
    selectionLimit: state.selectionLimit.trim()
      ? formatNumber(Number(state.selectionLimit.trim()))
      : '—',
    parameters
  };
};

const ScannerChildCard = ({ initial, status, error, onSave }: ScannerChildCardProps) => {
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

  const childSaving = status === 'pending';
  const displayState = useMemo(() => buildChildDisplayFromState(savedState), [savedState]);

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

  return (
    <section className={clsx(panelStyles.sectionCard, styles.scannerCard)}>
      <div className={styles.cardHeader}>
        <div className={panelStyles.sectionHeader}>子策略模板</div>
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
          <label className={styles.formField}>
            <span className={styles.fieldLabel}>模板标识</span>
            <input
              className={styles.fieldInput}
              value={draft.childStrategyType}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, childStrategyType: event.target.value }))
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
              value={draft.maxChildren}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, maxChildren: event.target.value }))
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
              value={draft.selectionLimit}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, selectionLimit: event.target.value }))
              }
              disabled={childSaving}
            />
          </label>
          <div className={styles.formFieldFull}>
            <span className={styles.fieldLabel}>参数配置</span>
            <div className={styles.filterEditor}>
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
