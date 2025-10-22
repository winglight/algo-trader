import { mapOptimizerJobPayload } from './optimizerApi';

type Payload = Parameters<typeof mapOptimizerJobPayload>[0];

const run = (name: string, fn: () => void) => {
  try {
    fn();
  } catch (error) {
    if (error instanceof Error) {
      error.message = `${name}: ${error.message}`;
    }
    throw error;
  }
};

const expectEqual = (condition: boolean, message: string) => {
  if (!condition) {
    throw new Error(message);
  }
};

run('mapOptimizerJobPayload 优先读取新字段', () => {
  const payloadWithPlan: Payload = {
    id: 'job-new',
    legacy_job_id: 'legacy-job',
    plan_id: 'plan-123',
    metadata: {}
  };

  const mappedWithPlan = mapOptimizerJobPayload(payloadWithPlan);
  expectEqual(mappedWithPlan.id === 'job-new', '任务映射应优先使用新的 id 字段');
  expectEqual(mappedWithPlan.legacyJobId === 'legacy-job', '任务映射应保留 legacy_job_id 字段');
  expectEqual(mappedWithPlan.planId === 'plan-123', '当响应中提供 plan_id 时应直接使用该字段');
});

run('mapOptimizerJobPayload 兼容 legacy 字段', () => {
  const legacyPayload: Payload = {
    job_id: 'legacy-job',
    metadata: { plan_id: 'legacy-plan' }
  };

  const mappedLegacy = mapOptimizerJobPayload(legacyPayload);
  expectEqual(mappedLegacy.id === 'legacy-job', '缺少新字段时应回退到 job_id 作为主键');
  expectEqual(mappedLegacy.legacyJobId === 'legacy-job', '应继续暴露 job_id 作为 legacy 标识');
  expectEqual(mappedLegacy.planId === 'legacy-plan', '兼容旧版服务时应从 metadata 中提取 plan_id');
});

run('mapOptimizerJobPayload 缺少 planId 时回退', () => {
  const fallbackPayload: Payload = {
    id: 'fallback-job',
    metadata: {}
  };

  const mappedFallback = mapOptimizerJobPayload(fallbackPayload);
  expectEqual(mappedFallback.planId === 'fallback-job', '缺少 plan 标识时应回退到 id 以保持可追踪性');
  expectEqual(mappedFallback.legacyJobId === null, '当 legacy 标识不存在时应返回 null');
});

run('mapOptimizerJobPayload 从 metadata 中提取 strategyId', () => {
  const metadataStrategyPayload: Payload = {
    job_id: 'job-with-strategy-metadata',
    metadata: { strategy_id: 'strategy-from-metadata' }
  };

  const mappedStrategyMetadata = mapOptimizerJobPayload(metadataStrategyPayload);
  expectEqual(
    mappedStrategyMetadata.strategyId === 'strategy-from-metadata',
    '当缺少显式字段时应从 metadata.strategy_id 读取 strategyId'
  );

  const nestedStrategyPayload: Payload = {
    job_id: 'job-with-nested-strategy',
    metadata: { strategy: { id: 'nested-strategy' } }
  };

  const mappedNestedStrategy = mapOptimizerJobPayload(nestedStrategyPayload);
  expectEqual(
    mappedNestedStrategy.strategyId === 'nested-strategy',
    '当 strategy 嵌套在 metadata.strategy.id 时应正确提取'
  );
});
