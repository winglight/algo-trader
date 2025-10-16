import { serializePlanMutation } from './optimizerApi';

type Payload = ReturnType<typeof serializePlanMutation>;

const payloadWithoutStrategy: Payload = serializePlanMutation({ name: '计划A', strategy: '   ' });

if (Object.prototype.hasOwnProperty.call(payloadWithoutStrategy, 'strategy')) {
  throw new Error('空策略值不应被序列化到请求负载中');
}

const payloadWithStrategy: Payload = serializePlanMutation({ strategy: ' breakout ' });

if (payloadWithStrategy.strategy !== 'breakout') {
  throw new Error('应序列化去除空白后的策略 ID');
}
