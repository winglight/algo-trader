import { ChangeEvent, FormEvent, useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import Modal from '@components/modals/Modal';
import styles from './StrategyDetailPanel.module.css';

type RegimeKey = 'low' | 'normal' | 'high';

interface DisabledRegimesModalProps {
  open: boolean;
  parameterLabel: string;
  initialValue: RegimeKey[];
  saving: boolean;
  error: string | null;
  onClose: () => void;
  onSubmit: (values: string[]) => void | Promise<void>;
}

const REGIME_OPTIONS: Array<{ value: RegimeKey; label: string; description: string }> = [
  { value: 'low', label: 'Low Volatility', description: '当市场较为平静时' },
  { value: 'normal', label: 'Normal Volatility', description: '常规波动区间' },
  { value: 'high', label: 'High Volatility', description: '剧烈波动阶段' }
];

const toNormalizedSelection = (values: RegimeKey[]): Set<RegimeKey> => {
  const normalized = new Set<RegimeKey>();
  values
    .map((value) => value.toLowerCase() as RegimeKey)
    .forEach((value) => {
      if (REGIME_OPTIONS.some((option) => option.value === value)) {
        normalized.add(value);
      }
    });
  return normalized;
};

function DisabledRegimesModal({
  open,
  parameterLabel,
  initialValue,
  saving,
  error,
  onClose,
  onSubmit
}: DisabledRegimesModalProps) {
  const [selection, setSelection] = useState<Set<RegimeKey>>(() => toNormalizedSelection(initialValue));

  useEffect(() => {
    if (!open) {
      return;
    }
    setSelection(toNormalizedSelection(initialValue));
  }, [open, initialValue]);

  const handleToggle = (value: RegimeKey) => (event: ChangeEvent<HTMLInputElement>) => {
    const next = new Set(selection);
    if (event.target.checked) {
      next.add(value);
    } else {
      next.delete(value);
    }
    setSelection(next);
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    onSubmit(Array.from(selection));
  };

  const selectedValues = useMemo(() => Array.from(selection), [selection]);

  return (
    <Modal
      open={open}
      title={`编辑「${parameterLabel}」`}
      subtitle="选择需要禁用的波动率区间"
      onClose={onClose}
      size="md"
    >
      <form
        className={styles.modalForm}
        onSubmit={handleSubmit}
        data-testid="disabled-regimes-modal"
      >
        <div className={styles.modalCheckboxGroup}>
          {REGIME_OPTIONS.map((option) => (
            <label key={option.value} className={styles.modalCheckboxOption} htmlFor={`disabled-${option.value}`}>
              <input
                id={`disabled-${option.value}`}
                type="checkbox"
                checked={selection.has(option.value)}
                onChange={handleToggle(option.value)}
                disabled={saving}
                data-testid={`disabled-checkbox-${option.value}`}
              />
              <div className={styles.modalCheckboxLabelGroup}>
                <span className={styles.modalCheckboxLabel}>{option.label}</span>
                <span className={styles.modalCheckboxDescription}>{option.description}</span>
              </div>
            </label>
          ))}
        </div>
        <div className={styles.modalTagList}>
          {selectedValues.length ? (
            selectedValues.map((value) => (
              <span key={value} className={styles.modalTag} data-testid="disabled-tag">
                {REGIME_OPTIONS.find((option) => option.value === value)?.label ?? value}
              </span>
            ))
          ) : (
            <span className={styles.modalEmptyTagHint}>当前未禁用任何区间</span>
          )}
        </div>
        {error ? (
          <div className={styles.modalError} role="alert">
            {error}
          </div>
        ) : null}
        <div className={styles.modalActions}>
          <button
            type="button"
            className={clsx(styles.modalButton, styles.modalButtonSecondary)}
            onClick={onClose}
            disabled={saving}
          >
            取消
          </button>
          <button
            type="submit"
            className={clsx(styles.modalButton, styles.modalButtonPrimary)}
            disabled={saving}
            data-testid="disabled-submit"
          >
            {saving ? '保存中…' : '保存'}
          </button>
        </div>
      </form>
    </Modal>
  );
}

export default DisabledRegimesModal;
