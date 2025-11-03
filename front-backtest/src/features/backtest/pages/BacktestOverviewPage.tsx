import { useCallback, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import clsx from 'clsx';
import { DataTable, PanelCard, type DataTableColumn } from '@ui-kit';
import BacktestAccountPanel from '../components/BacktestAccountPanel';
import BacktestArtifacts from '../components/BacktestArtifacts';
import BacktestChart from '../components/BacktestChart';
import BacktestControls from '../components/BacktestControls';
import BacktestMetrics from '../components/BacktestMetrics';
import BacktestRunLog from '../components/BacktestRunLog';
import styles from '../components/BacktestDashboard.module.css';
import { useBacktestLayoutContext } from './BacktestLayout';
import type { BacktestRunStatus, BacktestRunSummary } from '../types';

const STATUS_LABELS: Record<BacktestRunStatus, string> = {
  pending: '排队',
  running: '运行中',
  paused: '已暂停',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消'
};

const STATUS_CLASSNAMES: Record<BacktestRunStatus, string> = {
  pending: styles.statusPending,
  running: styles.statusRunning,
  paused: styles.statusPaused,
  completed: styles.statusCompleted,
  failed: styles.statusFailed,
  cancelled: styles.statusCancelled
};

const STATUS_ORDER: BacktestRunStatus[] = [
  'pending',
  'running',
  'paused',
  'completed',
  'failed',
  'cancelled'
];

const getName = (run: BacktestRunSummary): string => run.name?.trim() || run.id;

export function BacktestOverviewPage() {
  const {
    runs,
    runsStatus,
    runsError,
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
  const navigate = useNavigate();

  const isLoading = runsStatus === 'loading';

  const statusFilters = useMemo(
    () =>
      STATUS_ORDER.filter((status) => runs.some((run) => run.status === status)).map((status) => ({
        label: STATUS_LABELS[status],
        value: status
      })),
    [runs]
  );

  const uniqueValues = useCallback((values: string[]) => {
    return Array.from(new Set(values)).filter((value) => value);
  }, []);

  const strategyFilters = useMemo(() => {
    const options = uniqueValues(runs.map((run) => run.strategyId));
    return options.length > 1 ? options.map((value) => ({ label: value, value })) : [];
  }, [runs, uniqueValues]);

  const symbolFilters = useMemo(() => {
    const options = uniqueValues(runs.map((run) => run.symbol));
    return options.length > 1 ? options.map((value) => ({ label: value, value })) : [];
  }, [runs, uniqueValues]);

  const timeframeFilters = useMemo(() => {
    const options = uniqueValues(runs.map((run) => run.timeframe));
    return options.length > 1 ? options.map((value) => ({ label: value, value })) : [];
  }, [runs, uniqueValues]);

  const columns = useMemo<DataTableColumn<BacktestRunSummary>[]>(
    () => [
      {
        key: 'name',
        title: '名称',
        dataIndex: 'name',
        sorter: (a, b) => getName(a).localeCompare(getName(b), 'zh-CN'),
        render: (value, record) => value?.toString().trim() || record.id
      },
      {
        key: 'strategyId',
        title: '策略',
        dataIndex: 'strategyId',
        sorter: (a, b) => a.strategyId.localeCompare(b.strategyId, 'zh-CN'),
        filters: strategyFilters.length ? strategyFilters : undefined,
        onFilter: (record, filterValue) => record.strategyId === filterValue
      },
      {
        key: 'symbol',
        title: '交易对',
        dataIndex: 'symbol',
        sorter: (a, b) => a.symbol.localeCompare(b.symbol, 'zh-CN'),
        filters: symbolFilters.length ? symbolFilters : undefined,
        onFilter: (record, filterValue) => record.symbol === filterValue
      },
      {
        key: 'timeframe',
        title: '周期',
        dataIndex: 'timeframe',
        sorter: (a, b) => a.timeframe.localeCompare(b.timeframe, 'zh-CN'),
        filters: timeframeFilters.length ? timeframeFilters : undefined,
        onFilter: (record, filterValue) => record.timeframe === filterValue,
        align: 'center'
      },
      {
        key: 'status',
        title: '状态',
        dataIndex: 'status',
        sorter: (a, b) => STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(b.status),
        filters: statusFilters.length ? statusFilters : undefined,
        onFilter: (record, filterValue) => record.status === filterValue,
        align: 'center',
        render: (value) => {
          const status = (value as BacktestRunStatus) ?? 'pending';
          return (
            <span className={clsx(styles.statusBadge, STATUS_CLASSNAMES[status])}>
              {STATUS_LABELS[status] ?? status}
            </span>
          );
        }
      },
      {
        key: 'updatedAt',
        title: '最近更新',
        dataIndex: 'updatedAt',
        sorter: (a, b) => new Date(a.updatedAt).getTime() - new Date(b.updatedAt).getTime(),
        align: 'right',
        render: (value) => (value ? new Date(String(value)).toLocaleString('zh-CN') : '—')
      }
    ],
    [statusFilters, strategyFilters, symbolFilters, timeframeFilters]
  );

  const handleRefresh = useCallback(() => {
    actions.refreshRuns();
  }, [actions]);

  const handleRowClick = useCallback(
    (run: BacktestRunSummary) => {
      if (!run?.id) {
        return;
      }
      actions.selectRun(run.id);
      navigate(`/backtest/runs/${run.id}`);
    },
    [actions, navigate]
  );

  return (
    <div style={{ display: 'grid', gap: 16 }} data-testid="backtest-overview-page">
      <PanelCard
        title="回测任务列表"
        actions={[
          {
            label: '刷新',
            onClick: handleRefresh,
            disabled: isLoading
          }
        ]}
        dense
        className={styles.tablePanel}
      >
        {runsError ? <div className={styles.errorAlert}>{runsError}</div> : null}
        <DataTable
          columns={columns}
          dataSource={runs}
          rowKey={(run) => run.id}
          loading={isLoading}
          emptyText="暂无回测任务"
          selectedRowKey={selectedRunId}
          onRowClick={handleRowClick}
          defaultPageSize={10}
          pageSizeOptions={[5, 10, 20, 50]}
        />
      </PanelCard>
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
