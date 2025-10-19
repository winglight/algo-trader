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
  createdAt: '2024-06-14T00:10:00.000Z',
  completedAt: '2024-06-14T00:15:00.000Z',
  report: {},
  runtime: {},
  message: null,
  combinations: [
    {
      index: 1,
      feature: 'alpha',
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
          },
          '5m': {
            sharpeRatio: 0.6,
            maxDrawdown: 0.05,
            totalReturn: 0.12,
            score: 80
          }
        }
      }
    },
    {
      index: 2,
      feature: 'beta',
      parameters: { lookback: 10 },
      metrics: {
        sharpeRatio: 0.9,
        maxDrawdown: 0.2,
        totalReturn: 0.1,
        score: 80,
        horizons: {
          '1d': {
            sharpeRatio: 0.7,
            maxDrawdown: 0.12,
            totalReturn: 0.1,
            score: 70
          },
          '5m': {
            sharpeRatio: 1.2,
            maxDrawdown: 0.06,
            totalReturn: 0.14,
            score: 85
          }
        }
      }
    },
    {
      index: 3,
      feature: 'gamma',
      parameters: { lookback: 15 },
      metrics: {
        sharpeRatio: 1.8,
        maxDrawdown: 0.15,
        totalReturn: 0.25,
        score: 88,
        horizons: {
          '1d': {
            sharpeRatio: 1.0,
            maxDrawdown: 0.09,
            totalReturn: 0.16,
            score: 82
          },
          '5m': {
            sharpeRatio: 0.3,
            maxDrawdown: 0.04,
            totalReturn: 0.11,
            score: 78
          }
        }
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

const normalizedHtml = html.replace(/<!-- -->/g, '');

assert(html.includes('导出 CSV'), '计划详情应提供 CSV 导出按钮');
assert(html.includes('最近执行记录'), '计划详情应展示历史记录区域');
assert(html.includes('查看报告/执行记录'), '计划详情应提供报告模态入口按钮');
assert(html.includes('区间统计'), '计划详情应展示区间统计信息');
assert(normalizedHtml.includes('算法：grid'), '计划详情应展示算法信息');
assert(html.includes('1d'), '计划详情应展示分时段指标');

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


await (async () => {
  ensureDocument();

  const user = userEvent.setup({ document: window.document });

  const view = render(
    <Provider store={createStore()}>
      <OptimizerPlanDetail
        plan={plan}
        reports={[report]}
        reportsStatus="succeeded"
        runStatus="idle"
        stopTaskStatus="idle"
        onRun={() => undefined}
        onEdit={() => undefined}
        onDelete={() => undefined}
      />
    </Provider>
  );

  const heading = view.getByRole('heading', { name: '组合结果' });
  const section = heading.closest('section');
  assert(section, '组合结果标题应包含在 section 中');
  const combinationTable = section?.querySelector('table');
  assert(combinationTable, '组合结果区域应渲染表格');

  const headerRows = combinationTable.querySelectorAll('thead tr');
  assert(headerRows.length === 2, '组合结果表头应包含两行');

  const firstRowHeaders = headerRows[0].querySelectorAll('th');
  assert(firstRowHeaders.length === 6, '第一行表头应包含固定列和两组时段列');
  assert(firstRowHeaders[2].textContent?.includes('总体指标'), '应包含总体指标列组');
  assert(firstRowHeaders[3].textContent?.includes('1d'), '应包含 1d 时段列组');
  assert(firstRowHeaders[4].textContent?.includes('5m'), '应包含 5m 时段列组');

  const secondRowButtons = headerRows[1].querySelectorAll('button');
  const buttonLabels = Array.from(secondRowButtons).map((button) => button.getAttribute('aria-label'));
  assert(
    buttonLabels.includes('按 总体 夏普 排序') &&
      buttonLabels.includes('按 1d 回撤 排序') &&
      buttonLabels.includes('按 5m 收益 排序'),
    '第二行应渲染总体与分时段的排序按钮'
  );

  const bodyRows = combinationTable.querySelectorAll('tbody tr');
  assert(bodyRows.length === 3, '组合表格应渲染全部组合行');
  const firstRowCells = bodyRows[0].querySelectorAll('td');
  assert(firstRowCells[5].textContent === '1.2000', '第一行应展示 1d 夏普指标');
  assert(firstRowCells[8].textContent === '0.6000', '第一行应展示 5m 夏普指标');
  assert(firstRowCells[9].textContent === '0.0500', '第一行应展示 5m 最大回撤指标');

  const sortButton = combinationTable.querySelector('button[aria-label="按 5m 夏普 排序"]');
  assert(sortButton, '应存在 5m 夏普排序按钮');

  await user.click(sortButton as HTMLButtonElement);
  const sortedDescRows = combinationTable.querySelectorAll('tbody tr');
  const descOrder = Array.from(sortedDescRows).map((row) => row.querySelectorAll('td')[1]?.textContent);
  assert(
    descOrder[0] === 'beta' && descOrder[1] === 'alpha' && descOrder[2] === 'gamma',
    '首次点击应按 5m 夏普降序排序'
  );

  await user.click(sortButton as HTMLButtonElement);
  const sortedAscRows = combinationTable.querySelectorAll('tbody tr');
  const ascOrder = Array.from(sortedAscRows).map((row) => row.querySelectorAll('td')[1]?.textContent);
  assert(
    ascOrder[0] === 'gamma' && ascOrder[1] === 'alpha' && ascOrder[2] === 'beta',
    '再次点击应按 5m 夏普升序排序'
  );

  await cleanup();
})();
