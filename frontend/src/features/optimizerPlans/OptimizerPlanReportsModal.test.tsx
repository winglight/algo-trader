import { JSDOM } from 'jsdom';
import { cleanup, render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import type {
  OptimizerPlan,
  OptimizerPlanReport,
  OptimizerCombinationResult,
  OptimizerPlanDetailReportView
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

const { default: OptimizerPlanReportsModal } = await import('./OptimizerPlanReportsModal');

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
  parameters: { base: { lookback: [5, 10] }, features: {} },
  startDate: '2024-06-01',
  endDate: '2024-06-30',
  frequencyMinutes: 60,
  iterations: 200,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  isActive: true,
  lastRunAt: '2024-06-14T00:10:00.000Z'
};

const sampleCombination: OptimizerCombinationResult = {
  index: 1,
  feature: 'base',
  parameters: { alpha: 0.1 },
  metrics: {
    sharpeRatio: 1.2,
    maxDrawdown: 0.15,
    totalReturn: 0.25,
    score: 95,
    horizons: {
      '1d': {
        sharpeRatio: 1.1,
        maxDrawdown: 0.12,
        totalReturn: 0.2,
        score: 94
      }
    }
  }
};

const createReportView = (report: OptimizerPlanReport): OptimizerPlanDetailReportView => ({
  report,
  jobSummary: report.summary ?? null,
  effectiveCombinationsUri: report.combinationsUri,
  chunks: []
});

const buildReport = (overrides: Partial<OptimizerPlanReport> = {}): OptimizerPlanReport => ({
  taskId: 'task-1',
  state: 'completed',
  jobId: null,
  createdAt: '2024-06-14T00:00:00.000Z',
  completedAt: '2024-06-14T00:10:00.000Z',
  report: {},
  runtime: {
    status: 'completed',
    expected_duration_seconds: 120,
    actual_duration_seconds: 150,
    tests_per_second: 25,
    estimated_total_combinations: 240,
    actual_total_combinations: 200
  },
  message: null,
  combinations: [],
  summary: {
    best_score: 1.23,
    best_sharpe: 1.5,
    best_max_drawdown: 0.08,
    successful_combinations: 80,
    tested_combinations: 120
  },
  combinationsUri: 'http://example.com/stream',
  chunks: {
    count: 2,
    completed: 2,
    size: null,
    completedChunks: [1, 2],
    staging: null,
    results: {
      '1': {
        index: 1,
        summary: { best_score: 0.8, best_sharpe: 1.1 },
        samples: 20,
        combinationsUri: 'http://example.com/stream?chunk=1',
        combinations: [],
        completedAt: '2024-06-14T00:05:00.000Z'
      },
      '2': {
        index: 2,
        summary: { best_score: 1.0, best_sharpe: 1.2 },
        samples: 25,
        combinationsUri: 'http://example.com/stream?chunk=2',
        combinations: [],
        completedAt: '2024-06-14T00:10:00.000Z'
      }
    },
    progress: {},
    combinationsUri: null
  },
  lastProgress: null,
  ...overrides
});

await (async () => {
  ensureDocument();
  const store = createStore('token-123');
  const report = buildReport();

  const view = render(
    <Provider store={store}>
      <OptimizerPlanReportsModal
        open
        onClose={() => undefined}
        plan={plan}
        reportViews={[createReportView(report)]}
        reportsStatus="succeeded"
        onRefresh={() => undefined}
      />
    </Provider>,
    { baseElement: window.document.body }
  );

  assert(view.getByText('最佳评分').textContent?.includes('最佳评分'), '应渲染摘要指标标题');
  assert(view.getByText('Chunk 1'), '应渲染分块进度');
  assert(view.getByRole('button', { name: '下载 JSON' }), '应渲染整体下载按钮');

  view.unmount();
  await cleanup();
})();

await (async () => {
  ensureDocument();
  const store = createStore('token-123');
  const report = buildReport({
    chunks: {
      count: 1,
      completed: 1,
      size: null,
      completedChunks: [1],
      staging: {
        index: 1,
        summary: { best_score: 1.05 },
        samples: 10,
        combinationsUri: null,
        combinations: [sampleCombination],
        completedAt: null
      },
      results: {},
      progress: {},
      combinationsUri: null
    }
  });

  const user = userEvent.setup({ document: window.document });
  const view = render(
    <Provider store={store}>
      <OptimizerPlanReportsModal
        open
        onClose={() => undefined}
        plan={plan}
        reportViews={[createReportView(report)]}
        reportsStatus="succeeded"
        onRefresh={() => undefined}
      />
    </Provider>,
    { baseElement: window.document.body }
  );

  assert(view.queryByText('组合 #1') == null, '展开前不应渲染组合卡片');
  const toggle = view.getByRole('button', { name: '展开' });
  await user.click(toggle);
  assert(view.getByText('组合 #1'), '展开后应加载组合卡片');

  view.unmount();
  await cleanup();
})();

await (async () => {
  ensureDocument();
  const store = createStore('token-abc');
  const report = buildReport();

  let resolveFetch: (() => void) | undefined;
  let fetchCalls = 0;
  const originalFetch = globalThis.fetch;
  const headers = new Map<string, string>();
  headers.set('content-disposition', 'attachment; filename="sample.json"');
  headers.set('content-type', 'application/json');
  globalThis.fetch = (() =>
    new Promise((resolve) => {
      fetchCalls += 1;
      resolveFetch = () =>
        resolve({
          status: 200,
          ok: true,
          headers: {
            get: (key: string) => headers.get(key.toLowerCase()) ?? null
          },
          blob: async () => new Blob([])
        });
    })) as unknown as typeof fetch;

  const originalCreateObjectURL = window.URL.createObjectURL;
  const originalRevokeObjectURL = window.URL.revokeObjectURL;
  const originalAnchorClick = window.HTMLAnchorElement.prototype.click;
  window.URL.createObjectURL = () => 'blob:mock';
  window.URL.revokeObjectURL = () => undefined;
  window.HTMLAnchorElement.prototype.click = () => undefined;

  const user = userEvent.setup({ document: window.document });
  const view = render(
    <Provider store={store}>
      <OptimizerPlanReportsModal
        open
        onClose={() => undefined}
        plan={plan}
        reportViews={[createReportView(report)]}
        reportsStatus="succeeded"
        onRefresh={() => undefined}
      />
    </Provider>,
    { baseElement: window.document.body }
  );

  const downloadButton = view.getByRole('button', { name: '下载 JSON' });
  await user.click(downloadButton);
  assert(fetchCalls === 1, '点击下载应触发请求');
  assert(view.getByText('下载中…'), '下载期间按钮应显示加载状态');

  if (typeof resolveFetch === 'function') {
    resolveFetch();
  }
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert(
    view.queryByRole('button', { name: '下载中…' }) == null,
    '下载完成后按钮不应显示加载状态'
  );

  view.unmount();
  await cleanup();

  window.URL.createObjectURL = originalCreateObjectURL;
  window.URL.revokeObjectURL = originalRevokeObjectURL;
  window.HTMLAnchorElement.prototype.click = originalAnchorClick;
  globalThis.fetch = originalFetch;
})();
