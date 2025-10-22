import { JSDOM } from 'jsdom';
import { cleanup, render, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import type {
  OptimizerPlan,
  OptimizerPlanReport,
  OptimizerCombinationResult,
  OptimizerPlanDetailReportView,
  OptimizerPlanReportChunkEntry
} from './types';

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });

const { window } = dom;

const globalScope = globalThis as unknown as Record<string, unknown>;
globalScope.window = window;
globalScope.document = window.document;
globalScope.navigator = window.navigator;
globalScope.HTMLElement = window.HTMLElement;
globalScope.Node = window.Node;
globalScope.MutationObserver = window.MutationObserver;
globalScope.getComputedStyle = window.getComputedStyle.bind(window);
globalScope.requestAnimationFrame =
  window.requestAnimationFrame?.bind(window) ?? ((cb: FrameRequestCallback) => setTimeout(() => cb(Date.now()), 16));
globalScope.cancelAnimationFrame =
  window.cancelAnimationFrame?.bind(window) ?? ((id: number) => clearTimeout(id));

const ensureDocument = () => {
  globalScope.document = window.document;
};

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

const createReportView = (
  report: OptimizerPlanReport,
  chunkEntries: OptimizerPlanReportChunkEntry[] = []
): OptimizerPlanDetailReportView => ({
  report,
  jobSummary: report.summary ?? null,
  effectiveDownload: report.download,
  chunks: chunkEntries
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
  summary: {
    best_score: 1.23,
    best_sharpe: 1.5,
    best_max_drawdown: 0.08,
    successful_combinations: 80,
    tested_combinations: 120
  },
  download: { uri: 'http://example.com/stream', id: null, chunk: null },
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
        download: { uri: 'http://example.com/stream', id: null, chunk: 1 },
        completedAt: '2024-06-14T00:05:00.000Z'
      },
      '2': {
        index: 2,
        summary: { best_score: 1.0, best_sharpe: 1.2 },
        samples: 25,
        download: { uri: 'http://example.com/stream', id: null, chunk: 2 },
        completedAt: '2024-06-14T00:10:00.000Z'
      }
    },
    progress: {},
    download: null
  },
  lastProgress: null,
  ...overrides
});

const { default: OptimizerPlanReportsModal } = await import('./OptimizerPlanReportsModal');

const chunkEntries: OptimizerPlanReportChunkEntry[] = [
  {
    index: 1,
    status: 'completed',
    percent: 100,
    samples: 42,
    updatedAt: '2024-06-02T12:30:00Z',
    completedAt: '2024-06-02T12:35:00Z',
    summary: { best_score: 0.95, tested_combinations: 10 },
    download: { uri: 'https://example.com/chunk-1.json', id: 'chunk-1', chunk: 1 }
  },
  {
    index: 2,
    status: 'running',
    percent: 45,
    samples: 18,
    updatedAt: '2024-06-02T12:45:00Z',
    completedAt: null,
    summary: { tested_combinations: 18 },
    download: null
  }
];

await run('渲染分块状态并显示下载操作', async () => {
  ensureDocument();
  const store = createStore('token-123');
  const report = buildReport();

  const view = render(
    <Provider store={store}>
      <OptimizerPlanReportsModal
        open
        onClose={() => undefined}
        plan={plan}
        reportViews={[createReportView(report, chunkEntries)]}
        reportsStatus="succeeded"
        onRefresh={() => undefined}
      />
    </Provider>,
    { baseElement: window.document.body }
  );

  assert(view.getByText('最佳评分').textContent?.includes('最佳评分'), '应渲染摘要指标标题');
  const chunkHeading = view.getByRole('heading', { level: 4, name: '任务进度' });
  assert(chunkHeading, '应渲染分块进度标题');
  const chunkSection = chunkHeading.closest('section');
  assert(chunkSection, '应渲染分块进度区域');
  assert(view.getByText('Chunk 1'), '应渲染第一个分块标题');
  assert(view.getByText('已完成'), '应显示完成状态标签');
  assert(view.getByText('Chunk 2'), '应渲染第二个分块标题');
  assert(view.getByText('进行中'), '应显示进行中状态标签');

  view.unmount();
  await cleanup();
});

await run('展开组合时触发取数并渲染卡片', async () => {
  ensureDocument();
  const store = createStore('token-123');
  const report = buildReport();

  const originalFetch = globalThis.fetch;
  globalThis.fetch = (async () =>
    ({
      status: 200,
      ok: true,
      json: async () => ({ combinations: [sampleCombination] }),
      headers: { get: () => null }
    })) as unknown as typeof fetch;

  const user = userEvent.setup({ document: window.document });
  const view = render(
    <Provider store={store}>
      <OptimizerPlanReportsModal
        open
        onClose={() => undefined}
        plan={plan}
        reportViews={[createReportView(report, chunkEntries)]}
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

  globalThis.fetch = originalFetch;
});

await run('下载分块组合时拼接 chunk 参数并显示加载状态', async () => {
  ensureDocument();
  const store = createStore('token-abc');
  const report = buildReport();

  let resolveFetch: (() => void) | undefined;
  let fetchUrl: string | undefined;
  const originalFetch = globalThis.fetch;
  const headers = new Map<string, string>();
  headers.set('content-disposition', 'attachment; filename="sample.json"');
  headers.set('content-type', 'application/json');
  globalThis.fetch = ((input: RequestInfo | URL) =>
    new Promise((resolve) => {
      fetchUrl = typeof input === 'string' ? input : input.toString();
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
        reportViews={[createReportView(report, chunkEntries)]}
        reportsStatus="succeeded"
        onRefresh={() => undefined}
      />
    </Provider>,
    { baseElement: window.document.body }
  );

  const chunkCard = view.getByText('Chunk 1').closest('li');
  assert(chunkCard, '应找到分块卡片');
  const chunkButtons = within(chunkCard!).getAllByRole('button');
  const jsonButton = chunkButtons.find((button) => button.textContent === 'JSON');
  assert(jsonButton, '应存在 JSON 下载按钮');
  await user.click(jsonButton!);
  assert(view.getByText('下载中…'), '下载期间按钮应显示加载状态');

  if (typeof resolveFetch === 'function') {
    resolveFetch();
  }
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert(view.queryByRole('button', { name: '下载中…' }) == null, '下载结束后应恢复按钮状态');
  assert(fetchUrl?.includes('chunk=1'), '请求地址应包含分块参数');
  assert(fetchUrl?.includes('format=json'), '请求地址应包含格式参数');

  view.unmount();
  await cleanup();

  window.URL.createObjectURL = originalCreateObjectURL;
  window.URL.revokeObjectURL = originalRevokeObjectURL;
  window.HTMLAnchorElement.prototype.click = originalAnchorClick;
  globalThis.fetch = originalFetch;
});

await run('进行中分块禁用下载操作并隐藏计划下载按钮', async () => {
  ensureDocument();
  const store = createStore('token-xyz');
  const report = buildReport({
    download: null
  });
  const runningEntry: OptimizerPlanReportChunkEntry = {
    index: 3,
    status: 'running',
    percent: 10,
    samples: null,
    updatedAt: '2024-06-02T13:00:00Z',
    completedAt: null,
    summary: {},
    download: null
  };

  const user = userEvent.setup({ document: window.document });
  const view = render(
    <Provider store={store}>
      <OptimizerPlanReportsModal
        open
        onClose={() => undefined}
        plan={plan}
        reportViews={[createReportView(report, [runningEntry])]}
        reportsStatus="succeeded"
        onRefresh={() => undefined}
      />
    </Provider>,
    { baseElement: window.document.body }
  );

  assert(view.queryByRole('button', { name: '下载 JSON' }) == null, '无计划下载链接时不展示整体下载按钮');
  const runningCard = view.getByText('Chunk 3').closest('li');
  assert(runningCard, '应渲染进行中分块卡片');
  const runningJsonButton = within(runningCard!).getByRole('button', { name: 'JSON' });
  assert(runningJsonButton.hasAttribute('disabled'), '进行中分块的下载按钮应禁用');

  await user.click(runningJsonButton);
  assert(window.document.querySelectorAll('a[download]').length === 0, '禁用按钮不应触发下载');

  view.unmount();
  await cleanup();
});
