import type {
  OptimizerJobResultPayload,
  OptimizerPlanPayload,
  OptimizerPlanReportPayload
} from './optimizerApi';
import {
  OptimizerApiError,
  downloadOptimizerPlanDataset,
  fetchStreamedCombinationsPage,
  mapOptimizerJobResultPayload,
  mapOptimizerPlanPayload,
  mapOptimizerPlanReportPayload,
  serializePlanMutation
} from './optimizerApi';

const run = async (name: string, fn: () => Promise<void> | void) => {
  try {
    await fn();
  } catch (error) {
    if (error instanceof Error) {
      error.message = `${name}: ${error.message}`;
    }
    throw error;
  }
};

const expectEqual = (condition: boolean, message: string) => {
  if (!condition) {
    throw new Error(message);
  }
};

await run('serializePlanMutation 正确序列化计划参数', () => {
  const serialized = serializePlanMutation({
    name: '计划A',
    symbol: 'ESM4',
    algorithm: 'grid',
    baseMetrics: ['sharpe'],
    featureMetrics: ['drawdown'],
    frequencyMinutes: 60,
    iterations: 120
  });

  expectEqual(serialized.symbol === 'ESM4', '序列化后的标的应与输入匹配');
  expectEqual(serialized.algorithm === 'grid', '序列化后的算法应与输入匹配');
  expectEqual(
    Array.isArray(serialized.base_metrics) && serialized.base_metrics[0] === 'sharpe',
    '基础指标应序列化为 snake_case 字段'
  );
});

const createPlanPayload = (overrides: OptimizerPlanPayload = {}): OptimizerPlanPayload => ({
  id: 'plan-1',
  plan_id: 'legacy-plan-1',
  legacy_plan_id: 'legacy-plan-1',
  name: '计划B',
  symbol: 'btcusdt',
  algorithm: ' grid ',
  parameters: { base: {}, features: {} },
  ...overrides
});

await run('mapOptimizerPlanPayload 归一化计划字段', () => {
  const mappedPlan = mapOptimizerPlanPayload(createPlanPayload());
  expectEqual(mappedPlan.algorithm === 'grid', '算法字段应在映射时自动去除空白');
  expectEqual(mappedPlan.symbol === 'BTCUSDT', '标的应在映射时统一为大写');
  expectEqual(mappedPlan.legacyId === 'legacy-plan-1', '映射后的计划应保留 legacy 标识符');
});

await run('mapOptimizerJobResultPayload 将分时指标写回组合', () => {
  const jobResultPayload: OptimizerJobResultPayload = {
    best_parameters: { window: 5 },
    summary: {
      horizon_statistics: {
        '5m': {
          sharpe_ratio: '0.42',
          max_drawdown: '0.05',
          total_return: '0.12',
          hit_rate: 0.66
        },
        '1h': {
          sharpe_ratio: 0.38,
          max_drawdown: 0.08,
          average_return: 0.11
        }
      },
      combinations: [
        {
          index: 3,
          feature: 'ema',
          metrics: {
            score: 91,
            sharpe_ratio: 0.6,
            max_drawdown: 0.07,
            total_return: 0.18,
            horizon_statistics: {
              '5m': {
                sharpe_ratio: 0.7,
                max_drawdown: 0.04,
                total_return: 0.2
              },
              '1h': {
                sharpe_ratio: 0.31,
                max_drawdown: 0.09,
                average_return: 0.09
              }
            }
          }
        }
      ]
    },
    samples: '12',
    completed_at: '2024-03-01T00:00:00Z'
  };

  const mappedJobResult = mapOptimizerJobResultPayload(jobResultPayload);
  expectEqual(Boolean(mappedJobResult), '任务结果应成功映射');
  const summaryHorizons = mappedJobResult?.summary.horizons as Record<string, unknown> | undefined;
  expectEqual(Boolean(summaryHorizons), '映射后的结果应将 horizon_statistics 写回 summary.horizons');
  expectEqual(
    summaryHorizons === mappedJobResult?.horizonMetrics,
    'horizonMetrics 应与 summary.horizons 保持同步'
  );
  expectEqual(
    Object.prototype.hasOwnProperty.call(mappedJobResult?.horizonMetrics ?? {}, '5m'),
    'horizonMetrics 应包含统计生成的分时键'
  );
  const horizon5m = mappedJobResult?.horizonMetrics['5m'];
  expectEqual(
    horizon5m != null && Math.abs(horizon5m.totalReturn - 0.12) < 1e-6 && Math.abs(horizon5m.sharpeRatio - 0.42) < 1e-6,
    '应正确解析主结果的 horizon_statistics 数值'
  );
  const combinationHorizon = mappedJobResult?.combinations[0]?.metrics.horizons['1h'];
  expectEqual(Boolean(combinationHorizon), '组合指标应包含从 horizon_statistics 转换的分时数据');
  expectEqual(
    combinationHorizon != null && Math.abs(combinationHorizon.totalReturn - 0.09) < 1e-6,
    '分时收益应支持 average_return 回退'
  );
});

await run('mapOptimizerPlanReportPayload 解析分块进度与下载信息', () => {
  const payload: OptimizerPlanReportPayload = {
    task_id: 'task-1',
    state: 'completed',
    job_id: 'job-1',
    created_at: '2024-06-02T12:00:00Z',
    completed_at: '2024-06-02T12:30:00Z',
    report: {
      chunks: {
        count: '3',
        completed: 2,
        completed_chunks: [1, '2'],
        results: {
          '1': {
            index: 1,
            summary: { best_score: '0.95' },
            samples: '12',
            download: { uri: 'https://example.com/chunk-1.json', id: 'chunk-1', chunk: 1 }
          }
        },
        progress: {
          '2': { chunk: '2', status: 'running', percent: 0.5 }
        },
        download: { uri: 'https://example.com/all.json', id: 'plan-all' }
      }
    },
    runtime: null,
    message: null
  };

  const report = mapOptimizerPlanReportPayload(payload);
  expectEqual(report.chunks?.count === 3, '应解析分块总数');
  expectEqual(report.chunks?.completedChunks.join(',') === '1,2', '应解析完成分块列表');
  expectEqual(report.chunks?.results['1'].index === 1, '应解析分块结果索引');
  expectEqual(report.chunks?.results['1'].download?.id === 'chunk-1', '应解析分块下载引用');
  expectEqual(report.chunks?.progress['2'].percent === 50, '应将进度转换为百分比');
  expectEqual(report.download?.id === 'plan-all', '应将分块级下载信息合并到报告下载字段');
});

await run('downloadOptimizerPlanDataset 透传 chunk 与 downloadId 参数', async () => {
  const originalFetch = globalThis.fetch;
  let requestUrl: string | null = null;
  const headers = new Map<string, string>();
  headers.set('content-disposition', 'attachment; filename="chunk.json"');
  headers.set('content-type', 'application/json');

  globalThis.fetch = ((input: RequestInfo | URL) => {
    requestUrl = typeof input === 'string' ? input : input.toString();
    return Promise.resolve({
      status: 200,
      ok: true,
      headers: {
        get: (key: string) => headers.get(key.toLowerCase()) ?? null
      },
      blob: async () => new Blob([]),
      json: async () => ({}),
      text: async () => ''
    });
  }) as typeof fetch;

  const result = await downloadOptimizerPlanDataset(
    'token-123',
    { uri: 'https://example.com/chunk-2', id: 'download-2', chunk: 2 },
    { format: 'json', chunk: 2 }
  );

  expectEqual(result.filename === 'chunk.json', '下载结果应返回底层 helper 的响应');
  expectEqual(Boolean(requestUrl), '应发起下载请求');
  const urlString = requestUrl ?? '';
  expectEqual(urlString.includes('chunk=2'), '请求地址应包含分块参数');
  expectEqual(urlString.includes('format=json'), '请求地址应包含格式参数');
  expectEqual(urlString.includes('download_id=download-2'), '请求地址应包含下载标识');

  globalThis.fetch = originalFetch;
});

await run('fetchStreamedCombinationsPage 兼容 rows-only payload', async () => {
  const originalFetch = globalThis.fetch;
  const payload = {
    total: '2',
    offset: 0,
    limit: '50',
    sortBy: 'score',
    sortOrder: 'desc',
    rows: [
      {
        taskId: 'task-1',
        jobId: 'job-1',
        combinationIndex: '1',
        feature: 'ema',
        score: '1.23',
        metrics: { score: '1.23' }
      },
      {
        taskId: 'task-2',
        jobId: 'job-2',
        combinationIndex: 2,
        feature: 'rsi',
        score: 0.98,
        metrics: { score: 0.98 }
      }
    ]
  };

  globalThis.fetch = ((input: RequestInfo | URL) =>
    Promise.resolve({
      status: 200,
      ok: true,
      json: async () => payload,
      text: async () => JSON.stringify(payload)
    })) as typeof fetch;

  try {
    const aggregate = await fetchStreamedCombinationsPage('token', 'https://example.com/data');
    expectEqual(aggregate.total === 2, 'rows-only 响应应保留 total 元信息');
    expectEqual(aggregate.entries.length === 2, 'rows-only 响应应生成组合条目');
    expectEqual(
      aggregate.entries[0].taskId === 'task-1' && Math.abs((aggregate.entries[0].score ?? 0) - 1.23) < 1e-6,
      'rows-only 响应应正确映射组合明细'
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

await run('fetchStreamedCombinationsPage 为缺失组合序号补齐索引', async () => {
  const originalFetch = globalThis.fetch;
  const payload = {
    total: 3,
    offset: 200,
    limit: 3,
    data: [
      {
        taskId: 'task-a',
        combinationIndex: null,
        score: 1.11
      },
      {
        taskId: 'task-b',
        combinationIndex: undefined,
        score: 1.1
      },
      {
        taskId: 'task-c',
        combinationIndex: 205,
        score: 0.9
      }
    ]
  };

  globalThis.fetch = ((input: RequestInfo | URL) =>
    Promise.resolve({
      status: 200,
      ok: true,
      json: async () => payload,
      text: async () => JSON.stringify(payload)
    })) as typeof fetch;

  try {
    const aggregate = await fetchStreamedCombinationsPage('token', 'https://example.com/data');
    expectEqual(aggregate.entries.length === 3, '应生成全部组合记录');
    expectEqual(
      aggregate.entries[0].combinationIndex === 201 &&
        aggregate.entries[1].combinationIndex === 202 &&
        aggregate.entries[2].combinationIndex === 205,
      '应按照 offset 顺序补齐缺失的组合序号'
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

await run('downloadOptimizerPlanDataset 缺少地址时抛出错误', async () => {
  let thrown: Error | null = null;
  try {
    await downloadOptimizerPlanDataset(
      'token-123',
      { uri: null, id: 'missing' },
      { format: 'json' }
    );
  } catch (error) {
    thrown = error as Error;
  }
  expectEqual(thrown instanceof OptimizerApiError, '缺少地址时应抛出 OptimizerApiError');
});
