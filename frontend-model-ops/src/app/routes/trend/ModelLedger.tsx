import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { PanelCard, Heading, Text } from '@ui-kit';
import { modelOpsClient, strategyClient } from '../../../services/api/client';
import styles from './ModelLedger.module.css';

type LoadStatus = 'idle' | 'loading' | 'ready' | 'error';

interface StageRunStat {
  stage: string;
  total: number;
  success: number;
  failed: number;
  lastRunAt?: string;
}

interface StageResultSummary {
  stage: string;
  jobId: string;
  status: string;
  completedAt?: string | null;
  result?: Record<string, unknown> | null;
  resultPath?: string | null;
  logPath?: string | null;
}

interface ModelSummaryEntry {
  modelKey: string;
  displayName: string;
  stageRunStats: StageRunStat[];
  lastStageResults: StageResultSummary[];
  logPaths: string[];
  latestTrainingMetrics: Record<string, number>;
  latestTrainingVersion?: string | null;
  activeVersion?: string | null;
}

interface ModelSummaryResponse {
  models: ModelSummaryEntry[];
  generatedAt: string;
}

interface StrategyTelemetryEntry {
  modelVersion: string;
  callCount: number;
  successCount: number;
  failureCount: number;
  openCount: number;
  totalPnl: number;
  avgReturnRate?: number | null;
  winRate?: number | null;
}

function formatTimestamp(value?: string | null) {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString();
}

function formatMetricValue(value?: number | null) {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  if (Math.abs(value) >= 1000) {
    return value.toFixed(2);
  }
  return value.toFixed(4);
}

function formatRate(value?: number | null) {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  return `${(value * 100).toFixed(2)}%`;
}

function ModelLedger() {
  const [summaryStatus, setSummaryStatus] = useState<LoadStatus>('idle');
  const [telemetryStatus, setTelemetryStatus] = useState<LoadStatus>('idle');
  const [models, setModels] = useState<ModelSummaryEntry[]>([]);
  const [generatedAt, setGeneratedAt] = useState<string | null>(null);
  const [telemetry, setTelemetry] = useState<StrategyTelemetryEntry[]>([]);
  const [filterText, setFilterText] = useState('');
  const [versionFilter, setVersionFilter] = useState('');

  useEffect(() => {
    async function loadSummary() {
      setSummaryStatus('loading');
      try {
        const response = await modelOpsClient.get<ModelSummaryResponse>('models/summary');
        setModels(response.models ?? []);
        setGeneratedAt(response.generatedAt ?? null);
        setSummaryStatus('ready');
      } catch (error) {
        console.warn('Unable to load model summaries', error);
        setModels([]);
        setSummaryStatus('error');
      }
    }

    void loadSummary();
  }, []);

  useEffect(() => {
    async function loadTelemetry() {
      setTelemetryStatus('loading');
      try {
        const response = await strategyClient.get<StrategyTelemetryEntry[]>('models/telemetry');
        setTelemetry(response ?? []);
        setTelemetryStatus('ready');
      } catch (error) {
        console.warn('Unable to load strategy telemetry', error);
        setTelemetry([]);
        setTelemetryStatus('error');
      }
    }

    void loadTelemetry();
  }, []);

  const telemetryMap = useMemo(() => {
    return new Map(telemetry.map((entry) => [entry.modelVersion, entry] as const));
  }, [telemetry]);

  const filteredModels = useMemo(() => {
    const keyword = filterText.trim().toLowerCase();
    const versionKeyword = versionFilter.trim().toLowerCase();
    return models.filter((model) => {
      const matchKeyword = keyword
        ? model.modelKey.toLowerCase().includes(keyword) ||
          model.displayName.toLowerCase().includes(keyword)
        : true;
      const versionCandidate = `${model.latestTrainingVersion ?? ''} ${model.activeVersion ?? ''}`.toLowerCase();
      const matchVersion = versionKeyword
        ? versionCandidate.includes(versionKeyword)
        : true;
      return matchKeyword && matchVersion;
    });
  }, [models, filterText, versionFilter]);

  const metricKeys = useMemo(() => {
    const keys = new Set<string>();
    filteredModels.forEach((model) => {
      Object.keys(model.latestTrainingMetrics ?? {}).forEach((key) => keys.add(key));
    });
    return Array.from(keys);
  }, [filteredModels]);

  return (
    <div className={styles.page}>
      <div className={styles.header}>
        <div>
          <Heading as="h1" level="section">
            模型列表
          </Heading>
          <Text tone="muted">汇总训练阶段、指标横评与线上表现。</Text>
          {generatedAt ? (
            <Text tone="muted" className={styles.timestamp}>
              数据生成时间：{formatTimestamp(generatedAt)}
            </Text>
          ) : null}
        </div>
        <div className={styles.headerActions}>
          <Link to="/trend/models" className={styles.actionLink}>模型上线</Link>
          <Link to="/trend/experiments" className={styles.actionLink}>实验跟踪</Link>
          <Link to="/trend/observability" className={styles.actionLink}>监控/回溯</Link>
        </div>
      </div>

      <div className={styles.filters}>
        <label className={styles.filterField}>
          <span>模型筛选</span>
          <input
            className={styles.filterInput}
            placeholder="输入 model_key 或名称"
            value={filterText}
            onChange={(event) => setFilterText(event.target.value)}
          />
        </label>
        <label className={styles.filterField}>
          <span>版本筛选</span>
          <input
            className={styles.filterInput}
            placeholder="输入版本号"
            value={versionFilter}
            onChange={(event) => setVersionFilter(event.target.value)}
          />
        </label>
      </div>

      {summaryStatus === 'loading' ? (
        <Text tone="muted">加载模型摘要…</Text>
      ) : summaryStatus === 'error' ? (
        <Text tone="muted">模型摘要加载失败，请检查 AI Model Ops 服务。</Text>
      ) : filteredModels.length === 0 ? (
        <Text tone="muted">暂无模型摘要数据。</Text>
      ) : null}

      {metricKeys.length > 0 ? (
        <PanelCard title="指标横评">
          <div className={styles.tableWrapper}>
            <table className={styles.metricsTable}>
              <thead>
                <tr>
                  <th>指标</th>
                  {filteredModels.map((model) => (
                    <th key={model.modelKey}>{model.displayName || model.modelKey}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {metricKeys.map((metric) => (
                  <tr key={metric}>
                    <td>{metric}</td>
                    {filteredModels.map((model) => (
                      <td key={`${model.modelKey}-${metric}`}>
                        {formatMetricValue(model.latestTrainingMetrics?.[metric])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </PanelCard>
      ) : null}

      <div className={styles.grid}>
        {filteredModels.map((model) => {
          const telemetryEntry = model.latestTrainingVersion
            ? telemetryMap.get(model.latestTrainingVersion)
            : undefined;
          const displayName = model.displayName || model.modelKey;
          return (
            <PanelCard key={model.modelKey} title={displayName}>
              <div className={styles.metaRow}>
                <div className={styles.metaItem}>
                  <span>Model Key</span>
                  <strong>{model.modelKey}</strong>
                </div>
                <div className={styles.metaItem}>
                  <span>Latest Version</span>
                  <strong>{model.latestTrainingVersion ?? '—'}</strong>
                </div>
                <div className={styles.metaItem}>
                  <span>Active Version</span>
                  <strong>{model.activeVersion ?? '—'}</strong>
                </div>
              </div>

              <div className={styles.section}>
                <Heading as="h3" level="subsection">阶段运行统计</Heading>
                {model.stageRunStats.length ? (
                  <div className={styles.stageGrid}>
                    {model.stageRunStats.map((stat) => (
                      <div key={stat.stage} className={styles.stageCard}>
                        <span className={styles.stageName}>{stat.stage}</span>
                        <span>运行：{stat.total}</span>
                        <span>成功：{stat.success}</span>
                        <span>失败：{stat.failed}</span>
                        <span className={styles.stageTime}>
                          最近：{formatTimestamp(stat.lastRunAt)}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <Text tone="muted">暂无阶段记录。</Text>
                )}
              </div>

              <div className={styles.section}>
                <Heading as="h3" level="subsection">最新阶段结果</Heading>
                {model.lastStageResults.length ? (
                  <div className={styles.resultList}>
                    {model.lastStageResults.map((result) => (
                      <div key={`${result.stage}-${result.jobId}`} className={styles.resultRow}>
                        <div>
                          <strong>{result.stage}</strong>
                          <Text tone="muted">{result.status} · {formatTimestamp(result.completedAt)}</Text>
                        </div>
                        <div className={styles.resultPaths}>
                          {result.resultPath ? (
                            <code>result: {result.resultPath}</code>
                          ) : null}
                          {result.logPath ? (
                            <code>log: {result.logPath}</code>
                          ) : null}
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <Text tone="muted">暂无阶段结果。</Text>
                )}
              </div>

              <div className={styles.section}>
                <Heading as="h3" level="subsection">训练指标</Heading>
                {Object.keys(model.latestTrainingMetrics ?? {}).length ? (
                  <div className={styles.metricsGrid}>
                    {Object.entries(model.latestTrainingMetrics).map(([key, value]) => (
                      <div key={key} className={styles.metricCard}>
                        <span>{key}</span>
                        <strong>{formatMetricValue(value)}</strong>
                      </div>
                    ))}
                  </div>
                ) : (
                  <Text tone="muted">暂无训练指标。</Text>
                )}
              </div>

              <div className={styles.section}>
                <Heading as="h3" level="subsection">线上状态</Heading>
                {telemetryEntry ? (
                  <div className={styles.telemetryGrid}>
                    <div className={styles.telemetryItem}>
                      <span>调用次数</span>
                      <strong>{telemetryEntry.callCount}</strong>
                    </div>
                    <div className={styles.telemetryItem}>
                      <span>成功 / 失败</span>
                      <strong>{telemetryEntry.successCount} / {telemetryEntry.failureCount}</strong>
                    </div>
                    <div className={styles.telemetryItem}>
                      <span>持仓中</span>
                      <strong>{telemetryEntry.openCount}</strong>
                    </div>
                    <div className={styles.telemetryItem}>
                      <span>总盈亏</span>
                      <strong>{formatMetricValue(telemetryEntry.totalPnl)}</strong>
                    </div>
                    <div className={styles.telemetryItem}>
                      <span>平均收益率</span>
                      <strong>{formatRate(telemetryEntry.avgReturnRate)}</strong>
                    </div>
                    <div className={styles.telemetryItem}>
                      <span>胜率</span>
                      <strong>{formatRate(telemetryEntry.winRate)}</strong>
                    </div>
                  </div>
                ) : telemetryStatus === 'error' ? (
                  <Text tone="muted">未接入策略服务，无法获取线上状态。</Text>
                ) : (
                  <Text tone="muted">暂无线上状态数据。</Text>
                )}
              </div>
            </PanelCard>
          );
        })}
      </div>
    </div>
  );
}

export default ModelLedger;
