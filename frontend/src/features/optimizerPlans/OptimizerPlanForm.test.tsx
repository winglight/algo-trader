import React from 'react';
import { renderToString } from 'react-dom/server';
import OptimizerPlanForm from './OptimizerPlanForm';
import type { OptimizerPlan } from './types';

const plan: OptimizerPlan = {
  id: 'plan-1',
  name: '计划A',
  strategy: 'mean-reversion',
  symbol: 'ESM4',
  algorithm: 'grid',
  baseMetrics: ['sharpe'],
  featureMetrics: ['drawdown'],
  parameters: { lookback: [5, 10] },
  startDate: '2024-06-01',
  endDate: '2024-06-30',
  frequencyMinutes: 60,
  iterations: 200,
  createdAt: '2024-06-14T00:00:00.000Z',
  updatedAt: '2024-06-14T00:05:00.000Z',
  isActive: true,
  lastRunAt: '2024-06-14T00:10:00.000Z'
};

const html = renderToString(
  <OptimizerPlanForm plan={plan} onSubmit={() => Promise.resolve()} submitLabel="更新计划" />
);

if (!html.includes('更新计划')) {
  throw new Error('表单应显示自定义提交按钮标签');
}

if (!html.includes('lookback')) {
  throw new Error('表单应展示已有参数字段');
}

