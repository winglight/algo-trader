import { mapOptimizerJobPayload } from './optimizerApi';

type Payload = Parameters<typeof mapOptimizerJobPayload>[0];

const payloadWithPlan: Payload = {
  job_id: 'job-new',
  plan_id: 'plan-123',
  metadata: {}
};

const mappedWithPlan = mapOptimizerJobPayload(payloadWithPlan);

if (mappedWithPlan.planId !== 'plan-123') {
  throw new Error('当响应中提供 plan_id 时应直接使用该字段');
}

const legacyPayload: Payload = {
  job_id: 'legacy-job',
  metadata: { plan_id: 'legacy-plan' }
};

const mappedLegacy = mapOptimizerJobPayload(legacyPayload);

if (mappedLegacy.planId !== 'legacy-plan') {
  throw new Error('兼容旧版服务时应从 metadata 中提取 plan_id');
}

const fallbackPayload: Payload = {
  job_id: 'fallback-job',
  metadata: {}
};

const mappedFallback = mapOptimizerJobPayload(fallbackPayload);

if (mappedFallback.planId !== 'fallback-job') {
  throw new Error('在缺少 plan 标识时应回退到 job_id 以保持可追踪性');
}
