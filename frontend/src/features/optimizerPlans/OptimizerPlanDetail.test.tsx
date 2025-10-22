import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render, waitFor, within, type RenderResult } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import OptimizerPlanDetail from './OptimizerPlanDetail';
import type {
  OptimizerPlan,
  OptimizerPlanCombinationAggregate,
  OptimizerPlanCombinationAggregateEntry,
  OptimizerPlanDetailReportView,
  OptimizerPlanReport,
  OptimizerPlanReportChunks
} from './types';
import { buildReportChunkEntries } from './utils/chunks';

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

const createStore = (token: string | null = 'token-123') =>
  configureStore({
    reducer: {
      auth: () => ({ token })
    }
  });

const planDatasetUri = 'https://example.com/plan-dataset';

const plan: OptimizerPlan = {
  id: 'plan-1',
  legacyId: 'legacy-plan-1',
  name: '计划A',
  symbol: 'ESM4',
  algorithm: 'grid',
  baseMetrics: ['sharpe'],
  featureMetrics: ['drawdown'],
  parameters: {
    base: { lookback: [5, 10] },
    features: { drawdown: { threshold: [0.1, 0.2] } }
  },
  startDate: '2024-06-01',
  endDate: '2024-06-30',
  frequencyMinutes: 60,
  iterations: 200,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  isActive: true,
  lastRunAt: '2024-06-14T00:10:00.000Z'
};

const chunkResults: OptimizerPlanReportChunks = {
  count: 2,
  completed: 1,
  size: 50,
  completedChunks: [1],
  staging: null,
  results: {
    '1': {
      index: 1,
      summary: { score: 95 },
      samples: 120,
      combinationsUri: 'https://example.com/chunk-1.json',
      combinations: [],
      completedAt: '2024-06-14T00:15:00.000Z',
      horizons: {
        '1d': {
          sharpeRatio: 1.5,
          maxDrawdown: 0.1,
          totalReturn: 0.2,
          score: 90
        }
      }
    }
  },
  progress: {
    '2': {
      chunk: 2,
      index: 2,
      total: 2,
      percent: 50,
      status: 'running',
      updatedAt: '2024-06-14T00:20:00.000Z',
      samples: 45,
      combinationsUri: null,
      message: null
    }
  },
  combinationsUri: null
};

const baseReport: OptimizerPlanReport = {
  taskId: 'task-1',
  state: 'running',
  jobId: 'job-1',
  createdAt: '2024-06-14T00:10:00.000Z',
  completedAt: null,
  report: { objective: 'max_sharpe' },
  runtime: { duration: '5m' },
  message: null,
  combinations: [],
  summary: { evaluated: 25, bestScore: 95 },
  combinationsUri: null,
  chunks: chunkResults,
  lastProgress: { chunk: 2, percent: 50, updated_at: '2024-06-14T00:20:00.000Z', samples: 45 }
};

const createReportView = (
  reportOverrides: Partial<OptimizerPlanReport> = {},
  viewOverrides: Partial<OptimizerPlanDetailReportView> = {}
): OptimizerPlanDetailReportView => {
  const report = { ...baseReport, ...reportOverrides };
  const defaultView: OptimizerPlanDetailReportView = {
    report,
    jobSummary: report.summary ?? null,
    effectiveCombinationsUri: planDatasetUri,
    chunks: buildReportChunkEntries(report)
  };
  return { ...defaultView, ...viewOverrides };
};

const buildAggregateEntry = (
  overrides: Partial<OptimizerPlanCombinationAggregateEntry> = {}
): OptimizerPlanCombinationAggregateEntry => ({
  taskId: 'task-1',
  jobId: 'job-1',
  combinationIndex: 1,
  feature: 'base',
  completedAt: '2024-06-14T00:15:00.000Z',
  score: 95,
  metrics: {
    sharpeRatio: 1.5,
    maxDrawdown: 0.1,
    totalReturn: 0.2,
    score: 95
  },
  summary: { samples: 120 },
  horizons: {
    '1d': {
      score: 90,
      sharpeRatio: 1.4
    }
  },
  parameters: { lookback: 5 },
  ...overrides
});

const buildAggregate = (
  overrides: Partial<OptimizerPlanCombinationAggregate> = {}
): OptimizerPlanCombinationAggregate => ({
  planId: plan.id,
  total: 25,
  offset: 0,
  limit: 10,
  sortBy: 'metric:score',
  sortOrder: 'desc',
  metrics: ['score', 'sharpeRatio', 'maxDrawdown', 'totalReturn'],
  summaryFields: ['samples'],
  horizonFields: { '1d': ['score'] },
  entries: [buildAggregateEntry(), buildAggregateEntry({ taskId: 'task-2', combinationIndex: 2, score: 90 })],
  ...overrides
});

interface CombinationEntryPayload {
  taskId?: string | null;
  jobId?: string | null;
  combinationIndex?: number | null;
  feature?: string | null;
  completedAt?: string | null;
  score?: number | null;
  metrics?: Record<string, unknown> | null;
  summary?: Record<string, unknown> | null;
  horizons?: Record<string, Record<string, unknown>> | null;
  parameters?: Record<string, unknown> | null;
}

interface CombinationListPayload {
  planId?: string | null;
  total?: number | null;
  offset?: number | null;
  limit?: number | null;
  sortBy?: string | null;
  sortOrder?: string | null;
  metrics?: unknown;
  summaryFields?: unknown;
  horizonFields?: unknown;
  entries?: CombinationEntryPayload[] | null;
}

const buildAggregateEntryPayload = (
  overrides: Partial<CombinationEntryPayload> = {}
): CombinationEntryPayload => ({
  taskId: 'task-1',
  jobId: 'job-1',
  combinationIndex: 1,
  feature: 'base',
  completedAt: '2024-06-14T00:15:00.000Z',
  score: 95,
  metrics: {
    sharpeRatio: 1.5,
    maxDrawdown: 0.1,
    totalReturn: 0.2,
    score: 95
  },
  summary: { samples: 120 },
  horizons: {
    '1d': {
      score: 90,
      sharpeRatio: 1.4
    }
  },
  parameters: { lookback: 5 },
  ...overrides
});

const buildAggregatePayload = (
  overrides: Partial<CombinationListPayload> = {}
): CombinationListPayload => ({
  planId: plan.id,
  total: 25,
  offset: 0,
  limit: 10,
  sortBy: 'metric:score',
  sortOrder: 'desc',
  metrics: ['score', 'sharpeRatio', 'maxDrawdown', 'totalReturn'],
  summaryFields: ['samples'],
  horizonFields: { '1d': ['score'] },
  entries: [buildAggregateEntryPayload(), buildAggregateEntryPayload({ taskId: 'task-2', combinationIndex: 2, score: 90 })],
  ...overrides
});

const defaultProps: React.ComponentProps<typeof OptimizerPlanDetail> = {
  plan,
  reportViews: [createReportView()],
  reportsStatus: 'succeeded',
  runStatus: 'idle',
  stopTaskStatus: 'idle',
  combinationAggregates: buildAggregate(),
  combinationAggregatesStatus: 'succeeded',
  combinationAggregatesError: undefined,
  onRefreshReports: () => undefined,
  onRefreshCombinationAggregates: () => undefined,
  onViewReports: () => undefined,
  onRun: () => undefined,
  onStop: () => undefined,
  onStart: () => undefined,
  onStopTask: () => undefined,
  onDelete: () => undefined,
  onEdit: () => undefined
};

const fetchCalls: Array<{ url: string; init?: RequestInit }> = [];
const fetchQueue: Array<() => Promise<Response>> = [];

const enqueueJsonResponse = (
  payload: unknown,
  init: { status?: number; headers?: Record<string, string> } = {}
) => {
  fetchQueue.push(async () =>
    new Response(JSON.stringify(payload), {
      status: init.status ?? 200,
      headers: { 'content-type': 'application/json', ...(init.headers ?? {}) }
    })
  );
};

const enqueueBlobResponse = (
  content: string,
  init: { status?: number; headers?: Record<string, string>; filename?: string } = {}
) => {
  const headers: Record<string, string> = {
    'content-type': init.headers?.['content-type'] ?? 'application/json'
  };
  if (init.filename) {
    headers['content-disposition'] = `attachment; filename="${init.filename}"`;
  }
  fetchQueue.push(async () =>
    new Response(content, {
      status: init.status ?? 200,
      headers
    })
  );
};

const resetFetchState = () => {
  fetchCalls.length = 0;
  fetchQueue.length = 0;
};

const originalFetch = globalThis.fetch;

globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url ?? '';
  const handler = fetchQueue.shift();
  assert(handler, `Unexpected fetch: ${url}`);
  fetchCalls.push({ url, init });
  return handler();
}) as typeof fetch;

const originalCreateObjectURL = URL.createObjectURL;
const originalRevokeObjectURL = URL.revokeObjectURL;

(URL.createObjectURL as unknown) = () => 'blob:mock-url';
(URL.revokeObjectURL as unknown) = () => undefined;
(window.HTMLAnchorElement.prototype as { click: () => void }).click = () => undefined;

const renderDetail = (
  props: Partial<React.ComponentProps<typeof OptimizerPlanDetail>> = {}
): RenderResult => {
  ensureDocument();
  const store = createStore();
  return render(
    <Provider store={store}>
      <OptimizerPlanDetail {...defaultProps} {...props} />
    </Provider>
  );
};

const user = userEvent.setup({ document: window.document });

await (async () => {
  enqueueJsonResponse(buildAggregatePayload());
  enqueueJsonResponse(buildAggregatePayload());

  const view = renderDetail();

  const baseline = fetchCalls.length;

  await user.click(view.getByRole('button', { name: '组合结果' }));
  await waitFor(() => {
    if (fetchCalls.length !== baseline + 1) {
      throw new Error('组合结果展开后应触发一次懒加载请求');
    }
  });
  await view.findByText('Chunk 列表');

  const totalCard = await view.findByText('组合总数');
  const cardWrapper = totalCard.closest('div');
  assert(cardWrapper, '概览卡容器应存在');
  assert(within(cardWrapper).getByText('25') != null, '概览卡应显示组合总数');

  const chunk1 = await view.findByText('Chunk 1');
  const chunk1Item = chunk1.closest('li');
  assert(chunk1Item, 'chunk 列表应渲染已完成项');
  assert(within(chunk1Item).getByText('已完成') != null, '完成的 chunk 应显示状态标签');
  assert(within(chunk1Item).getByText('进度：100%') != null, '完成的 chunk 应显示 100% 进度');
  assert(within(chunk1Item).getByRole('button', { name: '下载 CSV' }).getAttribute('disabled') == null, '有数据的 chunk 下载按钮应启用');

  const chunk2 = await view.findByText('Chunk 2');
  const chunk2Item = chunk2.closest('li');
  assert(chunk2Item, 'chunk 列表应渲染运行中项');
  assert(within(chunk2Item).getByText('运行中') != null, '运行中的 chunk 应显示状态标签');
  assert(within(chunk2Item).getByText('进度：50.0%') != null, '运行中的 chunk 应显示实时进度');
  assert(within(chunk2Item).getByRole('button', { name: '下载 JSON' }).hasAttribute('disabled'), '缺少下载链接的 chunk 按钮应禁用');

  cleanup();
  resetFetchState();
  ensureDocument();
})();

await (async () => {
  enqueueJsonResponse(buildAggregatePayload());
  enqueueJsonResponse(buildAggregatePayload());
  enqueueJsonResponse(
    buildAggregatePayload({
      offset: 10,
      entries: [
        buildAggregateEntryPayload({
          taskId: 'task-3',
          combinationIndex: 3,
          score: 88,
          metrics: { sharpeRatio: 1.2, maxDrawdown: 0.12, totalReturn: 0.18, score: 88 },
          summary: { samples: 80 }
        })
      ]
    })
  );
  enqueueJsonResponse(
    buildAggregatePayload({
      sortOrder: 'asc',
      entries: [
        buildAggregateEntryPayload({
          taskId: 'task-4',
          combinationIndex: 4,
          score: 70,
          metrics: { sharpeRatio: 0.9, maxDrawdown: 0.2, totalReturn: 0.1, score: 70 },
          summary: { samples: 60 }
        })
      ]
    })
  );

  const view = renderDetail();

  let baseline = fetchCalls.length;

  await user.click(view.getByRole('button', { name: '组合结果' }));
  await waitFor(() => {
    if (fetchCalls.length !== baseline + 1) {
      throw new Error('首次展开应触发一次流式组合请求');
    }
  });
  baseline = fetchCalls.length;
  const firstCall = fetchCalls[fetchCalls.length - 1];
  assert(firstCall.url.includes(planDatasetUri), '首次请求应访问组合数据地址');
  assert(!firstCall.init || !firstCall.init.body, '初次请求应使用 GET 参数');
  const firstTaskCells = await view.findAllByText('task-1');
  assert(firstTaskCells.length > 0, '初始数据应包含 task-1 行');

  await user.click(view.getByRole('button', { name: '下一页' }));
  await waitFor(() => {
    if (fetchCalls.length !== baseline + 1) {
      throw new Error('翻页应触发第二次请求');
    }
  });
  baseline = fetchCalls.length;
  const secondCall = fetchCalls[fetchCalls.length - 1];
  assert(secondCall.url.includes('offset=10') || secondCall.url.includes('page=2'), '翻页请求应携带偏移参数');
  const pageTwoCells = await view.findAllByText('task-3');
  assert(pageTwoCells.length > 0, '翻页后应展示 task-3 数据');

  await user.click(view.getByRole('button', { name: '总体 评分排序' }));
  await waitFor(() => {
    if (fetchCalls.length !== baseline + 1) {
      throw new Error('排序应触发第三次请求');
    }
  });
  baseline = fetchCalls.length;
  const thirdCall = fetchCalls[fetchCalls.length - 1];
  assert(thirdCall.url.includes('sort'), '排序请求应包含排序字段');
  assert(/order=/i.test(thirdCall.url), '排序请求应包含顺序参数');
  const sortedCells = await view.findAllByText('task-4');
  assert(sortedCells.length > 0, '排序后应展示 task-4 数据');

  cleanup();
  resetFetchState();
  ensureDocument();
})();

await (async () => {
  enqueueJsonResponse(buildAggregatePayload());
  enqueueJsonResponse(buildAggregatePayload());
  enqueueBlobResponse('plan-data', { filename: 'plan.json' });
  enqueueJsonResponse({ detail: '网络错误' }, { status: 500 });

  const view = renderDetail();

  let baseline = fetchCalls.length;

  await user.click(view.getByRole('button', { name: '组合结果' }));
  await waitFor(() => {
    if (fetchCalls.length !== baseline + 1) {
      throw new Error('展开组合结果时应先加载概览数据');
    }
  });
  baseline = fetchCalls.length;

  const planButtons = view.getAllByRole('button', { name: '下载 JSON' });
  assert(planButtons.length > 0, '应渲染计划级下载按钮');
  await user.click(planButtons[0]);
  await waitFor(() => {
    if (fetchCalls.length !== baseline + 1) {
      throw new Error('计划下载应触发 fetch 请求');
    }
  });
  baseline = fetchCalls.length;
  const planDownloadCall = fetchCalls[fetchCalls.length - 1];
  assert(planDownloadCall.url.includes('format=json'), '计划下载应请求 JSON 格式');
  assert(!planDownloadCall.url.includes('chunk='), '计划下载不应携带 chunk 参数');

  const chunk1 = await view.findByText('Chunk 1');
  const chunk1Item = chunk1.closest('li');
  assert(chunk1Item, '应能定位第一个 chunk 项');
  const chunkJsonButton = within(chunk1Item).getByRole('button', { name: '下载 JSON' });
  await user.click(chunkJsonButton);
  await waitFor(() => {
    if (fetchCalls.length !== baseline + 1) {
      throw new Error('chunk 下载应触发额外请求');
    }
  });
  baseline = fetchCalls.length;
  const chunkDownloadCall = fetchCalls[fetchCalls.length - 1];
  assert(chunkDownloadCall.url.includes('chunk=1'), 'chunk 下载应包含 chunk 序号');
  assert(await view.findByText('网络错误'), '下载失败时应展示错误提示');
  await waitFor(() => {
    if (chunkJsonButton.getAttribute('disabled') != null) {
      throw new Error('错误后 chunk 下载按钮应恢复可点击');
    }
  });

  cleanup();
  resetFetchState();
  ensureDocument();
})();

(URL.createObjectURL as unknown) = originalCreateObjectURL;
(URL.revokeObjectURL as unknown) = originalRevokeObjectURL;

globalThis.fetch = originalFetch;
