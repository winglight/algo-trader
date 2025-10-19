import type { OptimizerPlanPayload } from './optimizerApi';
import { mapOptimizerPlanPayload, serializePlanMutation } from './optimizerApi';

type Payload = ReturnType<typeof serializePlanMutation>;

const serialized: Payload = serializePlanMutation({
  name: '计划A',
  symbol: 'ESM4',
  algorithm: 'grid',
  baseMetrics: ['sharpe'],
  featureMetrics: ['drawdown'],
  frequencyMinutes: 60,
  iterations: 120
});

if (serialized.symbol !== 'ESM4') {
  throw new Error('序列化后的标的应与输入匹配');
}

if (serialized.algorithm !== 'grid') {
  throw new Error('序列化后的算法应与输入匹配');
}

if (!Array.isArray(serialized.base_metrics) || serialized.base_metrics[0] !== 'sharpe') {
  throw new Error('基础指标应序列化为 snake_case 字段');
}

const createPlanPayload = (overrides: OptimizerPlanPayload = {}): OptimizerPlanPayload => ({
  id: 'plan-1',
  plan_id: 'legacy-plan-1',
  legacy_plan_id: 'legacy-plan-1',
  name: '计划B',
  symbol: 'btcusdt',
  algorithm: ' grid ',
  parameters: { base: {}, features: {} },
  ...overrides
});

const mappedPlan = mapOptimizerPlanPayload(createPlanPayload());

if (mappedPlan.algorithm !== 'grid') {
  throw new Error('算法字段应在映射时自动去除空白');
}

if (mappedPlan.symbol !== 'BTCUSDT') {
  throw new Error('标的应在映射时统一为大写');
}

if (mappedPlan.legacyId !== 'legacy-plan-1') {
  throw new Error('映射后的计划应保留 legacy 标识符');
}
