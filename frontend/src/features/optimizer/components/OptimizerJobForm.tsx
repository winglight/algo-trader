import { FormEvent, useEffect, useState } from 'react';
import PanelCard from '@features/dashboard/components/PanelCard';
import type { OptimizerJobSubmissionParams } from '@services/optimizerApi';
import type { RequestStatus } from '@store/slices/optimizerSlice';
import styles from './OptimizerJobForm.module.css';

interface OptimizerJobFormProps {
  submissionStatus: RequestStatus;
  submissionError?: string;
  onSubmit: (params: OptimizerJobSubmissionParams) => Promise<void> | void;
}

const parseJson = (value: string): unknown => {
  const trimmed = value.trim();
  if (!trimmed) {
    return {};
  }
  return JSON.parse(trimmed);
};

const normalizeParameterSpace = (value: unknown): Record<string, unknown[]> => {
  if (!value || typeof value !== 'object') {
    throw new Error('参数空间必须是对象结构');
  }
  const entries: Record<string, unknown[]> = {};
  for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
    if (Array.isArray(entry)) {
      entries[key] = entry;
    } else if (entry !== null && entry !== undefined) {
      entries[key] = [entry];
    } else {
      entries[key] = [];
    }
  }
  if (Object.keys(entries).length === 0) {
    throw new Error('请至少提供一个参数范围');
  }
  return entries;
};

const normalizeMetadata = (value: unknown): Record<string, unknown> => {
  if (!value) {
    return {};
  }
  if (typeof value !== 'object') {
    throw new Error('任务元数据需为 JSON 对象');
  }
  return value as Record<string, unknown>;
};

function OptimizerJobForm({ submissionStatus, submissionError, onSubmit }: OptimizerJobFormProps) {
  const [strategyId, setStrategyId] = useState('');
  const [objective, setObjective] = useState('sharpe');
  const [parameterText, setParameterText] = useState(`{
  "lookback": [5, 10, 15],
  "threshold": [0.5, 0.8]
}`);
  const [metadataText, setMetadataText] = useState(`{
  "requested_by": "research"
}`);
  const [jobId, setJobId] = useState('');
  const [formError, setFormError] = useState<string | null>(null);
  const [submittedId, setSubmittedId] = useState<string | null>(null);

  useEffect(() => {
    if (submissionStatus === 'succeeded' && submittedId) {
      setFormError(null);
    }
  }, [submissionStatus, submittedId]);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setFormError(null);
    try {
      if (!strategyId.trim()) {
        throw new Error('请输入策略 ID');
      }
      const parameterSpace = normalizeParameterSpace(parseJson(parameterText));
      const metadata = normalizeMetadata(parseJson(metadataText));
      const payload: OptimizerJobSubmissionParams = {
        strategyId: strategyId.trim(),
        objective: objective.trim() || 'sharpe',
        parameterSpace,
        metadata,
        jobId: jobId.trim() || undefined
      };
      setSubmittedId(payload.jobId ?? `${payload.strategyId}-${Date.now()}`);
      await onSubmit(payload);
    } catch (error) {
      if (error instanceof Error) {
        setFormError(error.message);
      } else {
        setFormError('提交参数时发生未知错误');
      }
    }
  };

  const isSubmitting = submissionStatus === 'loading';

  return (
    <PanelCard
      title="提交新任务"
      subtitle="配置策略、目标与参数空间后提交优化请求"
      actions={[]}
    >
      <form className={styles.form} onSubmit={handleSubmit}>
        <div className={styles.fieldGroup}>
          <label htmlFor="optimizer-strategy" className={styles.label}>
            策略 ID
          </label>
          <input
            id="optimizer-strategy"
            type="text"
            className={styles.input}
            placeholder="如：mean-reversion"
            value={strategyId}
            onChange={(event) => setStrategyId(event.target.value)}
            required
          />
        </div>

        <div className={styles.fieldGroupInline}>
          <div className={styles.inlineItem}>
            <label htmlFor="optimizer-objective" className={styles.label}>
              目标函数
            </label>
            <input
              id="optimizer-objective"
              type="text"
              className={styles.input}
              value={objective}
              onChange={(event) => setObjective(event.target.value)}
            />
          </div>
          <div className={styles.inlineItem}>
            <label htmlFor="optimizer-job-id" className={styles.label}>
              自定义任务 ID（可选）
            </label>
            <input
              id="optimizer-job-id"
              type="text"
              className={styles.input}
              value={jobId}
              onChange={(event) => setJobId(event.target.value)}
              placeholder="未填写时服务端自动生成"
            />
          </div>
        </div>

        <div className={styles.fieldGroup}>
          <label htmlFor="optimizer-parameters" className={styles.label}>
            参数空间（JSON）
          </label>
          <textarea
            id="optimizer-parameters"
            className={`${styles.input} ${styles.textarea}`}
            value={parameterText}
            onChange={(event) => setParameterText(event.target.value)}
            rows={6}
          />
          <p className={styles.help}>
            示例：
            <code className={styles.inlineCode}>{'{"lookback": [5, 10], "threshold": [0.5, 0.8]}'}</code>
          </p>
        </div>

        <div className={styles.fieldGroup}>
          <label htmlFor="optimizer-metadata" className={styles.label}>
            任务元数据（JSON，可选）
          </label>
          <textarea
            id="optimizer-metadata"
            className={`${styles.input} ${styles.textarea}`}
            value={metadataText}
            onChange={(event) => setMetadataText(event.target.value)}
            rows={4}
          />
          <p className={styles.help}>可用于记录触发来源、备注等信息。</p>
        </div>

        {formError ? <div className={styles.error}>{formError}</div> : null}
        {submissionError ? <div className={styles.error}>{submissionError}</div> : null}
        {submissionStatus === 'succeeded' && !submissionError ? (
          <div className={styles.success}>任务已提交，稍后将在列表中显示最新进度。</div>
        ) : null}

        <div className={styles.actions}>
          <button type="submit" className={styles.submitButton} disabled={isSubmitting}>
            {isSubmitting ? '提交中...' : '提交任务'}
          </button>
          <button
            type="button"
            className={styles.resetButton}
            onClick={() => {
              setStrategyId('');
              setObjective('sharpe');
              setParameterText(`{
  "lookback": [5, 10, 15],
  "threshold": [0.5, 0.8]
}`);
              setMetadataText(`{
  "requested_by": "research"
}`);
              setJobId('');
              setFormError(null);
            }}
            disabled={isSubmitting}
          >
            重置
          </button>
        </div>
      </form>
    </PanelCard>
  );
}

export default OptimizerJobForm;
