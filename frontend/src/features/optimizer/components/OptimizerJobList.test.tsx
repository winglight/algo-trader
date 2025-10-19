import React from 'react';
import { renderToString } from 'react-dom/server';
import OptimizerJobList from './OptimizerJobList';
import type { OptimizerJobItem } from '@features/optimizer/types';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const baseJob: OptimizerJobItem = {
  id: 'job-1',
  legacyJobId: 'job-legacy-1',
  planId: 'plan-1',
  strategyId: 'mean-reversion',
  objective: 'sharpe',
  status: 'completed',
  progress: 1,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  metadata: { symbol: 'ESM4' },
  parameterSpace: { base: { lookback: [5, 10] }, features: {} },
  result: null,
  error: null
};

const renderList = (override: Partial<React.ComponentProps<typeof OptimizerJobList>>) => {
  return renderToString(
    <OptimizerJobList
      jobs={[baseJob]}
      selectedId="job-1"
      fallbackMode="websocket"
      domCoverage={[]}
      domCoverageStatus="idle"
      onSelect={() => undefined}
      {...override}
    />
  );
};

const emptyHtml = renderList({});

assert(
  emptyHtml.includes('数据需手动加载'),
  'should show manual load message when no DOM coverage data is available'
);
assert(
  emptyHtml.includes('操作说明'),
  'manual load message should provide documentation link'
);

const successHtml = renderList({
  domCoverage: [
    {
      symbol: 'ESM4',
      status: 'ready',
      samples: 86400,
      startAt: '2024-06-13T00:00:00.000Z',
      endAt: '2024-06-14T00:00:00.000Z',
      generatedAt: '2024-06-14T00:05:00.000Z'
    }
  ],
  domCoverageStatus: 'succeeded',
  onReloadDomCoverage: () => undefined
});

assert(
  successHtml.includes('DOM 覆盖'),
  'DOM coverage card should render when component mounts'
);
assert(successHtml.includes('样本数量'), 'DOM coverage card should display sample count label');
assert(
  successHtml.includes('刷新'),
  'DOM coverage card should render refresh action when handler is provided'
);

const failureHtml = renderList({
  domCoverageStatus: 'failed',
  domCoverageError: '服务异常'
});

assert(
  failureHtml.includes('服务异常'),
  'failure message should be rendered in coverage footer when request fails'
);

const fallbackHtml = renderList({ fallbackMode: 'http-polling' });

assert(
  fallbackHtml.includes('数据需手动加载'),
  'fallback mode should still show manual load message for DOM coverage'
);

const hiddenHtml = renderList({ fallbackMode: 'http-polling', showDomCoverage: false });

assert(
  !hiddenHtml.includes('数据需手动加载'),
  'when DOM coverage display is disabled the notice should be hidden'
);
