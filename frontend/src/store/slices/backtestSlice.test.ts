import reducer, { handleStreamEvent, setBacktestRuns } from './backtestSlice.js';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const createInitialState = () => reducer(undefined, { type: '@@INIT' });

const baseRun = {
  id: 'run-1',
  name: '策略回测',
  strategyId: 'strategy-1',
  symbol: 'ESU4',
  timeframe: '1h',
  status: 'running' as const,
  createdAt: '2024-05-01T00:00:00.000Z',
  updatedAt: '2024-05-01T00:00:00.000Z'
};

const stateWithRun = reducer(createInitialState(), setBacktestRuns([baseRun]));

const historyEvent = {
  runId: 'run-1',
  type: 'history' as const,
  payload: {
    run: baseRun,
    logs: [
      {
        id: 'log-1',
        timestamp: '2024-05-01T00:00:01.000Z',
        level: 'info' as const,
        message: '回测启动'
      }
    ],
    metrics: [
      { metric: 'equity', timestamp: '2024-05-01T00:00:01.000Z', value: 100_000 }
    ],
    account: {
      timestamp: '2024-05-01T00:00:01.000Z',
      balance: 100_000,
      equityCurve: [{ timestamp: '2024-05-01T00:00:01.000Z', value: 100_000 }]
    },
    artifacts: [
      {
        id: 'artifact-1',
        name: '报告',
        type: 'application/pdf',
        createdAt: '2024-05-01T00:10:00.000Z'
      }
    ]
  },
  receivedAt: Date.now()
};

const afterHistory = reducer(stateWithRun, handleStreamEvent(historyEvent));

const logs = afterHistory.logsByRun['run-1'];
assert(logs.length === 1, '历史日志应写入状态树');
assert(logs[0].message === '回测启动', '日志消息应被保留');

const metrics = afterHistory.metricsByRun['run-1'];
assert(metrics.length === 1, '历史指标应写入状态树');

const account = afterHistory.accountByRun['run-1'];
assert(account?.balance === 100_000, '账户快照应写入状态树');

const artifacts = afterHistory.artifactsByRun['run-1'];
assert(artifacts.length === 1 && artifacts[0].id === 'artifact-1', '历史导出应写入状态树');

const logEvent = {
  runId: 'run-1',
  type: 'log' as const,
  payload: {
    id: 'log-2',
    timestamp: '2024-05-01T00:00:05.000Z',
    level: 'info',
    message: '处理K线'
  },
  receivedAt: Date.now()
};

const afterLog = reducer(afterHistory, handleStreamEvent(logEvent));
assert(afterLog.logsByRun['run-1'].length === 2, '实时日志事件应追加到状态树');

const metricEvent = {
  runId: 'run-1',
  type: 'metric' as const,
  payload: {
    metric: 'equity',
    timestamp: '2024-05-01T00:00:10.000Z',
    value: 100500
  },
  receivedAt: Date.now()
};

const afterMetric = reducer(afterLog, handleStreamEvent(metricEvent));
const metricsList = afterMetric.metricsByRun['run-1'];
const lastMetric = metricsList[metricsList.length - 1];
assert(lastMetric?.value === 100500, '实时指标应追加到状态树');

const statusEvent = {
  runId: 'run-1',
  type: 'status' as const,
  payload: {
    id: 'run-1',
    status: 'completed',
    updatedAt: '2024-05-01T00:10:00.000Z'
  },
  receivedAt: Date.now()
};

const afterStatus = reducer(afterMetric, handleStreamEvent(statusEvent));
const run = afterStatus.runs.find((item) => item.id === 'run-1');
assert(run?.status === 'completed', '状态事件应更新回测状态');
assert(afterStatus.stream.lastEvent?.type === 'status', '最新事件应记录在流状态中');
