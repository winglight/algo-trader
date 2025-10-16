import React from 'react';
import { renderToString } from 'react-dom/server';
import OptimizerPlanDetail from './OptimizerPlanDetail';
import type { OptimizerPlan, OptimizerPlanReport } from './types';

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
  <OptimizerPlanDetail
    plan={plan}
    reports={[report]}
    reportsStatus="succeeded"
    runStatus="idle"
    onRun={() => undefined}
    onEdit={() => undefined}
    onStart={() => undefined}
    onStop={() => undefined}
    onDelete={() => undefined}
  />
);

if (!html.includes('导出 CSV')) {
  throw new Error('计划详情应提供 CSV 导出按钮');
}

if (!html.includes('最近执行记录')) {
  throw new Error('计划详情应展示历史记录区域');
}

if (!html.includes('查看报告/执行记录')) {
  throw new Error('计划详情应提供报告模态入口按钮');
}

const fallbackHtml = renderToString(
  <OptimizerPlanDetail
    plan={{ ...plan, strategy: '  ' }}
    reports={[report]}
    reportsStatus="succeeded"
    runStatus="idle"
    onRun={() => undefined}
    onEdit={() => undefined}
    onStart={() => undefined}
    onStop={() => undefined}
    onDelete={() => undefined}
  />
);

if (!fallbackHtml.includes('未指定')) {
  throw new Error('计划详情应在策略缺失时展示默认标签');
}

