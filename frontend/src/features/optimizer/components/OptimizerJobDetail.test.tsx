import React from 'react';
import { renderToString } from 'react-dom/server';
import OptimizerJobDetail from './OptimizerJobDetail';
import type { OptimizerJobItem } from '@features/optimizer/types';

const job: OptimizerJobItem = {
  id: 'job-1',
  legacyJobId: 'job-legacy-1',
  planId: 'plan-1',
  strategyId: 'mean-reversion',
  objective: 'sharpe',
  status: 'completed',
  progress: 1,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  metadata: {},
  parameterSpace: { base: {}, features: {} },
  result: {
    bestParameters: {},
    summary: {},
    samples: 100,
    completedAt: '2024-06-14T00:05:00.000Z',
    combinations: [
      {
        index: 1,
        feature: 'base',
        parameters: {},
        metrics: { sharpeRatio: 1.5, maxDrawdown: 0.1, totalReturn: 0.2, score: 95, horizons: {} }
      }
    ],
    combinationsUri: null,
    rankings: {
      sharpeRatio: { overall: [], horizons: {} },
      totalReturn: { overall: [], horizons: {} },
      maxDrawdown: { overall: [], horizons: {} }
    },
    horizonMetrics: {
      '1d': { sharpeRatio: 1.2, maxDrawdown: 0.08, totalReturn: 0.18, score: 90 }
    },
    combinationCount: 1
  },
  error: null,
  etaSeconds: 5400,
  processedCombinations: 1200,
  totalCombinations: 2400
};

const html = renderToString(
  <OptimizerJobDetail
    job={job}
    domCoverage={[]}
    domCoverageStatus="idle"
    onRefresh={() => undefined}
    onLoadResult={() => undefined}
  />
);

if (!html.includes('预计剩余时间') || !html.includes('1 小时 30 分钟')) {
  throw new Error('任务详情应展示预计剩余时间并正确格式化输出');
}

