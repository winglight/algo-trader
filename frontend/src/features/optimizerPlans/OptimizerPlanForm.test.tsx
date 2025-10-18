import React from 'react';
import { renderToString } from 'react-dom/server';
import { Provider } from 'react-redux';
import { configureStore } from '@reduxjs/toolkit';
import OptimizerPlanForm, { resolveDefaultDateRange } from './OptimizerPlanForm';
import type { OptimizerPlan } from './types';

const plan: OptimizerPlan = {
  id: 'plan-1',
  name: '计划A',
  strategy: 'mean-reversion',
  symbol: 'ESM4',
  algorithm: 'grid',
  baseMetrics: ['obi5'],
  featureMetrics: ['stacking'],
  parameters: { base: { lookback: [5, 10] }, features: { stacking: { intensity: [0.3, 0.4] } } },
  startDate: '2024-06-01',
  endDate: '2024-06-30',
  frequencyMinutes: 60,
  iterations: 200,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  isActive: true,
  lastRunAt: '2024-06-14T00:10:00.000Z'
};

const store = configureStore({
  reducer: {
    auth: () => ({ token: 'token' }),
    optimizerPlans: () => ({
      plans: [plan],
      status: 'succeeded',
      error: null,
      selectedPlanId: null,
      mutationStatus: 'idle',
      mutationError: null,
      runStatus: 'idle',
      runError: null,
      stopTaskStatus: 'idle',
      stopTaskError: null,
      reports: {},
      reportsStatus: 'idle',
      reportsError: null
    })
  }
});

const html = renderToString(
  <Provider store={store}>
    <OptimizerPlanForm plan={plan} onSubmit={() => Promise.resolve()} submitLabel="更新计划" />
  </Provider>
);

if (!html.includes('更新计划')) {
  throw new Error('表单应显示自定义提交按钮标签');
}

if (!html.includes('lookback')) {
  throw new Error('表单应展示已有参数字段');
}

const emptyStore = configureStore({
  reducer: {
    auth: () => ({ token: 'token' }),
    optimizerPlans: () => ({
      plans: [],
      status: 'idle',
      error: null,
      selectedPlanId: null,
      mutationStatus: 'idle',
      mutationError: null,
      runStatus: 'idle',
      runError: null,
      stopTaskStatus: 'idle',
      stopTaskError: null,
      reports: {},
      reportsStatus: 'idle',
      reportsError: null
    })
  }
});

const { startDate: defaultStart, endDate: defaultEnd } = resolveDefaultDateRange();

const defaultHtml = renderToString(
  <Provider store={emptyStore}>
    <OptimizerPlanForm plan={null} onSubmit={() => Promise.resolve()} />
  </Provider>
);

if (!defaultHtml.includes(`value="${defaultStart}"`)) {
  throw new Error('新建计划时应默认填充开始日期');
}

if (!defaultHtml.includes(`value="${defaultEnd}"`)) {
  throw new Error('新建计划时应默认填充结束日期');
}

if (!defaultHtml.includes('value="1440"')) {
  throw new Error('新建计划时应默认填充执行频率 1440 分钟');
}

