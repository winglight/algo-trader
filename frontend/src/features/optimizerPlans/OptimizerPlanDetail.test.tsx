import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { renderToString } from 'react-dom/server';
import OptimizerPlanDetail from './OptimizerPlanDetail';
import type {
  OptimizerPlan,
  OptimizerPlanCombinationAggregate,
  OptimizerPlanDetailReportView,
  OptimizerPlanReport
} from './types';

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });

const { window } = dom;

(globalThis as unknown as Record<string, unknown>).window = window;
(globalThis as unknown as Record<string, unknown>).document = window.document;
(globalThis as unknown as Record<string, unknown>).navigator = window.navigator;
(globalThis as unknown as Record<string, unknown>).HTMLElement = window.HTMLElement;
(globalThis as unknown as Record<string, unknown>).Node = window.Node;
(globalThis as unknown as Record<string, unknown>).MutationObserver = window.MutationObserver;
(globalThis as unknown as Record<string, unknown>).getComputedStyle = window.getComputedStyle.bind(window);
(globalThis as unknown as Record<string, unknown>).requestAnimationFrame =
  window.requestAnimationFrame?.bind(window) ?? ((cb: FrameRequestCallback) => setTimeout(() => cb(Date.now()), 16));
(globalThis as unknown as Record<string, unknown>).cancelAnimationFrame =
  window.cancelAnimationFrame?.bind(window) ?? ((id: number) => clearTimeout(id));

const ensureDocument = () => {
  (globalThis as unknown as Record<string, unknown>).document = window.document;
};

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

const createStore = (token: string | null = null) =>
  configureStore({
    reducer: {
      auth: () => ({ token })
    }
  });

const plan: OptimizerPlan = {
  id: 'plan-1',
  legacyId: 'legacy-plan-1',
  name: '计划A',
  symbol: 'ESM4',
  algorithm: 'grid',
  baseMetrics: ['sharpe'],
  featureMetrics: ['drawdown'],
  parameters: { base: { lookback: [5, 10] }, features: { drawdown: { threshold: [0.1, 0.2] } } },
  startDate: '2024-06-01',
  endDate: '2024-06-30',
  frequencyMinutes: 60,
  iterations: 200,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  isActive: true,
  lastRunAt: '2024-06-14T00:10:00.000Z'
};

const report: OptimizerPlanReport = {
  taskId: 'task-1',
  state: 'completed',
  jobId: null,
  createdAt: '2024-06-14T00:10:00.000Z',
  completedAt: '2024-06-14T00:15:00.000Z',
  report: {},
  runtime: {},
  message: null,
  combinations: [
    {
      index: 1,
      feature: 'base',
      parameters: { lookback: 5 },
      metrics: {
        sharpeRatio: 1.5,
        maxDrawdown: 0.1,
        totalReturn: 0.2,
        score: 95,
        horizons: {
          '1d': {
            sharpeRatio: 1.2,
            maxDrawdown: 0.08,
            totalReturn: 0.18,
            score: 90
          }
        }
      }
    }
  ],
  summary: {},
  combinationsUri: null,
  chunks: null,
  lastProgress: null
};

const createReportView = (report: OptimizerPlanReport): OptimizerPlanDetailReportView => ({
  report,
  jobSummary: report.summary ?? null,
  effectiveCombinationsUri: report.combinationsUri,
  chunks: []
});

interface LegacyCombinationSummaryItem {
  planId: string;
  taskId: string;
  jobId: string | null;
  rank: number;
  feature: string | null;
  createdAt: string | null;
  completedAt: string | null;
  metrics: {
    sharpeRatio: number;
    maxDrawdown: number;
    totalReturn: number;
    score: number;
    horizons?: Record<string, Record<string, number>>;
  };
  parameters: Record<string, unknown>;
}

const toSnakeCase = (value: string): string => {
  return value
    .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    .replace(/[\s-]+/g, '_')
    .toLowerCase();
};

const buildAggregates = (
  items: LegacyCombinationSummaryItem[],
  planIdFallback: string
): OptimizerPlanCombinationAggregate => {
  const planId = items[0]?.planId ?? planIdFallback;
  const horizonFields: Record<string, Set<string>> = {};
  const entries = items.map((item) => {
    const convertedHorizons: Record<string, Record<string, number>> = {};
    const horizons = item.metrics.horizons ?? {};
    for (const [horizon, metrics] of Object.entries(horizons)) {
      const normalized: Record<string, number> = {};
      for (const [key, value] of Object.entries(metrics)) {
        normalized[toSnakeCase(key)] = value;
      }
      horizonFields[horizon] = horizonFields[horizon] ?? new Set<string>();
      Object.keys(normalized).forEach((key) => horizonFields[horizon].add(key));
      convertedHorizons[horizon] = normalized;
    }
    return {
      taskId: item.taskId,
      jobId: item.jobId,
      combinationIndex: item.rank,
      feature: item.feature,
      completedAt: item.completedAt,
      score: item.metrics.score,
      metrics: {
        sharpeRatio: item.metrics.sharpeRatio,
        maxDrawdown: item.metrics.maxDrawdown,
        totalReturn: item.metrics.totalReturn,
        score: item.metrics.score
      },
      summary: {},
      horizons: convertedHorizons,
      parameters: item.parameters
    };
  });
  const normalizedHorizonFields = Object.fromEntries(
    Object.entries(horizonFields).map(([horizon, fields]) => [horizon, Array.from(fields)])
  );
  return {
    planId,
    total: items.length,
    offset: 0,
    limit: 50,
    sortBy: 'score',
    sortOrder: 'desc',
    metrics: ['sharpeRatio', 'maxDrawdown', 'totalReturn', 'score'],
    summaryFields: [],
    horizonFields: normalizedHorizonFields,
    entries
  };
};

const legacySummary: LegacyCombinationSummaryItem[] = [
  {
    planId: 'plan-1',
    taskId: 'task-1',
    jobId: 'job-1',
    rank: 1,
    feature: 'base',
    createdAt: '2024-06-14T00:10:00.000Z',
    completedAt: '2024-06-14T00:15:00.000Z',
    metrics: {
      sharpeRatio: 1.5,
      maxDrawdown: 0.1,
      totalReturn: 0.2,
      score: 95,
      horizons: {
        '1d': {
          sharpeRatio: 1.2,
          maxDrawdown: 0.08,
          totalReturn: 0.18,
          score: 90
        }
      }
    },
    parameters: { lookback: 5 }
  }
];

const combinationAggregates = buildAggregates(legacySummary, plan.id);

const html = renderToString(
  <Provider store={createStore()}>
    <OptimizerPlanDetail
      plan={plan}
      reportViews={[createReportView(report)]}
      reportsStatus="succeeded"
      runStatus="idle"
      stopTaskStatus="idle"
      combinationAggregates={combinationAggregates}
      combinationAggregatesStatus="succeeded"
      combinationAggregatesError={undefined}
      onRun={() => undefined}
      onEdit={() => undefined}
      onStart={() => undefined}
      onStop={() => undefined}
      onDelete={() => undefined}
    />
  </Provider>
);

const normalizedHtml = html.replace(/<!-- -->/g, '');

assert(html.includes('导出 CSV'), '计划详情应提供 CSV 导出按钮');
assert(html.includes('最近执行记录'), '计划详情应展示历史记录区域');
assert(html.includes('查看报告/执行记录'), '计划详情应提供报告模态入口按钮');
assert(html.includes('区间统计'), '计划详情应展示区间统计信息');
assert(normalizedHtml.includes('算法：grid'), '计划详情应展示算法信息');
assert(html.includes('1d'), '计划详情应展示分时段指标');
assert(
  html.includes('aria-label="1d S排序"'),
  '计划详情应为分时段指标提供排序交互'
);
assert(
  normalizedHtml.includes('0.1800'),
  '计划详情应渲染分时段收益的实际数值'
);

await (async () => {
  const baseProps = {
    reportViews: [createReportView(report)],
    reportsStatus: 'succeeded' as const,
    runStatus: 'idle' as const,
    stopTaskStatus: 'idle' as const,
    combinationAggregates,
    combinationAggregatesStatus: 'succeeded' as const,
    combinationAggregatesError: undefined,
    onRun: () => undefined,
    onEdit: () => undefined,
    onDelete: () => undefined,
    onRefreshCombinationAggregates: () => undefined
  } satisfies Partial<React.ComponentProps<typeof OptimizerPlanDetail>>;

  const startCalls: number[] = [];
  const stopCalls: number[] = [];
  const stopTaskCalls: string[] = [];

    const user = userEvent.setup({ document: window.document });

    const store = createStore();

    ensureDocument();

  const view = render(
    <Provider store={store}>
      <OptimizerPlanDetail
        {...baseProps}
        plan={{ ...plan, isActive: false }}
        onStart={() => {
          startCalls.push(Date.now());
        }}
        onStop={() => {
          stopCalls.push(Date.now());
        }}
        onStopTask={(taskId) => {
          stopTaskCalls.push(taskId);
        }}
      />
    </Provider>
  );

  const startButton = view.getByRole('button', { name: '启动' });
  await user.click(startButton);
  assert(startCalls.length === 1, '启动按钮应触发 onStart 回调');

  view.rerender(
    <Provider store={store}>
      <OptimizerPlanDetail
        {...baseProps}
        plan={{ ...plan, isActive: true }}
        onStart={() => {
          startCalls.push(Date.now());
        }}
        onStop={() => {
          stopCalls.push(Date.now());
        }}
        onStopTask={(taskId) => {
          stopTaskCalls.push(taskId);
        }}
      />
    </Provider>
  );

  assert(view.queryByRole('button', { name: '启动' }) == null, '激活状态下不应展示启动按钮');

  const stopButton = view.getByRole('button', { name: '停止' });
  await user.click(stopButton);
  assert(stopCalls.length === 1, '停止按钮应触发 onStop 回调');

  view.rerender(
    <Provider store={store}>
      <OptimizerPlanDetail
        {...baseProps}
        plan={{ ...plan, isActive: false }}
        onStop={() => {
          stopCalls.push(Date.now());
        }}
      />
    </Provider>
  );

  assert(view.queryByRole('button', { name: '启动' }) == null, '缺少 onStart 时不应渲染启动按钮');

  view.rerender(
    <Provider store={store}>
      <OptimizerPlanDetail
        {...baseProps}
        plan={{ ...plan, isActive: true }}
        onStart={() => {
          startCalls.push(Date.now());
        }}
      />
    </Provider>
  );

  assert(view.queryByRole('button', { name: '停止' }) == null, '缺少 onStop 时不应渲染停止按钮');

  view.unmount();
  await cleanup();
})();

await (async () => {
  const complexReport: OptimizerPlanReport = {
    ...report,
    combinations: [
      {
        index: 1,
        feature: 'base',
        parameters: { lookback: 5 },
        metrics: {
          sharpeRatio: 1.2,
          maxDrawdown: 0.2,
          totalReturn: 0.3,
          score: 88,
          horizons: {
            '5m': {
              sharpeRatio: 0.4,
              maxDrawdown: 0.05,
              totalReturn: 0.12,
              score: 90
            },
            '1h': {
              sharpeRatio: 0.35,
              maxDrawdown: 0.06,
              totalReturn: 0.11,
              score: 87
            }
          }
        }
      },
      {
        index: 2,
        feature: 'ema',
        parameters: { lookback: 10 },
        metrics: {
          sharpeRatio: 1.1,
          maxDrawdown: 0.15,
          totalReturn: 0.25,
          score: 92,
          horizons: {
            '5m': {
              sharpeRatio: 0.6,
              maxDrawdown: 0.04,
              totalReturn: 0.13,
              score: 94
            },
            '1h': {
              sharpeRatio: 0.3,
              maxDrawdown: 0.07,
              totalReturn: 0.09,
              score: 86
            }
          }
        }
      }
    ]
  };

  const complexReportView = createReportView(complexReport);

  const complexSummary: LegacyCombinationSummaryItem[] = complexReport.combinations.map((combo) => ({
    planId: plan.id,
    taskId: complexReport.taskId,
    jobId: 'job-complex',
    rank: combo.index,
    feature: combo.feature,
    createdAt: complexReport.createdAt,
    completedAt: complexReport.completedAt,
    metrics: {
      sharpeRatio: combo.metrics.sharpeRatio,
      maxDrawdown: combo.metrics.maxDrawdown,
      totalReturn: combo.metrics.totalReturn,
      score: combo.metrics.score,
      horizons: Object.fromEntries(
        Object.entries(combo.metrics.horizons ?? {}).map(([horizon, metrics]) => [
          horizon,
          {
            sharpeRatio: metrics.sharpeRatio,
            maxDrawdown: metrics.maxDrawdown,
            totalReturn: metrics.totalReturn,
            score: metrics.score
          }
        ])
      )
    },
    parameters: combo.parameters
  }));
  const complexAggregates = buildAggregates(complexSummary, plan.id);

  ensureDocument();

  const store = createStore();
  const user = userEvent.setup({ document: window.document });

  const view = render(
    <Provider store={store}>
      <OptimizerPlanDetail
        plan={plan}
        reportViews={[complexReportView]}
        reportsStatus="succeeded"
        runStatus="idle"
        stopTaskStatus="idle"
        combinationAggregates={complexAggregates}
        combinationAggregatesStatus="succeeded"
        combinationAggregatesError={undefined}
        onRefreshCombinationAggregates={() => undefined}
        onRun={() => undefined}
        onEdit={() => undefined}
        onDelete={() => undefined}
      />
    </Provider>
  );

  const combinationToggle = view.getByRole('button', { name: '组合结果' });
  await user.click(combinationToggle);

  const tables = Array.from(view.container.querySelectorAll('table'));
  const combinationTable = tables[tables.length - 1] as HTMLTableElement | undefined;
  assert(combinationTable != null, '应渲染组合结果表格');

  const headerRows = combinationTable.querySelectorAll('thead tr');
  assert(headerRows.length === 2, '组合结果表头应包含双行结构');

  const firstRowHeaders = Array.from(headerRows[0].querySelectorAll('th')).map((th) =>
    th.textContent?.replace(/\s+/g, ' ').trim()
  );
  assert(firstRowHeaders.includes('5m'), '第一行表头应包含 5m 分组标题');
  assert(firstRowHeaders.includes('1h'), '第一行表头应包含 1h 分组标题');

  const secondRowHeaders = headerRows[1].querySelectorAll('th');
  const expectedColumnCount = Object.values(complexAggregates.horizonFields).reduce(
    (total, fields) => total + fields.length,
    0
  );
  assert(
    secondRowHeaders.length === expectedColumnCount,
    '第二行表头应按分时段指标拆分所有列'
  );

  const bodyRows = combinationTable.querySelectorAll('tbody tr');
  assert(bodyRows.length === 2, '组合结果应渲染所有组合行');

  const firstRowCells = Array.from(bodyRows[0].querySelectorAll('td')).map((cell) =>
    cell.textContent?.trim()
  );
  const horizonOrder = Array.from(headerRows[0].querySelectorAll('th'))
    .filter((cell) => (cell as HTMLTableCellElement).colSpan && (cell as HTMLTableCellElement).colSpan > 1)
    .map((cell) => cell.textContent?.trim() ?? '');
  const baseColumnOffset = 2 + complexAggregates.metrics.length + complexAggregates.summaryFields.length;
  const metricsPerHorizon = complexAggregates.horizonFields[horizonOrder[0] ?? '']?.length ?? 0;
  const horizonCells = firstRowCells.slice(
    baseColumnOffset,
    baseColumnOffset + horizonOrder.length * metricsPerHorizon
  );

  horizonOrder.forEach((horizon, index) => {
    const start = index * metricsPerHorizon;
    const slice = horizonCells.slice(start, start + metricsPerHorizon);
    const expectedFields = complexAggregates.horizonFields[horizon] ?? [];
    const expected = expectedFields.map((field) => {
      const metrics = complexAggregates.entries[0]?.horizons[horizon] ?? {};
      const value = metrics[field] ?? null;
      if (typeof value === 'number') {
        return Number.isInteger(value) ? value.toString() : value.toFixed(4);
      }
      return '—';
    });
    assert(
      slice.join(',') === expected.join(','),
      '分时段指标应按顺序展示对应数值'
    );
  });

  const horizonSharpeButton = view.getByRole('button', { name: '5m S排序' });
  const overallReturnButton = view.getByRole('button', { name: '总体 R排序' });

  const getFirstRowIndex = () => {
    const rows = combinationTable.querySelectorAll('tbody tr');
    return rows[0]?.querySelector('td')?.textContent?.trim() ?? null;
  };

  assert(getFirstRowIndex() === '1', '初始状态应按原始顺序展示组合');

  await user.click(horizonSharpeButton);
  assert(getFirstRowIndex() === '2', '点击分时段夏普应按降序排序');

  await user.click(horizonSharpeButton);
  assert(getFirstRowIndex() === '1', '再次点击分时段夏普应切换为升序');

  await user.click(overallReturnButton);
  assert(getFirstRowIndex() === '1', '点击总体收益应按降序排序');

  await user.click(overallReturnButton);
  assert(getFirstRowIndex() === '2', '再次点击总体收益应切换为升序');

  await cleanup();
})();

  await (async () => {
    const runningReport: OptimizerPlanReport = {
      ...report,
      state: 'running',
      completedAt: null
    };

    const runningReportView = createReportView(runningReport);

    const user = userEvent.setup({ document: window.document });

    const onRunCalls: number[] = [];
    const onStopTaskCalls: string[] = [];

    ensureDocument();

    const store = createStore();

    const view = render(
      <Provider store={store}>
        <OptimizerPlanDetail
          plan={plan}
          reportViews={[runningReportView]}
          reportsStatus="succeeded"
          runStatus="idle"
          stopTaskStatus="idle"
          combinationAggregates={buildAggregates([], plan.id)}
          combinationAggregatesStatus="succeeded"
          combinationAggregatesError={undefined}
          onRefreshCombinationAggregates={() => undefined}
          onRun={() => {
            onRunCalls.push(Date.now());
          }}
          onStopTask={(taskId) => {
            onStopTaskCalls.push(taskId);
          }}
        />
      </Provider>
    );

    const stopTaskButton = view.getByRole('button', { name: '停止任务' });
    await user.click(stopTaskButton);

    assert(onRunCalls.length === 0, '运行中任务时不应触发 onRun');
    assert(onStopTaskCalls.length === 1 && onStopTaskCalls[0] === runningReport.taskId, '停止任务按钮应传递任务 ID');

    await cleanup();
  })();

  await (async () => {
    const runningReport: OptimizerPlanReport = {
      ...report,
      state: 'running',
      completedAt: null
    };

    const runningReportView = createReportView(runningReport);

    ensureDocument();

    const view = render(
      <Provider store={createStore()}>
        <OptimizerPlanDetail
          plan={plan}
          reportViews={[runningReportView]}
          reportsStatus="succeeded"
          runStatus="idle"
          stopTaskStatus="loading"
          combinationAggregates={buildAggregates([], plan.id)}
          combinationAggregatesStatus="loading"
          combinationAggregatesError={undefined}
        />
      </Provider>
    );

    const stopTaskButton = view.getByRole('button', { name: '停止中...' });
    assert(stopTaskButton.hasAttribute('disabled'), '停止中时按钮应禁用');

    await cleanup();
  })();

