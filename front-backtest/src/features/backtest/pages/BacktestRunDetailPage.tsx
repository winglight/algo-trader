import { useEffect } from 'react';
import { useParams } from 'react-router-dom';
import BacktestAccountPanel from '../components/BacktestAccountPanel';
import BacktestChart from '../components/BacktestChart';
import BacktestControls from '../components/BacktestControls';
import BacktestMetrics from '../components/BacktestMetrics';
import BacktestRunLog from '../components/BacktestRunLog';
import styles from '../components/BacktestDashboard.module.css';
import { useBacktestLayoutContext } from './BacktestLayout';

const PLAYBACK_STATUS_LABELS = {
  idle: '实时',
  loading: '加载中',
  ready: '待播放',
  playing: '播放中',
  paused: '已暂停',
  ended: '已结束'
} as const;

export function BacktestRunDetailPage() {
  const { runId } = useParams<{ runId: string }>();
  const {
    selectedRunId,
    selectedRun,
    equityCurve,
    priceBars,
    logs,
    metrics,
    metricAggregation,
    performance,
    account,
    playback,
    stream,
    actions
  } = useBacktestLayoutContext();

  useEffect(() => {
    if (runId && runId !== selectedRunId) {
      actions.selectRun(runId);
    }
  }, [actions, runId, selectedRunId]);

  const hasPlayback = playback.timeline.length > 0;
  const chartLoading = playback.status === 'loading' && playback.runId === selectedRunId;
  const playbackActiveTimestamp =
    playback.runId === selectedRunId && playback.mode === 'playback'
      ? playback.cursorTimestamp
      : null;
  const playbackError = playback.runId === selectedRunId ? playback.error : undefined;

  const playbackStatusLabel = PLAYBACK_STATUS_LABELS[playback.status] ?? playback.status;

  const metricsUpdatedAt = performance?.lastUpdatedAt
    ?? (metrics.length ? metrics[metrics.length - 1].timestamp : null);

  return (
    <div style={{ display: 'grid', gap: 16 }} data-testid="backtest-run-detail-page">
      <BacktestChart
        priceBars={priceBars}
        equityCurve={equityCurve}
        status={selectedRun?.status ?? null}
        playbackMode={playback.mode}
        playbackStatus={playback.status}
        activeTimestamp={playbackActiveTimestamp}
        streamStatus={stream.status}
        hasPlayback={hasPlayback}
        isLoading={chartLoading}
        error={playbackError}
        onSeek={actions.playbackSeekTo}
      />
      <div className={styles.row}>
        <BacktestControls
          status={selectedRun?.status ?? null}
          playbackStatus={playback.status}
          hasPlayback={hasPlayback}
          onPause={actions.pause}
          onResume={actions.resume}
          onCancel={actions.cancel}
          onPlaybackPlay={actions.playbackPlay}
          onPlaybackPause={actions.playbackPause}
          onPlaybackStop={actions.playbackStop}
          onPlaybackStep={actions.playbackStep}
          disabled={!selectedRunId}
        />
        <div>
          <h3>连接状态</h3>
          <p>
            数据流：<strong>{stream.status}</strong>
          </p>
          <p>
            回放：<strong>{playbackStatusLabel}</strong>
          </p>
          <p>
            最后心跳：{' '}
            {stream.lastHeartbeatAt
              ? new Date(stream.lastHeartbeatAt).toLocaleTimeString('zh-CN')
              : '—'}
          </p>
          {playbackActiveTimestamp ? (
            <p>
              回放时间：<strong>{new Date(playbackActiveTimestamp).toLocaleString('zh-CN')}</strong>
            </p>
          ) : null}
        </div>
      </div>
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
          <BacktestAccountPanel
            snapshot={account}
            mode={playback.mode}
            playbackStatus={playback.status}
            activeTimestamp={playbackActiveTimestamp}
            isLoading={chartLoading}
          />
          <BacktestMetrics
            metrics={metrics}
            aggregates={metricAggregation.aggregates}
            runStatus={selectedRun?.status ?? null}
            lastUpdatedAt={metricsUpdatedAt}
          />
        </div>
      </div>
    </div>
  );
}

export default BacktestRunDetailPage;
