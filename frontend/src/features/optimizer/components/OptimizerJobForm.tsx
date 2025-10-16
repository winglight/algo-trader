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

const normalizeArray = (value: unknown): unknown[] => {
  if (Array.isArray(value)) {
    return value;
  }
  if (value === null || value === undefined) {
    return [];
  }
  return [value];
};

const normalizeBaseParameters = (value: unknown): Record<string, unknown[]> => {
  if (!value || typeof value !== 'object') {
    throw new Error('基础参数需为 JSON 对象');
  }
  const entries: Record<string, unknown[]> = {};
  for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
    entries[key] = normalizeArray(entry);
  }
  if (Object.keys(entries).length === 0) {
    throw new Error('基础参数至少包含一项');
  }
  return entries;
};

const normalizeFeatureParameters = (
  value: unknown
): Record<string, Record<string, unknown[]>> => {
  if (!value) {
    return {};
  }
  if (typeof value !== 'object') {
    throw new Error('特征参数需为 JSON 对象');
  }
  const features: Record<string, Record<string, unknown[]>> = {};
  for (const [feature, payload] of Object.entries(value as Record<string, unknown>)) {
    if (!payload || typeof payload !== 'object') {
      throw new Error(`特征参数 ${feature} 需为对象`);
    }
    const params: Record<string, unknown[]> = {};
    for (const [key, entry] of Object.entries(payload as Record<string, unknown>)) {
      params[key] = normalizeArray(entry);
      if (params[key].length === 0) {
        throw new Error(`特征参数 ${feature}.${key} 需至少包含一个值`);
      }
    }
    features[feature] = params;
  }
  return features;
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
  const [baseParameterText, setBaseParameterText] = useState(`{
  "lookback": [5, 10, 15],
  "threshold": [0.5, 0.8]
}`);
  const [featureParameterText, setFeatureParameterText] = useState(`{
  "alpha": {
    "weight": [0.2, 0.4]
  }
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
      const baseParameters = normalizeBaseParameters(parseJson(baseParameterText));
      const featureParameters = normalizeFeatureParameters(parseJson(featureParameterText));
      const metadata = normalizeMetadata(parseJson(metadataText));
      const payload: OptimizerJobSubmissionParams = {
        strategyId: strategyId.trim(),
        objective: objective.trim() || 'sharpe',
        parameterSpace: {
          base: baseParameters,
          features: featureParameters
        },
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
    <PanelCard title="提交新任务">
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
          <label htmlFor="optimizer-base-parameters" className={styles.label}>
            基础参数（JSON）
          </label>
          <textarea
            id="optimizer-base-parameters"
            className={`${styles.input} ${styles.textarea}`}
            value={baseParameterText}
            onChange={(event) => setBaseParameterText(event.target.value)}
            rows={6}
          />
          <p className={styles.help}>
            示例：
            <code className={styles.inlineCode}>{'{"lookback": [5, 10], "threshold": [0.5, 0.8]}'}</code>
          </p>
        </div>

        <div className={styles.fieldGroup}>
          <label htmlFor="optimizer-feature-parameters" className={styles.label}>
            特征参数（JSON，可选）
          </label>
          <textarea
            id="optimizer-feature-parameters"
            className={`${styles.input} ${styles.textarea}`}
            value={featureParameterText}
            onChange={(event) => setFeatureParameterText(event.target.value)}
            rows={6}
          />
          <p className={styles.help}>
            使用字典结构描述不同特征的附加参数，例如：
            <code className={styles.inlineCode}>{'{"alpha": {"weight": [0.2, 0.4]}}'}</code>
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
              setBaseParameterText(`{
  "lookback": [5, 10, 15],
  "threshold": [0.5, 0.8]
}`);
              setFeatureParameterText(`{
  "alpha": {
    "weight": [0.2, 0.4]
  }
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
