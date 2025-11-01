import { test, expect } from '@playwright/test';
import { mapBacktestRunPayload, fetchBacktestHistory } from '../../src/services/backtestApi';

const samplePayload = {
  id: 'run-1',
  name: '策略A',
  strategy_id: 'strategy-1',
  symbol: 'ESU4',
  timeframe: '1h',
  status: 'running',
  created_at: '2024-05-01T00:00:00.000Z',
  updated_at: '2024-05-01T00:05:00.000Z'
};

test.describe('Backtest data normalization', () => {
  test('mapBacktestRunPayload normalizes fields', () => {
    const run = mapBacktestRunPayload(samplePayload);
    expect(run.id).toBe('run-1');
    expect(run.strategyId).toBe('strategy-1');
    expect(run.status).toBe('running');
  });

  test('fetchBacktestHistory handles mocked response', async () => {
    const token = 'token';
    const runId = 'run-1';
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          run: samplePayload,
          logs: [{ id: 'log-1', message: '启动', timestamp: '2024-05-01T00:00:00.000Z' }],
          metrics: [{ metric: 'equity', value: 100, timestamp: '2024-05-01T00:00:00.000Z' }],
          artifacts: [{ id: 'artifact-1', name: '报告.pdf', type: 'application/pdf' }]
        }),
        { status: 200 }
      );

    const history = await fetchBacktestHistory(token, runId);
    expect(history.run.id).toBe(runId);
    expect(history.logs).toHaveLength(1);
    expect(history.metrics[0].value).toBe(100);

    globalThis.fetch = originalFetch;
  });
});
