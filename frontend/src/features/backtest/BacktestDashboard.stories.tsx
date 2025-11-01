import type { Meta, StoryObj } from '@storybook/react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import BacktestDashboard from './BacktestDashboard';
import backtestReducer, {
  setBacktestRuns,
  setRunAccountSnapshot,
  setRunArtifacts,
  setRunMetrics,
  replaceRunLogs,
  setStreamState
} from '@store/slices/backtestSlice';
import authReducer, { setToken } from '@store/slices/authSlice';

const createStoryStore = () => {
  const store = configureStore({
    reducer: {
      backtest: backtestReducer,
      auth: authReducer
    }
  });
  store.dispatch(
    setBacktestRuns([
      {
        id: 'run-1',
        name: 'ES 回测 - 1H',
        strategyId: 'strategy-1',
        symbol: 'ESU4',
        timeframe: '1h',
        status: 'running',
        createdAt: '2024-05-01T00:00:00.000Z',
        updatedAt: '2024-05-01T00:10:00.000Z'
      }
    ])
  );
  store.dispatch(
    replaceRunLogs({
      runId: 'run-1',
      entries: [
        {
          id: 'log-1',
          level: 'info',
          message: '回测启动',
          timestamp: '2024-05-01T00:00:00.000Z'
        }
      ]
    })
  );
  store.dispatch(
    setRunMetrics({
      runId: 'run-1',
      points: [
        { metric: 'equity', timestamp: '2024-05-01T00:00:00.000Z', value: 100_000 },
        { metric: 'equity', timestamp: '2024-05-01T00:10:00.000Z', value: 102_500 }
      ]
    })
  );
  store.dispatch(
    setRunAccountSnapshot({
      runId: 'run-1',
      snapshot: {
        timestamp: '2024-05-01T00:10:00.000Z',
        balance: 102_500,
        equityCurve: [
          { timestamp: '2024-05-01T00:00:00.000Z', value: 100_000 },
          { timestamp: '2024-05-01T00:10:00.000Z', value: 102_500 }
        ]
      }
    })
  );
  store.dispatch(
    setRunArtifacts({
      runId: 'run-1',
      artifacts: [
        {
          id: 'artifact-1',
          name: '回测报告.pdf',
          type: 'application/pdf',
          createdAt: '2024-05-01T00:10:10.000Z'
        }
      ]
    })
  );
  store.dispatch(setStreamState({ status: 'connected', runId: 'run-1' }));
  store.dispatch(setToken('storybook-token'));
  return store;
};

const meta: Meta<typeof BacktestDashboard> = {
  title: 'Features/Backtest/BacktestDashboard',
  component: BacktestDashboard,
  decorators: [
    (Story) => {
      const store = createStoryStore();
      return (
        <Provider store={store}>
          <Story />
        </Provider>
      );
    }
  ]
};

export default meta;

type Story = StoryObj<typeof BacktestDashboard>;

export const Default: Story = {
  render: () => <BacktestDashboard />
};
