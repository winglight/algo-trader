import { useEffect, useState } from 'react';
import type { OptimizerPlan } from './types';
import type { OptimizerPlanMutationParams } from '@services/optimizerApi';
import styles from './OptimizerPlanForm.module.css';

interface OptimizerPlanFormProps {
  plan?: OptimizerPlan | null;
  submitting?: boolean;
  submitLabel?: string;
  error?: string | null;
  onSubmit: (params: OptimizerPlanMutationParams) => Promise<void> | void;
  onCancel?: () => void;
}

const toInputValue = (value: string | null | undefined): string => {
  return value ?? '';
};

const arrayToInput = (values: string[]): string => {
  return values.join(', ');
};

const parametersToInput = (parameters: Record<string, unknown>): string => {
  try {
    return JSON.stringify(parameters, null, 2);
  } catch (error) {
    return '';
  }
};

function OptimizerPlanForm({ plan, submitting, submitLabel = '保存', error, onSubmit, onCancel }: OptimizerPlanFormProps) {
  const [name, setName] = useState(plan?.name ?? '');
  const [strategy, setStrategy] = useState(plan?.strategy ?? '');
  const [symbol, setSymbol] = useState(plan?.symbol ?? '');
  const [algorithm, setAlgorithm] = useState(plan?.algorithm ?? 'grid');
  const [baseMetrics, setBaseMetrics] = useState(arrayToInput(plan?.baseMetrics ?? []));
  const [featureMetrics, setFeatureMetrics] = useState(arrayToInput(plan?.featureMetrics ?? []));
  const [startDate, setStartDate] = useState(toInputValue(plan?.startDate));
  const [endDate, setEndDate] = useState(toInputValue(plan?.endDate));
  const [frequencyMinutes, setFrequencyMinutes] = useState(toInputValue(plan?.frequencyMinutes?.toString()));
  const [iterations, setIterations] = useState(toInputValue(plan?.iterations?.toString()));
  const [parameters, setParameters] = useState(parametersToInput(plan?.parameters ?? {}));
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    setName(plan?.name ?? '');
    setStrategy(plan?.strategy ?? '');
    setSymbol(plan?.symbol ?? '');
    setAlgorithm(plan?.algorithm ?? 'grid');
    setBaseMetrics(arrayToInput(plan?.baseMetrics ?? []));
    setFeatureMetrics(arrayToInput(plan?.featureMetrics ?? []));
    setStartDate(toInputValue(plan?.startDate));
    setEndDate(toInputValue(plan?.endDate));
    setFrequencyMinutes(toInputValue(plan?.frequencyMinutes?.toString()));
    setIterations(toInputValue(plan?.iterations?.toString()));
    setParameters(parametersToInput(plan?.parameters ?? {}));
  }, [plan?.algorithm, plan?.baseMetrics, plan?.endDate, plan?.frequencyMinutes, plan?.iterations, plan?.name, plan?.parameters, plan?.startDate, plan?.strategy, plan?.symbol, plan?.featureMetrics]);

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setLocalError(null);
    let parsedParameters: Record<string, unknown> | undefined;
    if (parameters.trim()) {
      try {
        parsedParameters = JSON.parse(parameters);
      } catch (parseError) {
        setLocalError('参数字段必须是合法的 JSON');
        return;
      }
    }
    const parseMetrics = (input: string) =>
      input
        .split(',')
        .map((value) => value.trim())
        .filter((value) => value.length > 0);
    const payload: OptimizerPlanMutationParams = {
      name: name || undefined,
      strategy: strategy || undefined,
      symbol: symbol || undefined,
      algorithm: algorithm || undefined,
      baseMetrics: parseMetrics(baseMetrics),
      featureMetrics: parseMetrics(featureMetrics),
      startDate: startDate || null,
      endDate: endDate || null,
      frequencyMinutes: frequencyMinutes ? Number.parseInt(frequencyMinutes, 10) || null : null,
      iterations: iterations ? Number.parseInt(iterations, 10) || null : null,
      parameters: parsedParameters
    };
    await onSubmit(payload);
  };

  return (
    <form className={styles.form} onSubmit={handleSubmit}>
      <div className={styles.fieldGrid}>
        <label className={styles.field}>
          <span>计划名称</span>
          <input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：每周再训练" />
        </label>
        <label className={styles.field}>
          <span>策略 ID</span>
          <input value={strategy} onChange={(event) => setStrategy(event.target.value)} placeholder="strategy-id" />
        </label>
        <label className={styles.field}>
          <span>标的</span>
          <input value={symbol} onChange={(event) => setSymbol(event.target.value.toUpperCase())} placeholder="ESM4" />
        </label>
        <label className={styles.field}>
          <span>算法</span>
          <input value={algorithm} onChange={(event) => setAlgorithm(event.target.value)} placeholder="grid" />
        </label>
        <label className={styles.field}>
          <span>基础指标（逗号分隔）</span>
          <input value={baseMetrics} onChange={(event) => setBaseMetrics(event.target.value)} placeholder="sharpe, pnl" />
        </label>
        <label className={styles.field}>
          <span>特征指标（逗号分隔）</span>
          <input value={featureMetrics} onChange={(event) => setFeatureMetrics(event.target.value)} placeholder="drawdown" />
        </label>
        <label className={styles.field}>
          <span>开始日期</span>
          <input value={startDate} onChange={(event) => setStartDate(event.target.value)} placeholder="2024-06-01" />
        </label>
        <label className={styles.field}>
          <span>结束日期</span>
          <input value={endDate} onChange={(event) => setEndDate(event.target.value)} placeholder="2024-06-30" />
        </label>
        <label className={styles.field}>
          <span>执行频率（分钟）</span>
          <input value={frequencyMinutes} onChange={(event) => setFrequencyMinutes(event.target.value)} placeholder="60" />
        </label>
        <label className={styles.field}>
          <span>迭代次数</span>
          <input value={iterations} onChange={(event) => setIterations(event.target.value)} placeholder="200" />
        </label>
      </div>
      <label className={styles.field}>
        <span>参数 JSON</span>
        <textarea
          rows={6}
          value={parameters}
          onChange={(event) => setParameters(event.target.value)}
          placeholder='{"lookback": [5, 10]}'
        />
      </label>
      {localError ? <div className={styles.error}>{localError}</div> : null}
      {error ? <div className={styles.error}>{error}</div> : null}
      <div className={styles.actions}>
        {onCancel ? (
          <button type="button" className={styles.secondaryButton} onClick={onCancel}>
            取消
          </button>
        ) : null}
        <button type="submit" className={styles.primaryButton} disabled={submitting}>
          {submitting ? '提交中...' : submitLabel}
        </button>
      </div>
    </form>
  );
}

export default OptimizerPlanForm;
