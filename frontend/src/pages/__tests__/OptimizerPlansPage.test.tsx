import React from 'react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { MemoryRouter } from 'react-router-dom';
import { cleanup, fireEvent, render } from '@testing-library/react';
import { JSDOM } from 'jsdom';

import OptimizerPlansPage from '../OptimizerPlansPage';
import authReducer from '@store/slices/authSlice';
import optimizerPlansReducer from '@store/slices/optimizerPlansSlice';
import optimizerReducer from '@store/slices/optimizerSlice';
import type { OptimizerPlan, OptimizerPlanReport } from '@features/optimizerPlans/types';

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

type Assertion = (condition: unknown, message: string) => asserts condition;

const assert: Assertion = (condition, message) => {
  if (!condition) {
    throw new Error(message);
  }
};

const plan: OptimizerPlan = {
  id: 'plan-1',
  legacyId: 'legacy-plan-1',
  name: '测试计划',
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
  combinations: [],
  summary: {},
  combinationsUri: null,
  chunks: null,
  lastProgress: null
};

const createStore = () => {
  const baseAuthState = authReducer(undefined, { type: '@@INIT' });
  const baseOptimizerPlansState = optimizerPlansReducer(undefined, { type: '@@INIT' });
  const baseOptimizerState = optimizerReducer(undefined, { type: '@@INIT' });

  const store = configureStore({
    reducer: {
      auth: authReducer,
      optimizer: optimizerReducer,
      optimizerPlans: optimizerPlansReducer
    },
    preloadedState: {
      auth: {
        ...baseAuthState,
        status: 'authenticated',
        token: 'token'
      },
      optimizer: baseOptimizerState,
      optimizerPlans: {
        ...baseOptimizerPlansState,
        status: 'succeeded',
        plans: [plan],
        selectedPlanId: plan.id,
        reports: { [plan.id]: [report] },
        reportsStatus: 'succeeded'
      }
    }
  });

  const originalDispatch = store.dispatch;
  store.dispatch = ((action: unknown) => {
    if (typeof action === 'function') {
      return Promise.resolve();
    }
    return originalDispatch(action as never);
  }) as typeof store.dispatch;

  return store;
};

await (async () => {
  const store = createStore();

  const container = window.document.createElement('div');
  window.document.body.appendChild(container);

  const view = render(
    <Provider store={store}>
      <MemoryRouter>
        <OptimizerPlansPage />
      </MemoryRouter>
    </Provider>,
    { container }
  );

  const openButton = await view.findByRole('button', { name: '查看报告/执行记录' });
  fireEvent.click(openButton);

  const planNameOccurrences = view.getAllByText(plan.name);
  assert(planNameOccurrences.length >= 1, '点击查看报告按钮后应展示计划详情');

  await cleanup();
})();
