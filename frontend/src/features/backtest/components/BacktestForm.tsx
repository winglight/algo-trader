import { useMemo, useState } from 'react';
import type { FormEvent } from 'react';
import styles from './BacktestDashboard.module.css';
import type { BacktestFormValues } from '../types';

export interface BacktestFormProps {
  onSubmit: (values: BacktestFormValues) => void;
  disabled?: boolean;
  defaultValues?: Partial<BacktestFormValues>;
}

const buildInitialState = (defaults?: Partial<BacktestFormValues>): BacktestFormValues => ({
  strategyId: defaults?.strategyId ?? '',
  name: defaults?.name ?? '',
  symbol: defaults?.symbol ?? '',
  timeframe: defaults?.timeframe ?? '1h',
  startDate: defaults?.startDate ?? '',
  endDate: defaults?.endDate ?? '',
  initialCapital: defaults?.initialCapital ?? 100000,
  slippageBps: defaults?.slippageBps ?? 0,
  notes: defaults?.notes ?? ''
});

export function BacktestForm({ onSubmit, disabled, defaultValues }: BacktestFormProps) {
  const [values, setValues] = useState<BacktestFormValues>(() => buildInitialState(defaultValues));

  const isSubmitDisabled = useMemo(() => {
    if (disabled) {
      return true;
    }
    if (!values.strategyId || !values.symbol || !values.timeframe) {
      return true;
    }
    if (!values.startDate || !values.endDate) {
      return true;
    }
    return false;
  }, [disabled, values]);

  const handleChange = (field: keyof BacktestFormValues) =>
    (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
      const target = event.target;
      setValues((current) => ({
        ...current,
        [field]: target.type === 'number' ? Number(target.value) : target.value
      }));
    };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (isSubmitDisabled) {
      return;
    }
    onSubmit(values);
  };

  return (
    <form className={styles.formPanel} onSubmit={handleSubmit} data-testid="backtest-form">
      <h2>新建回测</h2>
      <label>
        策略 ID
        <input
          type="text"
          name="strategyId"
          value={values.strategyId}
          onChange={handleChange('strategyId')}
          placeholder="strategy-alpha"
          disabled={disabled}
          required
        />
      </label>
      <label>
        回测名称
        <input
          type="text"
          name="name"
          value={values.name}
          onChange={handleChange('name')}
          placeholder="策略回测"
          disabled={disabled}
        />
      </label>
      <label>
        合约代码
        <input
          type="text"
          name="symbol"
          value={values.symbol}
          onChange={handleChange('symbol')}
          placeholder="ESU4"
          disabled={disabled}
          required
        />
      </label>
      <label>
        时间周期
        <select
          name="timeframe"
          value={values.timeframe}
          onChange={handleChange('timeframe')}
          disabled={disabled}
          required
        >
          <option value="1m">1分钟</option>
          <option value="5m">5分钟</option>
          <option value="15m">15分钟</option>
          <option value="1h">1小时</option>
          <option value="4h">4小时</option>
          <option value="1d">1天</option>
        </select>
      </label>
      <label>
        起始日期
        <input
          type="date"
          name="startDate"
          value={values.startDate}
          onChange={handleChange('startDate')}
          disabled={disabled}
          required
        />
      </label>
      <label>
        截止日期
        <input
          type="date"
          name="endDate"
          value={values.endDate}
          onChange={handleChange('endDate')}
          disabled={disabled}
          required
        />
      </label>
      <label>
        初始资金
        <input
          type="number"
          name="initialCapital"
          value={values.initialCapital}
          onChange={handleChange('initialCapital')}
          disabled={disabled}
          min={0}
          step={1000}
        />
      </label>
      <label>
        滑点（bps）
        <input
          type="number"
          name="slippageBps"
          value={values.slippageBps ?? 0}
          onChange={handleChange('slippageBps')}
          disabled={disabled}
          min={0}
        />
      </label>
      <label>
        备注
        <input
          type="text"
          name="notes"
          value={values.notes ?? ''}
          onChange={handleChange('notes')}
          disabled={disabled}
        />
      </label>
      <button type="submit" disabled={isSubmitDisabled} data-testid="backtest-submit">
        启动回测
      </button>
    </form>
  );
}

export default BacktestForm;
