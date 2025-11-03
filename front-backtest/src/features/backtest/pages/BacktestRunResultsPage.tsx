import { useEffect } from 'react';
import { useParams } from 'react-router-dom';
import BacktestArtifacts from '../components/BacktestArtifacts';
import BacktestMetrics from '../components/BacktestMetrics';
import styles from '../components/BacktestDashboard.module.css';
import { useBacktestLayoutContext } from './BacktestLayout';

export function BacktestRunResultsPage() {
  const { runId } = useParams<{ runId: string }>();
  const {
    selectedRunId,
    selectedRun,
    metrics,
    artifacts,
    actions: { selectRun, download }
  } = useBacktestLayoutContext();

  useEffect(() => {
    if (runId && runId !== selectedRunId) {
      selectRun(runId);
    }
  }, [runId, selectRun, selectedRunId]);

  return (
    <div style={{ display: 'grid', gap: 16 }} data-testid="backtest-run-results-page">
      <section>
        <h2>运行结果</h2>
        {selectedRun ? (
          <p>
            {selectedRun.name || selectedRun.id} · 状态：{selectedRun.status} · 最后更新时间：
            {new Date(selectedRun.updatedAt).toLocaleString('zh-CN')}
          </p>
        ) : (
          <p>未找到编号为 {runId} 的回测，请从左侧列表重新选择。</p>
        )}
      </section>
      <BacktestArtifacts artifacts={artifacts} onDownload={download} />
      <div className={styles.row}>
        <BacktestMetrics metrics={metrics} />
      </div>
    </div>
  );
}

export default BacktestRunResultsPage;
