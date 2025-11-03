import { useCallback, useEffect, useMemo } from 'react';
import { NavLink, Outlet, useNavigate, useOutletContext } from 'react-router-dom';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  selectBacktestAccount,
  selectBacktestArtifacts,
  selectBacktestLogs,
  selectBacktestMetrics,
  selectBacktestRunById,
  selectBacktestRuns,
  selectBacktestRunsError,
  selectBacktestRunsStatus,
  selectBacktestSelectedRunId,
  selectBacktestRun as selectBacktestRunAction,
  refreshBacktestRuns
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
import BacktestRunList from '../components/BacktestRunList';
import { useBacktestStream } from '../hooks/useBacktestStream';
import type {
  BacktestAccountSnapshot,
  BacktestArtifactDescriptor,
  BacktestEquityPoint,
  BacktestFormValues,
  BacktestMetricPoint,
  BacktestRunLogEntry,
  BacktestRunSummary,
  BacktestStreamState
} from '../types';
import styles from './BacktestLayout.module.css';

export interface BacktestLayoutContextValue {
  runs: BacktestRunSummary[];
  runsStatus: 'idle' | 'loading' | 'succeeded' | 'failed';
  runsError?: string;
  selectedRunId: string | null;
  selectedRun: BacktestRunSummary | null;
  logs: BacktestRunLogEntry[];
  metrics: BacktestMetricPoint[];
  account: BacktestAccountSnapshot | null;
  artifacts: BacktestArtifactDescriptor[];
  equityCurve: BacktestEquityPoint[];
  stream: BacktestStreamState;
  actions: {
    selectRun: (runId: string | null) => void;
    refreshRuns: () => void;
    submit: (values: BacktestFormValues) => void;
    pause: () => void;
    resume: () => void;
    cancel: () => void;
    download: (artifact: BacktestArtifactDescriptor) => void;
  };
}

export function useBacktestLayoutContext(): BacktestLayoutContextValue {
  return useOutletContext<BacktestLayoutContextValue>();
}

const navClassName = ({ isActive }: { isActive: boolean }) =>
  isActive ? `${styles.navLink} ${styles.navLinkActive}` : styles.navLink;

export function BacktestLayout() {
  const dispatch = useAppDispatch();
  const navigate = useNavigate();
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
  const runsStatus = useAppSelector(selectBacktestRunsStatus);
  const runsError = useAppSelector(selectBacktestRunsError);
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
      return [] as BacktestEquityPoint[];
    }
    if (account.equityCurve?.length) {
      return account.equityCurve;
    }
    const points: BacktestEquityPoint[] = [];
    const now = Date.now();
    for (let i = 0; i < 10; i += 1) {
      points.push({
        timestamp: new Date(now - (10 - i) * 60_000).toISOString(),
        value: account.balance
      });
    }
    return points;
  }, [account]);

  const selectRun = useCallback(
    (runId: string | null) => {
      dispatch(selectBacktestRunAction(runId));
    },
    [dispatch]
  );

  const handleRefreshRuns = useCallback(() => {
    dispatch(refreshBacktestRuns());
    void dispatch(loadBacktestRuns());
  }, [dispatch]);

  const handleSubmit = useCallback(
    (values: BacktestFormValues) => {
      void dispatch(startBacktestRun(values));
      navigate('/backtest/overview');
    },
    [dispatch, navigate]
  );

  const handlePause = useCallback(() => {
    if (!selectedRunId) return;
    void dispatch(pauseBacktestRunThunk(selectedRunId));
  }, [dispatch, selectedRunId]);

  const handleResume = useCallback(() => {
    if (!selectedRunId) return;
    void dispatch(resumeBacktestRunThunk(selectedRunId));
  }, [dispatch, selectedRunId]);

  const handleCancel = useCallback(() => {
    if (!selectedRunId) return;
    void dispatch(cancelBacktestRunThunk(selectedRunId));
  }, [dispatch, selectedRunId]);

  const handleDownload = useCallback(
    (artifact: BacktestArtifactDescriptor) => {
      if (!selectedRunId) {
        return;
      }
      void dispatch(
        downloadBacktestArtifactThunk({ runId: selectedRunId, artifactId: artifact.id })
      );
    },
    [dispatch, selectedRunId]
  );

  const handleRunSelect = useCallback(
    (runId: string) => {
      selectRun(runId);
      navigate(`/backtest/runs/${runId}`);
    },
    [navigate, selectRun]
  );

  const contextValue = useMemo<BacktestLayoutContextValue>(
    () => ({
      runs,
      runsStatus,
      runsError,
      selectedRunId,
      selectedRun,
      logs,
      metrics,
      account,
      artifacts,
      equityCurve,
      stream,
      actions: {
        selectRun,
        refreshRuns: handleRefreshRuns,
        submit: handleSubmit,
        pause: handlePause,
        resume: handleResume,
        cancel: handleCancel,
        download: handleDownload
      }
    }),
    [
      runs,
      runsStatus,
      runsError,
      selectedRunId,
      selectedRun,
      logs,
      metrics,
      account,
      artifacts,
      equityCurve,
      stream,
      selectRun,
      handleRefreshRuns,
      handleSubmit,
      handlePause,
      handleResume,
      handleCancel,
      handleDownload
    ]
  );

  return (
    <div className={styles.layout} data-testid="backtest-layout">
      <header className={styles.header}>
        <div className={styles.brand}>
          <h1>回测中心</h1>
          <p>管理策略回测、实时追踪执行与下载结果产物。</p>
        </div>
        <nav className={styles.nav} aria-label="回测导航">
          <NavLink to="/backtest/overview" className={navClassName} end>
            概览
          </NavLink>
          <NavLink to="/backtest/new" className={navClassName}>
            新建回测
          </NavLink>
          {selectedRunId ? (
            <>
              <NavLink to={`/backtest/runs/${selectedRunId}`} className={navClassName}>
                运行详情
              </NavLink>
              <NavLink
                to={`/backtest/runs/${selectedRunId}/results`}
                className={navClassName}
              >
                运行结果
              </NavLink>
            </>
          ) : null}
        </nav>
      </header>
      <div className={styles.body}>
        <aside className={styles.sidebar}>
          <div className={styles.sidebarActions}>
            <NavLink to="/backtest/new">+ 新建</NavLink>
          </div>
          <BacktestRunList runs={runs} selectedRunId={selectedRunId} onSelect={handleRunSelect} />
        </aside>
        <main className={styles.main}>
          <Outlet context={contextValue} />
        </main>
      </div>
    </div>
  );
}

export default BacktestLayout;
