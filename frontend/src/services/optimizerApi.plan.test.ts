import type { OptimizerJobResultPayload, OptimizerPlanPayload } from './optimizerApi';
import {
  mapOptimizerJobResultPayload,
  mapOptimizerPlanPayload,
  serializePlanMutation
} from './optimizerApi';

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

const jobResultPayload: OptimizerJobResultPayload = {
  best_parameters: { window: 5 },
  summary: {
    horizon_statistics: {
      '5m': {
        sharpe_ratio: '0.42',
        max_drawdown: '0.05',
        total_return: '0.12',
        hit_rate: 0.66
      },
      '1h': {
        sharpe_ratio: 0.38,
        max_drawdown: 0.08,
        average_return: 0.11
      }
    },
    combinations: [
      {
        index: 3,
        feature: 'ema',
        metrics: {
          score: 91,
          sharpe_ratio: 0.6,
          max_drawdown: 0.07,
          total_return: 0.18,
          horizon_statistics: {
            '5m': {
              sharpe_ratio: 0.7,
              max_drawdown: 0.04,
              total_return: 0.2
            },
            '1h': {
              sharpe_ratio: 0.31,
              max_drawdown: 0.09,
              average_return: 0.09
            }
          }
        }
      }
    ]
  },
  samples: '12',
  completed_at: '2024-03-01T00:00:00Z'
};

const mappedJobResult = mapOptimizerJobResultPayload(jobResultPayload);

if (!mappedJobResult) {
  throw new Error('任务结果应成功映射');
}

const summaryHorizons = mappedJobResult.summary.horizons as
  | Record<string, unknown>
  | undefined;

if (!summaryHorizons) {
  throw new Error('映射后的结果应将 horizon_statistics 写回 summary.horizons');
}

if (summaryHorizons !== mappedJobResult.horizonMetrics) {
  throw new Error('horizonMetrics 应与 summary.horizons 保持同步');
}

if (!Object.prototype.hasOwnProperty.call(mappedJobResult.horizonMetrics, '5m')) {
  throw new Error('horizonMetrics 应包含统计生成的分时键');
}

const horizon5m = mappedJobResult.horizonMetrics['5m'];

if (Math.abs(horizon5m.totalReturn - 0.12) > 1e-6 || Math.abs(horizon5m.sharpeRatio - 0.42) > 1e-6) {
  throw new Error('应正确解析主结果的 horizon_statistics 数值');
}

const combinationHorizon = mappedJobResult.combinations[0]?.metrics.horizons['1h'];

if (!combinationHorizon) {
  throw new Error('组合指标应包含从 horizon_statistics 转换的分时数据');
}

if (Math.abs(combinationHorizon.totalReturn - 0.09) > 1e-6) {
  throw new Error('分时收益应支持 average_return 回退');
}
