import React from 'react';
import { renderToString } from 'react-dom/server';
import StrategiesPanel from './StrategiesPanel';
import type { StrategyItem, StrategyRuntimeDetail } from '../types';

const assert = (condition: unknown, message: string): void => {
  if (!condition) {
    throw new Error(message);
  }
};

const strategy: StrategyItem = {
  id: 'demo/dom',
  name: 'Demo DOM',
  symbol: 'ES',
  status: 'running',
  mode: 'live',
  returnRate: 0,
  enabled: true,
  active: true,
  tags: null,
  dataSource: null,
  filePath: null,
  strategyOrigin: null,
  templateId: null,
  schedule: null,
  parameters: null,
  metricsSnapshot: null,
  performanceSnapshot: null,
  lastUpdatedAt: null,
  lastSignal: null,
  triggerCount: null,
  lastTriggeredAt: null
};

const runtimeDetail: StrategyRuntimeDetail = {
  strategyId: 'demo/dom',
  status: { active: true, enabled: true },
  snapshot: {
    summary: {
      is_receiving_data: true,
      awaiting_data: false,
      data_label: 'DOM',
      runtime_seconds: 10
    },
    data_push: {
      status_reason: 'Missing DOM stream',
      status_cause: 'Coordinator refresh pending',
      status_cause_code: 'subscription_failed'
    },
    logs: [
      {
        id: 'warn-1',
        level: 'WARN',
        tone: 'warning',
        timestamp: '2024-05-01T00:00:00Z',
        message: 'DOM stream inactive; awaiting coordinator refresh'
      }
    ],
    stop_levels: null
  }
};

const html = renderToString(
  <StrategiesPanel
    strategies={[strategy]}
    onInspect={() => undefined}
    onEdit={() => undefined}
    onToggle={() => undefined}
    onCreate={() => undefined}
    runtimeById={{ 'demo/dom': runtimeDetail }}
  />
);

assert(html.includes('Dom: Off'), 'StrategiesPanel should surface an Off runtime status when the latest log tone is warning');
assert(
  html.includes('Coordinator refresh pending'),
  'StrategiesPanel runtime markup should include the last failure cause for operator awareness'
);

console.log('StrategiesPanel runtime status tests passed');
