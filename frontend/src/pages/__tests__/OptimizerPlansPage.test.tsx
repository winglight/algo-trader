import React from 'react';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import { MemoryRouter } from 'react-router-dom';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { JSDOM } from 'jsdom';

import OptimizerPlansPage from '../OptimizerPlansPage';
import authReducer from '@store/slices/authSlice';
import optimizerPlansReducer from '@store/slices/optimizerPlansSlice';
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
  name: '测试计划',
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
  combinations: []
};

const createStore = () => {
  const baseAuthState = authReducer(undefined, { type: '@@INIT' });
  const baseOptimizerState = optimizerPlansReducer(undefined, { type: '@@INIT' });

  const store = configureStore({
    reducer: {
      auth: authReducer,
      optimizerPlans: optimizerPlansReducer
    },
    preloadedState: {
      auth: {
        ...baseAuthState,
        status: 'authenticated',
        token: 'token',
        showLoginDialog: false
      },
      optimizerPlans: {
        ...baseOptimizerState,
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
  const user = userEvent.setup();

  render(
    <Provider store={store}>
      <MemoryRouter>
        <OptimizerPlansPage />
      </MemoryRouter>
    </Provider>
  );

  const openButton = await screen.findByRole('button', { name: '查看报告/执行记录' });
  await user.click(openButton);

  const dialog = await screen.findByRole('dialog', { name: `${plan.name} - 报告列表` });
  assert(dialog != null, '点击查看报告按钮后应展示报告弹窗');

  await cleanup();
})();
