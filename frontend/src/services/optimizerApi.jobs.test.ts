import { mapOptimizerJobPayload } from './optimizerApi';

type Payload = Parameters<typeof mapOptimizerJobPayload>[0];

const payloadWithPlan: Payload = {
  id: 'job-new',
  legacy_job_id: 'legacy-job',
  plan_id: 'plan-123',
  metadata: {}
};

const mappedWithPlan = mapOptimizerJobPayload(payloadWithPlan);

if (mappedWithPlan.id !== 'job-new') {
  throw new Error('任务映射应优先使用新的 id 字段');
}

if (mappedWithPlan.legacyJobId !== 'legacy-job') {
  throw new Error('任务映射应保留 legacy_job_id 字段以兼容旧版本');
}

if (mappedWithPlan.planId !== 'plan-123') {
  throw new Error('当响应中提供 plan_id 时应直接使用该字段');
}

const legacyPayload: Payload = {
  job_id: 'legacy-job',
  metadata: { plan_id: 'legacy-plan' }
};

const mappedLegacy = mapOptimizerJobPayload(legacyPayload);

if (mappedLegacy.id !== 'legacy-job') {
  throw new Error('缺少新字段时应回退到 job_id 作为主键');
}

if (mappedLegacy.legacyJobId !== 'legacy-job') {
  throw new Error('缺少专用字段时应继续暴露 job_id 作为 legacy 标识');
}

if (mappedLegacy.planId !== 'legacy-plan') {
  throw new Error('兼容旧版服务时应从 metadata 中提取 plan_id');
}

const fallbackPayload: Payload = {
  id: 'fallback-job',
  metadata: {}
};

const mappedFallback = mapOptimizerJobPayload(fallbackPayload);

if (mappedFallback.planId !== 'fallback-job') {
  throw new Error('在缺少 plan 标识时应回退到 id 以保持可追踪性');
}

if (mappedFallback.legacyJobId !== null) {
  throw new Error('当 legacy 标识不存在时应返回 null');
}

const metadataStrategyPayload: Payload = {
  job_id: 'job-with-strategy-metadata',
  metadata: { strategy_id: 'strategy-from-metadata' }
};

const mappedStrategyMetadata = mapOptimizerJobPayload(metadataStrategyPayload);

if (mappedStrategyMetadata.strategyId !== 'strategy-from-metadata') {
  throw new Error('当缺少显式字段时应从 metadata.strategy_id 读取 strategyId');
}

const nestedStrategyPayload: Payload = {
  job_id: 'job-with-nested-strategy',
  metadata: { strategy: { id: 'nested-strategy' } }
};

const mappedNestedStrategy = mapOptimizerJobPayload(nestedStrategyPayload);

if (mappedNestedStrategy.strategyId !== 'nested-strategy') {
  throw new Error('当 strategy 嵌套在 metadata.strategy.id 时应正确提取');
}
