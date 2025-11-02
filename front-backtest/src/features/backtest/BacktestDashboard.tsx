import { useEffect, useMemo } from 'react';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  selectBacktestAccount,
  selectBacktestArtifacts,
  selectBacktestLogs,
  selectBacktestMetrics,
  selectBacktestRunById,
  selectBacktestRuns,
  selectBacktestSelectedRunId,
  selectBacktestRun as selectBacktestRunAction
} from '@store/slices/backtestSlice';
import {
  cancelBacktestRunThunk,
  downloadBacktestArtifactThunk,
  fetchBacktestHistoryThunk,
  loadBacktestRuns,
  pauseBacktestRunThunk,
  resumeBacktestRunThunk,
  startBacktestRun
} from '@store/thunks/backtest';
import type { BacktestArtifactDescriptor, BacktestFormValues } from './types';
import BacktestForm from './components/BacktestForm';
import BacktestChart from './components/BacktestChart';
import BacktestAccountPanel from './components/BacktestAccountPanel';
import BacktestMetrics from './components/BacktestMetrics';
import BacktestRunLog from './components/BacktestRunLog';
import BacktestRunList from './components/BacktestRunList';
import BacktestArtifacts from './components/BacktestArtifacts';
import BacktestControls from './components/BacktestControls';
import styles from './components/BacktestDashboard.module.css';
import { useBacktestStream } from './hooks/useBacktestStream';

export function BacktestDashboard() {
  const dispatch = useAppDispatch();
  const runs = useAppSelector(selectBacktestRuns);
  const selectedRunId = useAppSelector(selectBacktestSelectedRunId);
  const selectedRun = useAppSelector((state) =>
    selectedRunId ? selectBacktestRunById(state, selectedRunId) : null
  );
  const logs = useAppSelector((state) =>
    selectedRunId ? selectBacktestLogs(state, selectedRunId) : []
  );
  const metrics = useAppSelector((state) =>
    selectedRunId ? selectBacktestMetrics(state, selectedRunId) : []
  );
  const account = useAppSelector((state) =>
    selectedRunId ? selectBacktestAccount(state, selectedRunId) : null
  );
  const artifacts = useAppSelector((state) =>
    selectedRunId ? selectBacktestArtifacts(state, selectedRunId) : []
  );
  const runsStatus = useAppSelector((state) => state.backtest.runsStatus);
  const stream = useBacktestStream(selectedRunId);

  useEffect(() => {
    if (runsStatus === 'idle') {
      void dispatch(loadBacktestRuns());
    }
  }, [dispatch, runsStatus]);

  useEffect(() => {
    if (!selectedRunId) {
      return;
    }
    if (!logs.length || !metrics.length || !account || !artifacts.length) {
      void dispatch(fetchBacktestHistoryThunk(selectedRunId));
    }
  }, [dispatch, selectedRunId, logs.length, metrics.length, account, artifacts.length]);

  const equityCurve = useMemo(() => {
    if (!account) {
      return [] as { timestamp: string; value: number }[];
    }
    if (account.equityCurve?.length) {
      return account.equityCurve;
    }
    const points = [] as { timestamp: string; value: number }[];
    const now = Date.now();
    for (let i = 0; i < 10; i += 1) {
      points.push({ timestamp: new Date(now - (10 - i) * 60_000).toISOString(), value: account.balance });
    }
    return points;
  }, [account]);

  const handleSubmit = (values: BacktestFormValues) => {
    void dispatch(startBacktestRun(values));
  };

  const handlePause = () => {
    if (!selectedRunId) return;
    void dispatch(pauseBacktestRunThunk(selectedRunId));
  };

  const handleResume = () => {
    if (!selectedRunId) return;
    void dispatch(resumeBacktestRunThunk(selectedRunId));
  };

  const handleCancel = () => {
    if (!selectedRunId) return;
    void dispatch(cancelBacktestRunThunk(selectedRunId));
  };

  const handleSelect = (runId: string) => {
    dispatch(selectBacktestRunAction(runId));
  };

  const handleDownload = (artifact: BacktestArtifactDescriptor) => {
    if (!selectedRunId) {
      return;
    }
    void dispatch(downloadBacktestArtifactThunk({ runId: selectedRunId, artifactId: artifact.id }));
  };

  return (
    <div className={styles.dashboard} data-testid="backtest-dashboard">
      <section className={styles.sidebar}>
        <BacktestForm onSubmit={handleSubmit} disabled={runsStatus === 'loading'} />
        <BacktestRunList runs={runs} selectedRunId={selectedRunId} onSelect={handleSelect} />
      </section>
      <section className={styles.main}>
        <BacktestChart equityCurve={equityCurve} status={selectedRun?.status ?? null} />
        <div className={styles.row}>
          <BacktestControls
            status={selectedRun?.status ?? null}
            onPause={handlePause}
            onResume={handleResume}
            onCancel={handleCancel}
            disabled={!selectedRunId}
          />
          <div>
            <h3>数据流状态</h3>
            <p>WebSocket：{stream.status}</p>
            <p>最后心跳：{stream.lastHeartbeatAt ? new Date(stream.lastHeartbeatAt).toLocaleTimeString('zh-CN') : '—'}</p>
          </div>
        </div>
        <div className={styles.split}>
          <BacktestRunLog entries={logs} />
          <div className={styles.row}>
            <BacktestAccountPanel snapshot={account} />
            <BacktestMetrics metrics={metrics} />
            <BacktestArtifacts artifacts={artifacts} onDownload={handleDownload} />
          </div>
        </div>
      </section>
    </div>
  );
}

export default BacktestDashboard;