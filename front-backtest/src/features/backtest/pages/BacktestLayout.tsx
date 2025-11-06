import { useCallback, useEffect, useMemo } from 'react';
import { NavLink, Outlet, useLocation, useNavigate, useOutletContext } from 'react-router-dom';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import {
  selectBacktestAccount,
  selectBacktestAccountSnapshots,
  selectBacktestArtifacts,
  selectBacktestMetricAggregates,
  selectBacktestEquityCurve,
  selectBacktestLogs,
  selectBacktestMetrics,
  selectBacktestPerformanceStats,
  selectBacktestPlayback,
  selectBacktestPriceBars,
  selectBacktestRunById,
  selectBacktestRuns,
  selectBacktestRunsError,
  selectBacktestRunsStatus,
  selectBacktestSelectedRunId,
  selectBacktestRun as selectBacktestRunAction,
  refreshBacktestRuns,
  seekPlayback,
  setPlaybackMode,
  setPlaybackStatus,
  stepPlayback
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
  BacktestMetricAggregationResult,
  BacktestMetricPoint,
  BacktestPerformanceStats,
  BacktestPlaybackState,
  BacktestPriceBar,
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
  metricAggregation: BacktestMetricAggregationResult;
  performance: BacktestPerformanceStats | null;
  account: BacktestAccountSnapshot | null;
  artifacts: BacktestArtifactDescriptor[];
  equityCurve: BacktestEquityPoint[];
  priceBars: BacktestPriceBar[];
  accountSnapshots: BacktestAccountSnapshot[];
  playback: BacktestPlaybackState;
  stream: BacktestStreamState;
  actions: {
    selectRun: (runId: string | null) => void;
    refreshRuns: () => void;
    submit: (values: BacktestFormValues) => void;
    pause: () => void;
    resume: () => void;
    cancel: () => void;
    download: (artifact: BacktestArtifactDescriptor) => void;
    playbackPlay: () => void;
    playbackPause: () => void;
    playbackStop: () => void;
    playbackStep: (step: number) => void;
    playbackSeekTo: (timestamp: string) => void;
  };
}

export function useBacktestLayoutContext(): BacktestLayoutContextValue {
  return useOutletContext<BacktestLayoutContextValue>();
}

const navClassName = ({ isActive }: { isActive: boolean }) =>
  isActive ? `${styles.navLink} ${styles.navLinkActive}` : styles.navLink;

const EMPTY_METRIC_AGGREGATION: BacktestMetricAggregationResult = {
  latest: [],
  aggregates: []
};

export function BacktestLayout() {
  const dispatch = useAppDispatch();
  const navigate = useNavigate();
  const location = useLocation();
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
  const metricAggregation = useAppSelector((state) =>
    selectedRunId ? selectBacktestMetricAggregates(state, selectedRunId) : EMPTY_METRIC_AGGREGATION
  );
  const performance = useAppSelector((state) =>
    selectedRunId ? selectBacktestPerformanceStats(state, selectedRunId) : null
  );
  const account = useAppSelector((state) =>
    selectedRunId ? selectBacktestAccount(state, selectedRunId) : null
  );
  const artifacts = useAppSelector((state) =>
    selectedRunId ? selectBacktestArtifacts(state, selectedRunId) : []
  );
  const priceBarsRaw = useAppSelector((state) =>
    selectedRunId ? selectBacktestPriceBars(state, selectedRunId) : []
  );
  const equityRaw = useAppSelector((state) =>
    selectedRunId ? selectBacktestEquityCurve(state, selectedRunId) : []
  );
  const accountSnapshots = useAppSelector((state) =>
    selectedRunId ? selectBacktestAccountSnapshots(state, selectedRunId) : []
  );
  const runsStatus = useAppSelector(selectBacktestRunsStatus);
  const runsError = useAppSelector(selectBacktestRunsError);
  const stream = useBacktestStream(selectedRunId);
  const playback = useAppSelector(selectBacktestPlayback);
  const pathname = location.pathname.endsWith('/') && location.pathname.length > 1
    ? location.pathname.slice(0, -1)
    : location.pathname;
  const isNewRoute = pathname === '/backtest/new';
  const isRunScopedRoute = pathname.startsWith('/backtest/runs/');
  const showEmptyState = !selectedRunId && isRunScopedRoute;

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

  useEffect(() => {
    if (
      playback.mode !== 'playback' ||
      playback.status !== 'playing' ||
      playback.runId !== selectedRunId ||
      !playback.timeline.length
    ) {
      return;
    }
    const interval = window.setInterval(() => {
      dispatch(stepPlayback(1));
    }, 1000);
    return () => {
      window.clearInterval(interval);
    };
  }, [dispatch, playback.mode, playback.status, playback.runId, playback.timeline.length, selectedRunId]);

  const playbackActiveTimestamp =
    playback.mode === 'playback' && playback.runId === selectedRunId
      ? playback.cursorTimestamp
      : null;

  const equityCurve = useMemo(() => {
    if (equityRaw.length) {
      if (!playbackActiveTimestamp) {
        return equityRaw;
      }
      const cutoff = Date.parse(playbackActiveTimestamp);
      if (!Number.isFinite(cutoff)) {
        return equityRaw;
      }
      return equityRaw.filter((point) => {
        const ts = Date.parse(point.timestamp);
        return Number.isFinite(ts) ? ts <= cutoff : true;
      });
    }
    if (!account) {
      return [] as BacktestEquityPoint[];
    }
    if (account.equityCurve?.length) {
      return account.equityCurve;
    }
    const fallback: BacktestEquityPoint[] = [];
    const now = Date.now();
    for (let i = 0; i < 10; i += 1) {
      fallback.push({
        timestamp: new Date(now - (10 - i) * 60_000).toISOString(),
        value: account.balance
      });
    }
    return fallback;
  }, [account, equityRaw, playbackActiveTimestamp]);

  const priceBars = useMemo(() => {
    if (!priceBarsRaw.length) {
      return priceBarsRaw;
    }
    if (!playbackActiveTimestamp) {
      return priceBarsRaw;
    }
    const cutoff = Date.parse(playbackActiveTimestamp);
    if (!Number.isFinite(cutoff)) {
      return priceBarsRaw;
    }
    return priceBarsRaw.filter((bar) => {
      const ts = Date.parse(bar.timestamp);
      return Number.isFinite(ts) ? ts <= cutoff : true;
    });
  }, [playbackActiveTimestamp, priceBarsRaw]);

  const displayAccount = useMemo(() => {
    if (playback.mode === 'playback' && playback.runId === selectedRunId) {
      if (playback.currentAccount) {
        return playback.currentAccount;
      }
      if (playback.cursorTimestamp) {
        const cutoff = Date.parse(playback.cursorTimestamp);
        if (Number.isFinite(cutoff)) {
          let candidate: BacktestAccountSnapshot | null = null;
          for (const snapshot of accountSnapshots) {
            const ts = Date.parse(snapshot.timestamp);
            if (Number.isFinite(ts) && ts <= cutoff) {
              candidate = snapshot;
            }
          }
          if (candidate) {
            return candidate;
          }
        }
      }
    }
    return account;
  }, [account, accountSnapshots, playback, selectedRunId]);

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

  const handlePlaybackPlay = useCallback(() => {
    if (!selectedRunId || !playback.timeline.length) {
      return;
    }
    dispatch(setPlaybackMode('playback'));
    dispatch(setPlaybackStatus('playing'));
  }, [dispatch, playback.timeline.length, selectedRunId]);

  const handlePlaybackPause = useCallback(() => {
    if (!selectedRunId) {
      return;
    }
    dispatch(setPlaybackStatus('paused'));
  }, [dispatch, selectedRunId]);

  const handlePlaybackStop = useCallback(() => {
    dispatch(setPlaybackStatus('idle'));
    dispatch(setPlaybackMode('realtime'));
  }, [dispatch]);

  const handlePlaybackStep = useCallback(
    (step: number) => {
      if (!selectedRunId || !playback.timeline.length) {
        return;
      }
      dispatch(setPlaybackMode('playback'));
      dispatch(stepPlayback(step));
      if (playback.status === 'idle') {
        dispatch(setPlaybackStatus('paused'));
      }
    },
    [dispatch, playback.status, playback.timeline.length, selectedRunId]
  );

  const handlePlaybackSeekTo = useCallback(
    (timestamp: string) => {
      if (!timestamp || !playback.timeline.length) {
        return;
      }
      dispatch(setPlaybackMode('playback'));
      dispatch(seekPlayback({ timestamp }));
      if (playback.status === 'idle') {
        dispatch(setPlaybackStatus('paused'));
      }
    },
    [dispatch, playback.status, playback.timeline.length]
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
      metricAggregation,
      performance,
      account: displayAccount,
      priceBars,
      accountSnapshots,
      artifacts,
      equityCurve,
      playback,
      stream,
      actions: {
        selectRun,
        refreshRuns: handleRefreshRuns,
        submit: handleSubmit,
        pause: handlePause,
        resume: handleResume,
        cancel: handleCancel,
        download: handleDownload,
        playbackPlay: handlePlaybackPlay,
        playbackPause: handlePlaybackPause,
        playbackStop: handlePlaybackStop,
        playbackStep: handlePlaybackStep,
        playbackSeekTo: handlePlaybackSeekTo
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
      metricAggregation,
      performance,
      displayAccount,
      priceBars,
      accountSnapshots,
      artifacts,
      equityCurve,
      playback,
      stream,
      selectRun,
      handleRefreshRuns,
      handleSubmit,
      handlePause,
      handleResume,
      handleCancel,
      handleDownload,
      handlePlaybackPlay,
      handlePlaybackPause,
      handlePlaybackStop,
      handlePlaybackStep,
      handlePlaybackSeekTo
    ]
  );

  const outletElement = <Outlet context={contextValue} />;
  const showOverlay = false;
  const showBaseOutlet = !showOverlay && !showEmptyState;
  const baseContent = showEmptyState ? (
    <div className={styles.mainEmpty} data-testid="backtest-empty-state">
      <div>
        <h2>请选择回测任务</h2>
        <p>从左侧列表选择一个回测以查看运行详情或结果。</p>
      </div>
    </div>
  ) : showBaseOutlet ? (
    outletElement
  ) : (
    <div className={styles.mainPlaceholder} aria-hidden="true" />
  );

  const sidebarLinkClassName = ({ isActive }: { isActive: boolean }) =>
    isActive ? `${styles.sidebarLink} ${styles.sidebarLinkActive}` : styles.sidebarLink;

  const creationState = useMemo(
    () => ({
      from: pathname,
      strategyId: selectedRun?.strategyId,
      symbol: selectedRun?.symbol
    }),
    [pathname, selectedRun?.strategyId, selectedRun?.symbol]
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
          <NavLink to="/backtest/new" className={navClassName} state={creationState}>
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
            <NavLink to="/backtest/new" className={sidebarLinkClassName} state={creationState}>
              + 新建
            </NavLink>
          </div>
          <div className={styles.sidebarScroll}>
            <BacktestRunList
              runs={runs}
              selectedRunId={selectedRunId}
              onSelect={handleRunSelect}
            />
          </div>
        </aside>
        <main className={styles.main}>
          <div className={styles.mainContent}>{baseContent}</div>
          {showOverlay ? (
            <div className={styles.mainOverlay} role="dialog" aria-modal="true">
              <div className={styles.mainOverlayCard}>{outletElement}</div>
            </div>
          ) : null}
        </main>
      </div>
    </div>
  );
}

export default BacktestLayout;
