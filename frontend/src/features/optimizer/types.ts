export type OptimizerJobStatus = 'pending' | 'running' | 'completed' | 'failed';

export type OptimizerFallbackMode = 'websocket' | 'http-polling';

export interface OptimizerParameterSpace {
  base: Record<string, unknown[]>;
  features: Record<string, Record<string, unknown[]>>;
}

export interface OptimizerMetricSet {
  sharpeRatio: number;
  maxDrawdown: number;
  totalReturn: number;
  score: number;
}

export interface OptimizerCombinationMetrics extends OptimizerMetricSet {
  /**
   * Per-horizon performance metrics populated from the optimizer payload.
   * Derived from `horizon_statistics` (and legacy `horizons` / `horizon_metrics`).
   */
  horizons: Record<string, OptimizerMetricSet>;
}

export interface OptimizerCombinationResult {
  index: number;
  feature: string | null;
  parameters: Record<string, unknown>;
  metrics: OptimizerCombinationMetrics;
}

export interface OptimizerMetricRankings {
  overall: number[];
  horizons: Record<string, number[]>;
}

export interface OptimizerResultRankings {
  sharpeRatio: OptimizerMetricRankings;
  totalReturn: OptimizerMetricRankings;
  maxDrawdown: OptimizerMetricRankings;
}

export interface OptimizerJobResultSnapshot {
  bestParameters: Record<string, unknown>;
  summary: Record<string, unknown>;
  samples: number;
  completedAt: string;
  combinations: OptimizerCombinationResult[];
  combinationsUri: string | null;
  rankings: OptimizerResultRankings;
  horizonMetrics: Record<string, OptimizerMetricSet>;
  combinationCount: number;
}

export interface OptimizerJobItem {
  id: string;
  legacyJobId: string | null;
  planId: string;
  strategyId: string;
  objective: string;
  status: OptimizerJobStatus;
  progress: number;
  createdAt: string;
  updatedAt: string;
  metadata: Record<string, unknown>;
  parameterSpace: OptimizerParameterSpace;
  result: OptimizerJobResultSnapshot | null;
  error?: string | null;
  processedCombinations?: number | null;
  totalCombinations?: number | null;
  etaSeconds?: number | null;
}

export interface OptimizerJobProgressDetail {
  samplesEvaluated?: number;
  lastParameters?: Record<string, unknown> | null;
  etaSeconds?: number | null;
  [key: string]: unknown;
}

export interface OptimizerDomCoverageEntry {
  symbol: string;
  status: string;
  samples: number;
  startAt: string | null;
  endAt: string | null;
  generatedAt: string | null;
}

export interface OptimizerDomCoverageOverview {
  symbol: string;
  summary: OptimizerDomCoverageEntry;
  files: OptimizerDomCoverageEntry[];
  fileCount: number;
  displayedFiles: number;
  totalRows: number;
  error: string | null;
}
