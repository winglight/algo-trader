import PanelCard, { PanelAction } from '@features/dashboard/components/PanelCard';
import type {
  OptimizerDomCoverageEntry,
  OptimizerJobItem,
  OptimizerMetricSet
} from '@features/optimizer/types';
import type { RequestStatus } from '@store/slices/optimizerSlice';
import styles from './OptimizerJobDetail.module.css';

interface OptimizerJobDetailProps {
  job: OptimizerJobItem | null;
  domCoverage: OptimizerDomCoverageEntry[];
  domCoverageStatus: RequestStatus;
  domCoverageError?: string;
  onReloadDomCoverage?: () => void;
  onRefresh?: () => void;
  onLoadResult?: () => void;
}

const statusLabel: Record<OptimizerJobItem['status'], string> = {
  pending: '排队中',
  running: '运行中',
  completed: '已完成',
  failed: '失败'
};

const renderHorizonSummary = (horizons: Record<string, OptimizerMetricSet>) => {
  const entries = Object.entries(horizons);
  if (entries.length === 0) {
    return <span className={styles.muted}>—</span>;
  }
  return (
    <ul className={styles.horizonList}>
      {entries.map(([horizon, metrics]) => (
        <li key={horizon}>
          <span className={styles.horizonLabel}>{horizon}</span>
          <span className={styles.horizonValues}>
            夏普 {metrics.sharpeRatio.toFixed(4)} · 回撤 {metrics.maxDrawdown.toFixed(4)} · 收益 {metrics.totalReturn.toFixed(4)}
          </span>
        </li>
      ))}
    </ul>
  );
};

const formatValue = (value: unknown): string => {
  if (value === null || value === undefined) {
    return '—';
  }
  if (typeof value === 'object') {
    return JSON.stringify(value);
  }
  return String(value);
};

const resolveEtaSeconds = (job: OptimizerJobItem | null): number | null => {
  if (!job) {
    return null;
  }
  if (typeof job.etaSeconds === 'number' && Number.isFinite(job.etaSeconds)) {
    return Math.max(0, job.etaSeconds);
  }
  const tryResolve = (source: unknown): number | null => {
    if (!source || typeof source !== 'object') {
      return null;
    }
    const record = source as Record<string, unknown>;
    const candidate = record['eta_seconds'] ?? record['etaSeconds'];
    if (typeof candidate === 'number' && Number.isFinite(candidate)) {
      return Math.max(0, candidate);
    }
    const numeric = Number(candidate);
    if (Number.isFinite(numeric)) {
      return Math.max(0, numeric);
    }
    return null;
  };
  return (
    tryResolve(job.metadata?.['_progress']) ??
    tryResolve(job.metadata?.['_last_progress']) ??
    null
  );
};

const formatEta = (seconds: number | null): string => {
  if (seconds == null || !Number.isFinite(seconds)) {
    return '—';
  }
  const totalSeconds = Math.max(0, Math.round(seconds));
  const days = Math.floor(totalSeconds / 86400);
  const hours = Math.floor((totalSeconds % 86400) / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const secs = totalSeconds % 60;
  const parts: string[] = [];
  if (days > 0) {
    parts.push(`${days} 天`);
  }
  if (hours > 0) {
    parts.push(`${hours} 小时`);
  }
  if (minutes > 0) {
    parts.push(`${minutes} 分钟`);
  }
  if (parts.length === 0) {
    parts.push(`${secs} 秒`);
  }
  return parts.join(' ');
};

const formatTimestamp = (value: string | null | undefined): string => {
  if (!value) {
    return '—';
  }
  try {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return value;
    }
    return new Intl.DateTimeFormat('zh-CN', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit'
    }).format(date);
  } catch (error) {
    console.warn('格式化时间失败', error);
    return value;
  }
};

const parseProgressDetail = (job: OptimizerJobItem | null): Array<[string, string]> => {
  if (!job) {
    return [];
  }
  const detailRaw = job.metadata?._last_progress;
  if (!detailRaw || typeof detailRaw !== 'object') {
    return [];
  }
  return Object.entries(detailRaw as Record<string, unknown>).map(([key, value]) => [
    key,
    formatValue(value)
  ]);
};

const filterMetadata = (job: OptimizerJobItem | null): Array<[string, string]> => {
  if (!job) {
    return [];
  }
  const entries: Array<[string, string]> = [];
  for (const [key, value] of Object.entries(job.metadata)) {
    if (key === '_last_progress') {
      continue;
    }
    entries.push([key, formatValue(value)]);
  }
  return entries;
};

const baseParameterEntries = (job: OptimizerJobItem | null): Array<[string, string]> => {
  if (!job) {
    return [];
  }
  return Object.entries(job.parameterSpace.base).map(([key, values]) => [
    key,
    values.map((value) => formatValue(value)).join(', ')
  ]);
};

const featureParameterEntries = (
  job: OptimizerJobItem | null
): Array<[string, Array<[string, string]>]> => {
  if (!job) {
    return [];
  }
  return Object.entries(job.parameterSpace.features).map(([feature, params]) => [
    feature,
    Object.entries(params).map(([key, values]) => [
      key,
      values.map((value) => formatValue(value)).join(', ')
    ])
  ]);
};

const formatCoverageValue = (
  entry: OptimizerDomCoverageEntry | null,
  field: 'startAt' | 'endAt' | 'generatedAt'
): string => {
  return formatTimestamp(entry?.[field] ?? null);
};

function OptimizerJobDetail({
  job,
  domCoverage,
  domCoverageStatus,
  domCoverageError,
  onReloadDomCoverage,
  onRefresh,
  onLoadResult
}: OptimizerJobDetailProps) {
  const actions: PanelAction[] = [];
  if (job && onRefresh) {
    actions.push({ label: '刷新任务', onClick: onRefresh });
  }
  if (job && onLoadResult) {
    actions.push({ label: '获取最新结果', onClick: onLoadResult });
  }

  const progressDetail = parseProgressDetail(job);
  const etaSeconds = resolveEtaSeconds(job);
  const etaLabel = formatEta(etaSeconds);
  const metadata = filterMetadata(job);
  const baseParameters = baseParameterEntries(job);
  const featureParameters = featureParameterEntries(job);
  const latestCoverage = domCoverage[0] ?? null;
  const coverageStatusLabel = (() => {
    if (domCoverageStatus === 'loading') {
      return '加载中';
    }
    if (domCoverageStatus === 'failed') {
      return '失败';
    }
    if (!latestCoverage) {
      return '暂无数据';
    }
    return latestCoverage.status || '未知';
  })();

  return (
    <PanelCard title="任务详情" actions={actions.length ? actions : undefined}>
      {!job ? (
        <div className={styles.empty}>请选择左侧任务，计划执行后会在此自动同步详细信息。</div>
      ) : (
        <div className={styles.detailGrid}>
          <section className={styles.section}>
            <h3 className={styles.sectionTitle}>基本信息</h3>
            <dl className={styles.definitionList}>
              <div>
                <dt>任务 ID</dt>
                <dd>{job.id}</dd>
              </div>
              <div>
                <dt>策略 ID</dt>
                <dd>{job.strategyId}</dd>
              </div>
              <div>
                <dt>目标函数</dt>
                <dd>{job.objective}</dd>
              </div>
              <div>
                <dt>状态</dt>
                <dd className={`${styles.status} ${styles[job.status]}`}>{statusLabel[job.status]}</dd>
              </div>
              <div>
                <dt>进度</dt>
                <dd>{Math.round(Math.max(0, Math.min(1, job.progress)) * 100)}%</dd>
              </div>
              <div>
                <dt>预计剩余时间</dt>
                <dd>{etaLabel}</dd>
              </div>
              <div>
                <dt>创建时间</dt>
                <dd>{job.createdAt}</dd>
              </div>
              <div>
                <dt>最近更新</dt>
                <dd>{job.updatedAt}</dd>
              </div>
              {job.error ? (
                <div>
                  <dt>错误信息</dt>
                  <dd className={styles.error}>{job.error}</dd>
                </div>
              ) : null}
            </dl>
          </section>

          <section className={styles.section}>
            <h3 className={styles.sectionTitle}>参数空间</h3>
            {baseParameters.length === 0 && featureParameters.length === 0 ? (
              <p className={styles.placeholder}>未提供参数范围。</p>
            ) : (
              <div className={styles.parameterGroup}>
                {baseParameters.length > 0 ? (
                  <div>
                    <h4 className={styles.subTitle}>基础参数</h4>
                    <ul className={styles.list}>
                      {baseParameters.map(([key, value]) => (
                        <li key={key}>
                          <span className={styles.key}>{key}</span>
                          <span className={styles.value}>{value}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                {featureParameters.length > 0 ? (
                  <div>
                    <h4 className={styles.subTitle}>特征参数</h4>
                    <div className={styles.featureParameters}>
                      {featureParameters.map(([feature, entries]) => (
                        <div key={feature} className={styles.featureBlock}>
                          <h5 className={styles.featureTitle}>{feature}</h5>
                          <ul className={styles.list}>
                            {entries.map(([key, value]) => (
                              <li key={`${feature}-${key}`}>
                                <span className={styles.key}>{key}</span>
                                <span className={styles.value}>{value}</span>
                              </li>
                            ))}
                          </ul>
                        </div>
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>
            )}
          </section>

          <section className={styles.section}>
            <h3 className={styles.sectionTitle}>最新进度</h3>
            {progressDetail.length === 0 ? (
              <p className={styles.placeholder}>暂无进度明细，等待优化器上报。</p>
            ) : (
              <ul className={styles.list}>
                {progressDetail.map(([key, value]) => (
                  <li key={key}>
                    <span className={styles.key}>{key}</span>
                    <span className={styles.value}>{value}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className={styles.section}>
            <h3 className={styles.sectionTitle}>附加信息</h3>
            {metadata.length === 0 ? (
              <p className={styles.placeholder}>暂无额外元数据。</p>
            ) : (
              <ul className={styles.list}>
                {metadata.map(([key, value]) => (
                  <li key={key}>
                    <span className={styles.key}>{key}</span>
                    <span className={styles.value}>{value}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>

          <section className={`${styles.section} ${styles.resultSection}`}>
            <h3 className={styles.sectionTitle}>优化结果</h3>
            {!job.result ? (
              <p className={styles.placeholder}>任务尚未产出结果，完成后将在此展示最优参数与指标。</p>
            ) : (
              <div className={styles.resultGrid}>
                <div>
                  <h4 className={styles.subTitle}>最优参数</h4>
                  <ul className={styles.list}>
                    {Object.entries(job.result.bestParameters).map(([key, value]) => (
                      <li key={key}>
                        <span className={styles.key}>{key}</span>
                        <span className={styles.value}>{formatValue(value)}</span>
                      </li>
                    ))}
                  </ul>
                </div>
                <div>
                  <h4 className={styles.subTitle}>绩效指标</h4>
                  <ul className={styles.list}>
                    {Object.entries(job.result.summary)
                      .filter(([, value]) => typeof value !== 'object')
                      .map(([key, value]) => (
                        <li key={key}>
                          <span className={styles.key}>{key}</span>
                          <span className={styles.value}>{formatValue(value)}</span>
                        </li>
                      ))}
                  </ul>
                </div>
                <div>
                  <h4 className={styles.subTitle}>分时段表现</h4>
                  {Object.keys(job.result.horizonMetrics).length === 0 ? (
                    <p className={styles.placeholder}>暂无分时段统计。</p>
                  ) : (
                    renderHorizonSummary(job.result.horizonMetrics)
                  )}
                </div>
                <div className={styles.resultFooter}>
                  <span>评估样本数：{job.result.samples}</span>
                  <span>完成时间：{job.result.completedAt}</span>
                </div>
              </div>
            )}
          </section>

          <section className={`${styles.section} ${styles.coverageSection}`}>
            <div className={styles.coverageHeader}>
              <h3 className={styles.sectionTitle}>DOM 数据覆盖</h3>
              {onReloadDomCoverage ? (
                <button type="button" className={styles.coverageAction} onClick={onReloadDomCoverage}>
                  刷新
                </button>
              ) : null}
            </div>
            <dl className={styles.definitionList}>
              <div>
                <dt>状态</dt>
                <dd>{coverageStatusLabel}</dd>
              </div>
              <div>
                <dt>样本数量</dt>
                <dd>{latestCoverage ? latestCoverage.samples.toLocaleString() : '—'}</dd>
              </div>
              <div>
                <dt>时间范围</dt>
                <dd>
                  {latestCoverage
                    ? `${formatCoverageValue(latestCoverage, 'startAt')} ~ ${formatCoverageValue(latestCoverage, 'endAt')}`
                    : '—'}
                </dd>
              </div>
              <div>
                <dt>最近生成</dt>
                <dd>{formatCoverageValue(latestCoverage, 'generatedAt')}</dd>
              </div>
            </dl>
            {domCoverageStatus === 'failed' && domCoverageError ? (
              <p className={styles.coverageError}>{domCoverageError}</p>
            ) : null}
            {domCoverageStatus === 'succeeded' && !latestCoverage ? (
              <p className={styles.coverageEmpty}>未返回覆盖明细，请稍后重试。</p>
            ) : null}
          </section>
        </div>
      )}
    </PanelCard>
  );
}

export default OptimizerJobDetail;
