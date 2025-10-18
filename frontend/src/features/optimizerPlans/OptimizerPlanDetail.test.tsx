import React from 'react';
import { JSDOM } from 'jsdom';
import { cleanup, render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { renderToString } from 'react-dom/server';
import OptimizerPlanDetail from './OptimizerPlanDetail';
import type { OptimizerPlan, OptimizerPlanReport } from './types';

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
  name: '计划A',
  strategy: 'mean-reversion',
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
        score: 95
      }
    }
  ]
};

const html = renderToString(
  <Provider store={createStore()}>
    <OptimizerPlanDetail
      plan={plan}
      reports={[report]}
      reportsStatus="succeeded"
      runStatus="idle"
      stopTaskStatus="idle"
      onRun={() => undefined}
      onEdit={() => undefined}
      onStart={() => undefined}
      onStop={() => undefined}
      onDelete={() => undefined}
    />
  </Provider>
);

assert(html.includes('导出 CSV'), '计划详情应提供 CSV 导出按钮');
assert(html.includes('最近执行记录'), '计划详情应展示历史记录区域');
assert(html.includes('查看报告/执行记录'), '计划详情应提供报告模态入口按钮');
assert(html.includes('区间统计'), '计划详情应展示区间统计信息');

const fallbackHtml = renderToString(
  <Provider store={createStore()}>
    <OptimizerPlanDetail
      plan={{ ...plan, strategy: '  ' }}
      reports={[report]}
      reportsStatus="succeeded"
      runStatus="idle"
      stopTaskStatus="idle"
      onRun={() => undefined}
      onEdit={() => undefined}
      onStart={() => undefined}
      onStop={() => undefined}
      onDelete={() => undefined}
    />
  </Provider>
);

assert(fallbackHtml.includes('未指定'), '计划详情应在策略缺失时展示默认标签');

await (async () => {
  const baseProps = {
    reports: [report],
    reportsStatus: 'succeeded' as const,
    runStatus: 'idle' as const,
    stopTaskStatus: 'idle' as const,
    onRun: () => undefined,
    onEdit: () => undefined,
    onDelete: () => undefined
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
    const runningReport: OptimizerPlanReport = {
      ...report,
      state: 'running',
      completedAt: null
    };

    const user = userEvent.setup({ document: window.document });

    const onRunCalls: number[] = [];
    const onStopTaskCalls: string[] = [];

    ensureDocument();

    const store = createStore();

    const view = render(
      <Provider store={store}>
        <OptimizerPlanDetail
          plan={plan}
          reports={[runningReport]}
          reportsStatus="succeeded"
          runStatus="idle"
          stopTaskStatus="idle"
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

    ensureDocument();

    const view = render(
      <Provider store={createStore()}>
        <OptimizerPlanDetail
          plan={plan}
          reports={[runningReport]}
          reportsStatus="succeeded"
          runStatus="idle"
          stopTaskStatus="loading"
        />
      </Provider>
    );

    const stopTaskButton = view.getByRole('button', { name: '停止中...' });
    assert(stopTaskButton.hasAttribute('disabled'), '停止中时按钮应禁用');

    await cleanup();
  })();

