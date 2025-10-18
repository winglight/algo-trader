import type { OptimizerPlanPayload } from './optimizerApi';
import { mapOptimizerPlanPayload, serializePlanMutation } from './optimizerApi';

type Payload = ReturnType<typeof serializePlanMutation>;

const payloadWithoutStrategy: Payload = serializePlanMutation({ name: '计划A', strategy: '   ' });

if (Object.prototype.hasOwnProperty.call(payloadWithoutStrategy, 'strategy')) {
  throw new Error('空策略值不应被序列化到请求负载中');
}

const payloadWithStrategy: Payload = serializePlanMutation({ strategy: ' breakout ' });

if (payloadWithStrategy.strategy !== 'breakout') {
  throw new Error('应序列化去除空白后的策略 ID');
}

const createPlanPayload = (overrides: OptimizerPlanPayload = {}): OptimizerPlanPayload => ({
  id: 'plan-1',
  name: '计划B',
  symbol: 'btcusdt',
  algorithm: 'grid',
  parameters: { base: {}, features: {} },
  ...overrides
});

const planWithoutStrategy = mapOptimizerPlanPayload(createPlanPayload({ strategy: '   ' }));

if (planWithoutStrategy.strategy !== '') {
  throw new Error('空白策略字段应映射为空字符串以触发默认标签');
}

const planWithMissingStrategy = mapOptimizerPlanPayload(createPlanPayload());

if (planWithMissingStrategy.strategy !== '') {
  throw new Error('缺失的策略字段应映射为空字符串以触发默认标签');
}

const planWithValidStrategy = mapOptimizerPlanPayload(createPlanPayload({ strategy: ' swing ' }));

if (planWithValidStrategy.strategy !== 'swing') {
  throw new Error('有效策略字段应保留去除空白后的值');
}
