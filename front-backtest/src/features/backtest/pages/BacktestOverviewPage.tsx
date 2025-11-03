import BacktestAccountPanel from '../components/BacktestAccountPanel';
import BacktestArtifacts from '../components/BacktestArtifacts';
import BacktestChart from '../components/BacktestChart';
import BacktestControls from '../components/BacktestControls';
import BacktestMetrics from '../components/BacktestMetrics';
import BacktestRunLog from '../components/BacktestRunLog';
import styles from '../components/BacktestDashboard.module.css';
import { useBacktestLayoutContext } from './BacktestLayout';

export function BacktestOverviewPage() {
  const {
    selectedRun,
    selectedRunId,
    equityCurve,
    logs,
    metrics,
    account,
    artifacts,
    stream,
    actions
  } = useBacktestLayoutContext();

  return (
    <div style={{ display: 'grid', gap: 16 }} data-testid="backtest-overview-page">
      <BacktestChart equityCurve={equityCurve} status={selectedRun?.status ?? null} />
      <div className={styles.row}>
        <BacktestControls
          status={selectedRun?.status ?? null}
          onPause={actions.pause}
          onResume={actions.resume}
          onCancel={actions.cancel}
          disabled={!selectedRunId}
        />
        <div>
          <h3>数据流状态</h3>
          <p>
            WebSocket：<strong>{stream.status}</strong>
          </p>
          <p>
            最后心跳：{' '}
            {stream.lastHeartbeatAt
              ? new Date(stream.lastHeartbeatAt).toLocaleTimeString('zh-CN')
              : '—'}
          </p>
        </div>
      </div>
      <div className={styles.split}>
        <BacktestRunLog entries={logs} />
        <div className={styles.row}>
          <BacktestAccountPanel snapshot={account} />
          <BacktestMetrics metrics={metrics} />
          <BacktestArtifacts artifacts={artifacts} onDownload={actions.download} />
        </div>
      </div>
    </div>
  );
}

export default BacktestOverviewPage;
