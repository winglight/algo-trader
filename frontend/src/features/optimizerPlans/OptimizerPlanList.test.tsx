import React from 'react';
import { renderToString } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import OptimizerPlanList from './OptimizerPlanList';
import type { OptimizerPlan } from './types';

const samplePlan: OptimizerPlan = {
  id: 'plan-1',
  legacyId: 'legacy-plan-1',
  name: '计划A',
  symbol: 'ESM4',
  algorithm: 'grid',
  baseMetrics: ['sharpe'],
  featureMetrics: ['drawdown'],
  parameters: { base: {}, features: {} },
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
  <MemoryRouter>
    <OptimizerPlanList
      plans={[samplePlan]}
      selectedId="plan-1"
      onSelect={() => undefined}
      onCreate={() => undefined}
    />
  </MemoryRouter>
);

if (!html.includes('计划A')) {
  throw new Error('计划名称应当在列表中渲染');
}

if (!html.includes('grid')) {
  throw new Error('算法字段应在列表中渲染');
}

if (!html.includes('查看详情')) {
  throw new Error('列表操作列应包含查看详情链接');
}

const fallbackHtml = renderToString(
  <MemoryRouter>
    <OptimizerPlanList
      plans={[{ ...samplePlan, id: 'plan-2', legacyId: 'legacy-plan-2', algorithm: 'random_search' }]}
      selectedId={null}
    />
  </MemoryRouter>
);

if (!fallbackHtml.includes('random_search')) {
  throw new Error('算法名称应在列表中渲染');
}

