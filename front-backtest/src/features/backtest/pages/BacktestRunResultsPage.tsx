import { useCallback, useEffect, useMemo } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import BacktestArtifacts from '../components/BacktestArtifacts';
import BacktestMetrics from '../components/BacktestMetrics';
import BacktestPerformanceSummary from '../components/BacktestPerformanceSummary';
import BacktestResultsCharts from '../components/BacktestResultsCharts';
import styles from '../components/BacktestDashboard.module.css';
import { useBacktestLayoutContext } from './BacktestLayout';

const escapeCsvValue = (value: string): string => value.replace(/"/g, '""');
const toFileSafe = (value: string): string =>
  value.replace(/[\\/:*?"<>|]+/g, '-').replace(/\s+/g, '-').replace(/-+/g, '-').trim() || 'backtest-run';

export function BacktestRunResultsPage() {
  const { runId } = useParams<{ runId: string }>();
  const navigate = useNavigate();
  const {
    selectedRunId,
    selectedRun,
    metrics,
    metricAggregation,
    performance,
    equityCurve,
    artifacts,
    actions: { selectRun, download }
  } = useBacktestLayoutContext();

  useEffect(() => {
    if (runId && runId !== selectedRunId) {
      selectRun(runId);
    }
  }, [runId, selectRun, selectedRunId]);

  const statusInfo = useMemo(() => {
    const status = selectedRun?.status;
    if (!status) {
      return null;
    }
    switch (status) {
      case 'completed':
        return {
          tone: 'success',
          message: '回测已顺利完成，以下为最终绩效摘要与导出结果。'
        } as const;
      case 'failed':
        return {
          tone: 'danger',
          message: '回测执行失败，请检查运行日志或调整参数后重试。'
        } as const;
      case 'cancelled':
        return {
          tone: 'warning',
          message: '回测已取消，可重新发起新的回测任务。'
        } as const;
      case 'paused':
        return {
          tone: 'warning',
          message: '回测已暂停，您可以继续关注实时指标或重新启动任务。'
        } as const;
      case 'running':
        return {
          tone: 'info',
          message: '回测仍在运行中，指标与图表将持续更新。'
        } as const;
      case 'pending':
      default:
        return {
          tone: 'info',
          message: '回测正在排队或初始化，请稍候查看结果。'
        } as const;
    }
  }, [selectedRun?.status]);

  const hasEquityData = equityCurve.length > 1;
  const hasMetricData = metrics.length > 0;

  const exportState = useMemo(
    () => ({
      chart: {
        enabled: hasEquityData,
        message: hasEquityData ? undefined : '暂无收益曲线数据可导出'
      },
      csv: {
        enabled: hasEquityData || hasMetricData,
        message: hasEquityData || hasMetricData ? undefined : '暂无可导出的指标或曲线数据'
      }
    }),
    [hasEquityData, hasMetricData]
  );

  const metricsUpdatedAt = performance?.lastUpdatedAt
    ?? (metrics.length ? metrics[metrics.length - 1].timestamp : null);

  const handlePlaybackNavigate = useCallback(() => {
    if (selectedRun) {
      navigate(`/backtest/runs/${selectedRun.id}`);
    }
  }, [navigate, selectedRun]);

  const handleExportCsv = useCallback(() => {
    if (!selectedRun) {
      return;
    }
    if (!hasEquityData && !hasMetricData) {
      return;
    }
    const rows: string[] = ['type,metric,timestamp,value,extra'];
    for (const point of equityCurve) {
      rows.push(`equity,"",${point.timestamp},${point.value},`);
    }
    for (const point of metrics) {
      rows.push(
        `metric,"${escapeCsvValue(point.metric)}",${point.timestamp},${point.value},`
      );
    }
    for (const aggregate of metricAggregation.aggregates) {
      const extra = [`avg=${aggregate.average ?? ''}`, `min=${aggregate.min ?? ''}`, `max=${aggregate.max ?? ''}`, `count=${aggregate.count}`]
        .filter(Boolean)
        .join(';');
      rows.push(
        `aggregate,"${escapeCsvValue(aggregate.metric)}",${aggregate.latest?.timestamp ?? ''},${aggregate.latest?.value ?? ''},"${escapeCsvValue(extra)}"`
      );
    }
    if (performance) {
      rows.push(
        `performance,total_return,,${performance.totalReturn ?? ''},"net_profit=${performance.netProfit ?? ''}"`
      );
      rows.push(
        `performance,max_drawdown,,${performance.maxDrawdown ?? ''},`
      );
      rows.push(
        `performance,win_rate,,${performance.winRate ?? ''},"trade_count=${performance.tradeCount ?? ''}"`
      );
      rows.push(
        `performance,sharpe_ratio,,${performance.sharpeRatio ?? ''},"profit_factor=${performance.profitFactor ?? ''}"`
      );
    }
    const csvContent = rows.join('\n');
    const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    const base = toFileSafe(selectedRun.name || selectedRun.id);
    anchor.download = `${base}-results.csv`;
    anchor.click();
    URL.revokeObjectURL(url);
  }, [equityCurve, hasEquityData, hasMetricData, metricAggregation, metrics, performance, selectedRun]);

  const handleExportChart = useCallback(() => {
    if (!selectedRun || !hasEquityData) {
      return;
    }
    const sorted = [...equityCurve].sort(
      (a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
    );
    const values = sorted.map((point) => point.value);
    const min = Math.min(...values);
    const max = Math.max(...values);
    const range = max - min || 1;
    const width = 480;
    const height = 220;
    const coordinates = sorted.map((point, index) => {
      const x = index && sorted.length > 1 ? (index / (sorted.length - 1)) * width : 0;
      const y = height - ((point.value - min) / range) * height;
      return `${x.toFixed(2)} ${y.toFixed(2)}`;
    });
    const path = `M ${coordinates.join(' L ')}`;
    const area = `${path} L ${width} ${height} L 0 ${height} Z`;
    const svg = `<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">\n  <defs>\n    <linearGradient id="exportGradient" x1="0" y1="0" x2="0" y2="1">\n      <stop offset="0%" stop-color="rgba(56,189,248,0.55)"/>\n      <stop offset="100%" stop-color="rgba(56,189,248,0.05)"/>\n    </linearGradient>\n  </defs>\n  <path d="${area}" fill="url(#exportGradient)" stroke="none" opacity="0.7"/>\n  <path d="${path}" fill="none" stroke="#38bdf8" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>\n</svg>`;
    const blob = new Blob([svg], { type: 'image/svg+xml;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    const base = toFileSafe(selectedRun.name || selectedRun.id);
    anchor.download = `${base}-equity-curve.svg`;
    anchor.click();
    URL.revokeObjectURL(url);
  }, [equityCurve, hasEquityData, selectedRun]);

  return (
    <div style={{ display: 'grid', gap: 16 }} data-testid="backtest-run-results-page">
      <section className={styles.resultsHeader}>
        <div>
          <h2>运行结果</h2>
          {selectedRun ? (
            <p>
              {selectedRun.name || selectedRun.id} · 状态：{selectedRun.status} · 最后更新时间：
              {new Date(selectedRun.updatedAt).toLocaleString('zh-CN')}
            </p>
          ) : (
            <p>未找到编号为 {runId} 的回测，请从左侧列表重新选择。</p>
          )}
        </div>
        <div className={styles.resultsActions}>
          <button type="button" onClick={handlePlaybackNavigate} disabled={!selectedRun}>
            回放回测
          </button>
        </div>
      </section>
      {statusInfo ? (
        <div
          className={`${styles.statusBanner} ${
            statusInfo.tone === 'success'
              ? styles.statusBannerSuccess
              : statusInfo.tone === 'danger'
              ? styles.statusBannerDanger
              : statusInfo.tone === 'warning'
              ? styles.statusBannerWarning
              : styles.statusBannerInfo
          }`}
        >
          <p>{statusInfo.message}</p>
        </div>
      ) : null}
      <BacktestPerformanceSummary performance={performance} runStatus={selectedRun?.status ?? null} />
      <BacktestResultsCharts
        equityCurve={equityCurve}
        metrics={metrics}
        aggregates={metricAggregation.aggregates}
      />
      <BacktestArtifacts
        artifacts={artifacts}
        onDownload={download}
        onExportChart={handleExportChart}
        onExportCsv={handleExportCsv}
        exportState={exportState}
      />
      <BacktestMetrics
        metrics={metrics}
        aggregates={metricAggregation.aggregates}
        runStatus={selectedRun?.status ?? null}
        lastUpdatedAt={metricsUpdatedAt}
      />
    </div>
  );
}

export default BacktestRunResultsPage;
