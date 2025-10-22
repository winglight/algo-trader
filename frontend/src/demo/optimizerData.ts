import type {
  OptimizerDomCoverageEntry,
  OptimizerDomCoverageOverview,
  OptimizerJobItem,
  OptimizerJobResultSnapshot,
  OptimizerMetricSet,
  OptimizerCombinationResult
} from '@features/optimizer/types';
import type {
  OptimizerPlan,
  OptimizerPlanReport,
  OptimizerPlanCombinationAggregate,
  OptimizerPlanCombinationAggregateEntry
} from '@features/optimizerPlans/types';
import type { OptimizerJobResultResponseData } from '@services/optimizerApi';

const iso = (date: Date): string => date.toISOString();

// ----- Demo Plans -----
const demoPlans: OptimizerPlan[] = [
  {
    id: 'PL-001',
    legacyId: null,
    name: 'AAPL 随机搜索演示',
    symbol: 'AAPL',
    algorithm: 'RandomSearch',
    baseMetrics: ['sharpeRatio', 'totalReturn', 'maxDrawdown', 'score'],
    featureMetrics: ['RSI', 'MACD'],
    parameters: {
      base: {
        lookback: 120,
        riskLimit: 0.02,
        stopLoss: 0.01
      },
      features: {
        RSI: {
          period: 14,
          threshold: 30
        },
        MACD: {
          fast: 12,
          slow: 26,
          signal: 9
        }
      }
    },
    startDate: '2024-01-01T00:00:00Z',
    endDate: '2024-12-31T23:59:59Z',
    frequencyMinutes: 30,
    iterations: 300,
    createdAt: iso(new Date(Date.now() - 86_400_000 * 60)),
    updatedAt: iso(new Date()),
    isActive: true,
    lastRunAt: iso(new Date(Date.now() - 86_400_000))
  },
  {
    id: 'PL-002',
    legacyId: null,
    name: 'MSFT 贝叶斯优化演示',
    symbol: 'MSFT',
    algorithm: 'BayesianOptimization',
    baseMetrics: ['sharpeRatio', 'totalReturn', 'maxDrawdown', 'score'],
    featureMetrics: ['BollingerBands'],
    parameters: {
      base: {
        lookback: 90,
        riskLimit: 0.015,
        stopLoss: 0.008
      },
      features: {
        BollingerBands: {
          period: 20,
          deviation: 2
        }
      }
    },
    startDate: '2024-03-01T00:00:00Z',
    endDate: '2024-10-01T00:00:00Z',
    frequencyMinutes: 60,
    iterations: 200,
    createdAt: iso(new Date(Date.now() - 86_400_000 * 45)),
    updatedAt: iso(new Date()),
    isActive: false,
    lastRunAt: null
  }
];

// ----- Demo Reports -----
const demoReportsByPlan: Record<string, OptimizerPlanReport[]> = {
  'PL-001': [
    {
      taskId: 'TASK-APL-001',
      state: 'completed',
      jobId: 'JOB-APL-1',
      createdAt: iso(new Date(Date.now() - 86_400_000 * 2)),
      completedAt: iso(new Date(Date.now() - 86_400_000)),
      report: { successfulCombinations: 40, testedCombinations: 120 },
      runtime: { totalSeconds: 842 },
      message: null,
      summary: {
        bestScore: 0.84,
        bestSharpe: 2.1,
        averageReturn: 0.12
      },
      download: { uri: '/api/optimizer/pl-001/report.json', id: 'DL-APL-001' },
      chunks: null,
      lastProgress: null
    },
    {
      taskId: 'TASK-APL-002',
      state: 'running',
      jobId: 'JOB-APL-2',
      createdAt: iso(new Date(Date.now() - 21_600_000)),
      completedAt: null,
      report: null,
      runtime: { totalSeconds: 324 },
      message: '正在评估组合…',
      summary: { progressPercent: 45 },
      download: null,
      chunks: {
        count: 5,
        completed: 2,
        size: 50,
        completedChunks: [1, 2],
        staging: null,
        results: {},
        progress: {},
        download: null
      },
      lastProgress: { percent: 45 }
    }
  ],
  'PL-002': [
    {
      taskId: 'TASK-MSFT-001',
      state: 'completed',
      jobId: 'JOB-MSFT-1',
      createdAt: iso(new Date(Date.now() - 86_400_000 * 3)),
      completedAt: iso(new Date(Date.now() - 86_400_000 * 2)),
      report: { successfulCombinations: 30, testedCombinations: 80 },
      runtime: { totalSeconds: 615 },
      message: null,
      summary: {
        bestScore: 0.76,
        bestSharpe: 1.8,
        averageReturn: 0.08
      },
      download: { uri: '/api/optimizer/pl-002/report.json', id: 'DL-MSFT-001' },
      chunks: null,
      lastProgress: null
    }
  ]
};

// ----- Demo Jobs & Results -----
const buildHorizonSet = (base: OptimizerMetricSet): Record<string, OptimizerMetricSet> => ({
  '1D': base,
  '1W': {
    sharpeRatio: Math.max(0, base.sharpeRatio * 0.8),
    totalReturn: base.totalReturn * 1.2,
    maxDrawdown: base.maxDrawdown * 1.1,
    score: Math.max(0, base.score * 0.95)
  },
  '1M': {
    sharpeRatio: Math.max(0, base.sharpeRatio * 0.7),
    totalReturn: base.totalReturn * 1.6,
    maxDrawdown: base.maxDrawdown * 1.4,
    score: Math.max(0, base.score * 0.9)
  }
});

const combosAapl: OptimizerCombinationResult[] = [
  {
    index: 0,
    feature: 'RSI',
    parameters: { period: 14, threshold: 30 },
    metrics: {
      sharpeRatio: 2.1,
      totalReturn: 0.24,
      maxDrawdown: 0.06,
      score: 0.84,
      horizons: buildHorizonSet({ sharpeRatio: 2.1, totalReturn: 0.24, maxDrawdown: 0.06, score: 0.84 })
    }
  },
  {
    index: 1,
    feature: 'MACD',
    parameters: { fast: 12, slow: 26, signal: 9 },
    metrics: {
      sharpeRatio: 1.7,
      totalReturn: 0.18,
      maxDrawdown: 0.07,
      score: 0.72,
      horizons: buildHorizonSet({ sharpeRatio: 1.7, totalReturn: 0.18, maxDrawdown: 0.07, score: 0.72 })
    }
  },
  {
    index: 2,
    feature: null,
    parameters: { lookback: 120, riskLimit: 0.02, stopLoss: 0.01 },
    metrics: {
      sharpeRatio: 1.4,
      totalReturn: 0.12,
      maxDrawdown: 0.08,
      score: 0.58,
      horizons: buildHorizonSet({ sharpeRatio: 1.4, totalReturn: 0.12, maxDrawdown: 0.08, score: 0.58 })
    }
  }
];

const resultAapl: OptimizerJobResultSnapshot = {
  bestParameters: { feature: 'RSI', period: 14, threshold: 30 },
  summary: {
    successfulCombinations: 40,
    testedCombinations: 120,
    bestScore: 0.84,
    bestSharpe: 2.1
  },
  samples: 300,
  completedAt: iso(new Date(Date.now() - 86_400_000)),
  combinations: combosAapl,
  combinationsUri: null,
  rankings: {
    sharpeRatio: { overall: [0, 1, 2], horizons: { '1D': [0, 1, 2], '1W': [0, 1, 2], '1M': [0, 1, 2] } },
    totalReturn: { overall: [0, 1, 2], horizons: { '1D': [0, 1, 2], '1W': [0, 1, 2], '1M': [0, 1, 2] } },
    maxDrawdown: { overall: [0, 1, 2], horizons: { '1D': [0, 1, 2], '1W': [0, 1, 2], '1M': [0, 1, 2] } }
  },
  horizonMetrics: buildHorizonSet({ sharpeRatio: 2.05, totalReturn: 0.22, maxDrawdown: 0.07, score: 0.8 }),
  combinationCount: combosAapl.length
};

const demoJobs: OptimizerJobItem[] = [
  {
    id: 'JOB-APL-1',
    legacyJobId: null,
    planId: 'PL-001',
    strategyId: 'buy_the_dip',
    objective: 'maximize_sharpe',
    status: 'completed',
    progress: 100,
    createdAt: iso(new Date(Date.now() - 86_400_000 * 2)),
    updatedAt: iso(new Date(Date.now() - 86_400_000)),
    metadata: { symbol: 'AAPL' },
    parameterSpace: {
      base: { lookback: [60, 90, 120], stopLoss: [0.01, 0.02], riskLimit: [0.01, 0.02, 0.03] },
      features: {
        RSI: { period: [10, 14, 20], threshold: [25, 30, 35] },
        MACD: { fast: [8, 12, 16], slow: [20, 26, 32], signal: [9] }
      }
    },
    result: resultAapl,
    error: null
  },
  {
    id: 'JOB-APL-2',
    legacyJobId: null,
    planId: 'PL-001',
    strategyId: 'buy_the_dip',
    objective: 'maximize_return',
    status: 'running',
    progress: 45,
    createdAt: iso(new Date(Date.now() - 21_600_000)),
    updatedAt: iso(new Date()),
    metadata: { symbol: 'AAPL' },
    parameterSpace: {
      base: { lookback: [60, 90, 120], stopLoss: [0.008, 0.01, 0.015], riskLimit: [0.01, 0.015, 0.02] },
      features: { RSI: { period: [10, 14, 20], threshold: [25, 30, 35] } }
    },
    result: null,
    error: null
  },
  {
    id: 'JOB-MSFT-1',
    legacyJobId: null,
    planId: 'PL-002',
    strategyId: 'momentum',
    objective: 'maximize_score',
    status: 'completed',
    progress: 100,
    createdAt: iso(new Date(Date.now() - 86_400_000 * 3)),
    updatedAt: iso(new Date(Date.now() - 86_400_000 * 2)),
    metadata: { symbol: 'MSFT' },
    parameterSpace: {
      base: { lookback: [30, 60, 90], stopLoss: [0.005, 0.008, 0.01], riskLimit: [0.01, 0.015] },
      features: { BollingerBands: { period: [10, 20, 30], deviation: [1.5, 2, 2.5] } }
    },
    result: {
      bestParameters: { feature: 'BollingerBands', period: 20, deviation: 2 },
      summary: { successfulCombinations: 30, testedCombinations: 80, bestScore: 0.76, bestSharpe: 1.8 },
      samples: 200,
      completedAt: iso(new Date(Date.now() - 86_400_000 * 2)),
      combinations: [
        {
          index: 0,
          feature: 'BollingerBands',
          parameters: { period: 20, deviation: 2 },
          metrics: {
            sharpeRatio: 1.8,
            totalReturn: 0.18,
            maxDrawdown: 0.05,
            score: 0.76,
            horizons: buildHorizonSet({ sharpeRatio: 1.8, totalReturn: 0.18, maxDrawdown: 0.05, score: 0.76 })
          }
        }
      ],
      combinationsUri: null,
      rankings: {
        sharpeRatio: { overall: [0], horizons: { '1D': [0], '1W': [0], '1M': [0] } },
        totalReturn: { overall: [0], horizons: { '1D': [0], '1W': [0], '1M': [0] } },
        maxDrawdown: { overall: [0], horizons: { '1D': [0], '1W': [0], '1M': [0] } }
      },
      horizonMetrics: buildHorizonSet({ sharpeRatio: 1.75, totalReturn: 0.16, maxDrawdown: 0.06, score: 0.72 }),
      combinationCount: 1
    },
    error: null
  }
];

// ----- Demo DOM Coverage -----
const demoDomCoverage: Record<string, OptimizerDomCoverageEntry[]> = {
  AAPL: [
    {
      symbol: 'AAPL',
      status: 'ok',
      samples: 1200,
      startAt: '2024-01-02T13:00:00Z',
      endAt: '2024-06-15T16:00:00Z',
      generatedAt: iso(new Date(Date.now() - 86_400_000))
    },
    {
      symbol: 'AAPL',
      status: 'ok',
      samples: 800,
      startAt: '2024-06-16T13:00:00Z',
      endAt: '2024-12-31T16:00:00Z',
      generatedAt: iso(new Date(Date.now() - 21_600_000))
    }
  ],
  MSFT: [
    {
      symbol: 'MSFT',
      status: 'ok',
      samples: 1500,
      startAt: '2024-03-01T09:30:00Z',
      endAt: '2024-10-01T16:00:00Z',
      generatedAt: iso(new Date(Date.now() - 172_800_000))
    }
  ],
  TSLA: [
    {
      symbol: 'TSLA',
      status: 'ok',
      samples: 600,
      startAt: '2024-05-01T09:30:00Z',
      endAt: '2024-09-01T16:00:00Z',
      generatedAt: iso(new Date(Date.now() - 86_400_000 * 3))
    }
  ]
};

// ----- Demo Combination Aggregates -----
const toAggregateEntry = (
  planId: string,
  combo: OptimizerCombinationResult,
  jobId: string
): OptimizerPlanCombinationAggregateEntry => ({
  taskId: `${planId}:${jobId}`,
  jobId,
  combinationIndex: combo.index,
  feature: combo.feature,
  completedAt: iso(new Date(Date.now() - 60_000 * (combo.index + 1))),
  score: combo.metrics.score,
  metrics: {
    sharpeRatio: combo.metrics.sharpeRatio,
    totalReturn: combo.metrics.totalReturn,
    maxDrawdown: combo.metrics.maxDrawdown,
    score: combo.metrics.score
  },
  summary: {
    samples: 300,
    iterations: 120,
    objective: 'maximize_score'
  },
  horizons: Object.fromEntries(
    Object.entries(combo.metrics.horizons).map(([horizon, m]) => [
      horizon,
      {
        sharpeRatio: m.sharpeRatio,
        totalReturn: m.totalReturn,
        maxDrawdown: m.maxDrawdown,
        score: m.score
      }
    ])
  ),
  parameters: combo.parameters
});

const buildAggregateFromJob = (job: OptimizerJobItem): OptimizerPlanCombinationAggregate | null => {
  if (!job.result) {
    return null;
  }
  const entries = job.result.combinations.map((c) => toAggregateEntry(job.planId, c, job.id));
  const horizonFields: Record<string, string[]> = {};
  const metricKeys: (keyof OptimizerMetricSet)[] = ['sharpeRatio', 'totalReturn', 'maxDrawdown', 'score'];
  for (const [horizon, m] of Object.entries(job.result.horizonMetrics)) {
    horizonFields[horizon] = metricKeys
      .filter((k) => m[k] !== undefined)
      .map((k) => k as string);
  }
  return {
    planId: job.planId,
    total: entries.length,
    offset: 0,
    limit: entries.length,
    sortBy: 'metrics.score',
    sortOrder: 'desc',
    metrics: ['sharpeRatio', 'totalReturn', 'maxDrawdown', 'score'],
    summaryFields: ['samples', 'iterations', 'objective'],
    horizonFields,
    entries
  };
};

// ----- Exports -----
export const getDemoOptimizerJobs = (): OptimizerJobItem[] => demoJobs;

export const getDemoOptimizerJob = (jobId: string): OptimizerJobItem | undefined => {
  return demoJobs.find((j) => j.id === jobId);
};

export const getDemoOptimizerJobResult = (jobId: string): OptimizerJobResultResponseData => {
  const job = demoJobs.find((j) => j.id === jobId);
  if (!job) {
    return {
      jobId,
      legacyJobId: null,
      planId: 'unknown',
      status: 'failed',
      result: null,
      error: '演示数据中未找到该任务'
    };
  }
  return {
    jobId: job.id,
    legacyJobId: job.legacyJobId,
    planId: job.planId,
    status: job.status,
    result: job.result,
    error: job.error
  };
};

export const getDemoOptimizerDomCoverage = (symbol: string): OptimizerDomCoverageEntry[] => {
  return demoDomCoverage[symbol] ? [...demoDomCoverage[symbol]] : [];
};

export const getDemoOptimizerDomCoverageOverview = (): OptimizerDomCoverageOverview[] => {
  const overviews: OptimizerDomCoverageOverview[] = [];
  for (const [symbol, files] of Object.entries(demoDomCoverage)) {
    const summary = files[files.length - 1] ?? {
      symbol,
      status: 'missing',
      samples: 0,
      startAt: null,
      endAt: null,
      generatedAt: null
    };
    const fileCount = files.length;
    const totalRows = files.reduce((acc, f) => acc + (f.samples || 0), 0);
    overviews.push({
      symbol,
      summary,
      files,
      fileCount,
      displayedFiles: Math.min(fileCount, 3),
      totalRows,
      error: null
    });
  }
  return overviews;
};

export const getDemoOptimizerPlans = (): OptimizerPlan[] => demoPlans;

export const getDemoOptimizerPlanReports = (planId: string): OptimizerPlanReport[] => {
  return demoReportsByPlan[planId] ? [...demoReportsByPlan[planId]] : [];
};

export const getDemoOptimizerCombinationAggregate = (
  planId: string
): OptimizerPlanCombinationAggregate => {
  const job = demoJobs.find((j) => j.planId === planId && j.result);
  const aggregate = job ? buildAggregateFromJob(job) : null;
  if (aggregate) {
    return aggregate;
  }
  // Fallback: build a minimal empty aggregate
  return {
    planId,
    total: 0,
    offset: 0,
    limit: 0,
    sortBy: 'metrics.score',
    sortOrder: 'desc',
    metrics: ['sharpeRatio', 'totalReturn', 'maxDrawdown', 'score'],
    summaryFields: ['samples', 'iterations', 'objective'],
    horizonFields: {},
    entries: []
  };
};