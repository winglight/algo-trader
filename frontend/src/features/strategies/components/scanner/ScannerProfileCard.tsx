import { useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import type { ScannerProfileUpdatePayload } from '@services/strategyApi';
import type { ScannerUpdateStatus } from '@store/slices/strategiesSlice';
import {
  ProfileFormState,
  ProfileFilterRow,
  buildProfilePayload,
  cloneProfileState,
  createRowId,
  normalizeProfileDraft,
  validateProfile,
  formatNumber
} from './ScannerSummaryFormUtils';
import panelStyles from '../StrategyDetailPanel.module.css';
import styles from './ScannerSummarySection.module.css';

interface ScannerProfileCardProps {
  initial: ProfileFormState;
  status: ScannerUpdateStatus;
  error?: string;
  onSave: (payload: ScannerProfileUpdatePayload) => Promise<void>;
}

type ProfileDisplayRow = { key: string; value: string };

const buildProfileDisplayFromState = (state: ProfileFormState) => {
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
  return {
    instrument: state.instrument.trim() || '—',
    location: state.location.trim() || '—',
    scanCode: state.scanCode.trim() || '—',
    numberOfRows: rowsDisplay,
    filters
  };
};

const ScannerProfileCard = ({ initial, status, error, onSave }: ScannerProfileCardProps) => {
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
  const displayState = useMemo(() => buildProfileDisplayFromState(savedState), [savedState]);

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
    const validationMessage = validateProfile(draft);
    if (validationMessage) {
      setFormError(validationMessage);
      return;
    }
    setFormError(null);
    try {
      await onSave(buildProfilePayload(draft));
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
      {!editing && status === 'success' ? <div className={styles.statusSuccess}>保存成功</div> : null}
      {!editing && status === 'error' && error ? (
        <div className={styles.statusError} role="alert">
          {error}
        </div>
      ) : null}
      {editing ? (
        <div className={styles.formGrid}>
          <label className={styles.formField}>
            <span className={styles.fieldLabel}>Instrument</span>
            <input
              className={styles.fieldInput}
              value={draft.instrument}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, instrument: event.target.value }))
              }
              disabled={profileSaving}
            />
          </label>
          <label className={styles.formField}>
            <span className={styles.fieldLabel}>Location</span>
            <input
              className={styles.fieldInput}
              value={draft.location}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, location: event.target.value }))
              }
              disabled={profileSaving}
            />
          </label>
          <label className={styles.formField}>
            <span className={styles.fieldLabel}>Scan Code</span>
            <input
              className={styles.fieldInput}
              value={draft.scanCode}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, scanCode: event.target.value }))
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
              value={draft.numberOfRows}
              onChange={(event) =>
                setDraft((previous) => ({ ...previous, numberOfRows: event.target.value }))
              }
              disabled={profileSaving}
            />
          </label>
          <div className={styles.formFieldFull}>
            <span className={styles.fieldLabel}>过滤条件</span>
            <div className={styles.filterEditor}>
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
