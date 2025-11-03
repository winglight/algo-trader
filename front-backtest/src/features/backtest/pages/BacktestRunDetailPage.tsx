import { useEffect } from 'react';
import { useParams } from 'react-router-dom';
import BacktestAccountPanel from '../components/BacktestAccountPanel';
import BacktestMetrics from '../components/BacktestMetrics';
import BacktestRunLog from '../components/BacktestRunLog';
import styles from '../components/BacktestDashboard.module.css';
import { useBacktestLayoutContext } from './BacktestLayout';

export function BacktestRunDetailPage() {
  const { runId } = useParams<{ runId: string }>();
  const {
    selectedRunId,
    selectedRun,
    logs,
    metrics,
    account,
    stream,
    actions: { selectRun }
  } = useBacktestLayoutContext();

  useEffect(() => {
    if (runId && runId !== selectedRunId) {
      selectRun(runId);
    }
  }, [runId, selectRun, selectedRunId]);

  return (
    <div style={{ display: 'grid', gap: 16 }} data-testid="backtest-run-detail-page">
      <section>
        <h2>运行详情</h2>
        {selectedRun ? (
          <dl>
            <dt>任务名称</dt>
            <dd>{selectedRun.name || selectedRun.id}</dd>
            <dt>策略</dt>
            <dd>{selectedRun.strategyId}</dd>
            <dt>交易品种</dt>
            <dd>{selectedRun.symbol}</dd>
            <dt>时间框架</dt>
            <dd>{selectedRun.timeframe}</dd>
            <dt>状态</dt>
            <dd>{selectedRun.status}</dd>
            <dt>创建时间</dt>
            <dd>{new Date(selectedRun.createdAt).toLocaleString('zh-CN')}</dd>
            <dt>最近更新</dt>
            <dd>{new Date(selectedRun.updatedAt).toLocaleString('zh-CN')}</dd>
          </dl>
        ) : (
          <p>未找到编号为 {runId} 的回测，请从左侧列表重新选择。</p>
        )}
        <p>
          数据流状态：<strong>{stream.status}</strong>
        </p>
      </section>
      <div className={styles.split}>
        <BacktestRunLog entries={logs} />
        <div className={styles.row}>
          <BacktestAccountPanel snapshot={account} />
          <BacktestMetrics metrics={metrics} />
        </div>
      </div>
    </div>
  );
}

export default BacktestRunDetailPage;
