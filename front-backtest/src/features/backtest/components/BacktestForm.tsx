import { useMemo, useState } from 'react';
import styles from './BacktestDashboard.module.css';
import type { BacktestFormValues } from '../types';

export interface BacktestFormProps {
  onSubmit: (values: BacktestFormValues) => void;
  disabled?: boolean;
}

const todayIso = (): string => new Date().toISOString().slice(0, 10);
const weekAgoIso = (): string => new Date(Date.now() - 7 * 24 * 3600 * 1000).toISOString().slice(0, 10);

export function BacktestForm({ onSubmit, disabled }: BacktestFormProps) {
  const [values, setValues] = useState<BacktestFormValues>(() => ({
    strategyId: 'strategy-alpha',
    name: '新回测',
    symbol: 'ESU4',
    timeframe: '1h',
    startDate: weekAgoIso(),
    endDate: todayIso(),
    initialCapital: 100000,
    slippageBps: 0,
    notes: ''
  }));

  const canSubmit = useMemo(() => {
    return (
      values.strategyId.trim().length > 0 &&
      values.name.trim().length > 0 &&
      values.symbol.trim().length > 0 &&
      values.timeframe.trim().length > 0 &&
      values.initialCapital > 0
    );
  }, [values]);

  const handleChange = (
    field: keyof BacktestFormValues,
    value: string | number
  ) => {
    setValues((prev) => ({
      ...prev,
      [field]: typeof prev[field] === 'number' ? Number(value) : String(value)
    }) as BacktestFormValues);
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSubmit || disabled) return;
    onSubmit(values);
  };

  return (
    <form className={styles.formPanel} onSubmit={handleSubmit} data-testid="backtest-form">
      <h3>新建回测</h3>
      <label>
        策略 ID
        <input
          type="text"
          value={values.strategyId}
          onChange={(e) => handleChange('strategyId', e.target.value)}
          placeholder="strategy-alpha"
        />
      </label>
      <label>
        回测名称
        <input
          type="text"
          value={values.name}
          onChange={(e) => handleChange('name', e.target.value)}
          placeholder="我的第一次回测"
        />
      </label>
      <label>
        交易品种
        <input
          type="text"
          value={values.symbol}
          onChange={(e) => handleChange('symbol', e.target.value)}
          placeholder="ESU4"
        />
      </label>
      <label>
        合约时间框架
        <select
          value={values.timeframe}
          onChange={(e) => handleChange('timeframe', e.target.value)}
        >
          <option value="1m">1 分钟</option>
          <option value="5m">5 分钟</option>
          <option value="15m">15 分钟</option>
          <option value="30m">30 分钟</option>
          <option value="1h">1 小时</option>
          <option value="4h">4 小时</option>
          <option value="1d">1 天</option>
        </select>
      </label>
      <label>
        起始日期
        <input
          type="date"
          value={values.startDate}
          onChange={(e) => handleChange('startDate', e.target.value)}
        />
      </label>
      <label>
        结束日期
        <input
          type="date"
          value={values.endDate}
          onChange={(e) => handleChange('endDate', e.target.value)}
        />
      </label>
      <label>
        初始资金
        <input
          type="number"
          min={0}
          step={100}
          value={values.initialCapital}
          onChange={(e) => handleChange('initialCapital', e.target.value)}
        />
      </label>
      <label>
        滑点（bps）
        <input
          type="number"
          min={0}
          step={1}
          value={values.slippageBps ?? 0}
          onChange={(e) => handleChange('slippageBps', e.target.value)}
        />
      </label>
      <label>
        备注
        <input
          type="text"
          value={values.notes ?? ''}
          onChange={(e) => handleChange('notes', e.target.value)}
          placeholder="可选"
        />
      </label>
      <button type="submit" disabled={disabled || !canSubmit}>
        提交回测
      </button>
    </form>
  );
}

export default BacktestForm;