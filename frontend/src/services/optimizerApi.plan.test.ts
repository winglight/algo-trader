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

const planWithoutStrategy = mapOptimizerPlanPayload({
  id: 'plan-empty-strategy',
  name: '未命名计划',
  symbol: 'btcusdt',
  algorithm: 'grid',
  base_metrics: [],
  feature_metrics: [],
  parameters: { base: {}, features: {} },
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-02T00:00:00Z'
});

if (planWithoutStrategy.strategy !== '') {
  throw new Error('缺省策略字段应映射为空字符串');
}

const planWithBlankStrategy = mapOptimizerPlanPayload({
  id: 'plan-blank-strategy',
  name: '未命名计划',
  strategy: '   ',
  symbol: 'btcusdt',
  algorithm: 'grid',
  base_metrics: [],
  feature_metrics: [],
  parameters: { base: {}, features: {} },
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-02T00:00:00Z'
});

if (planWithBlankStrategy.strategy !== '') {
  throw new Error('无效策略字段应映射为空字符串');
}
