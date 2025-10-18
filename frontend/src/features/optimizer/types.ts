export type OptimizerJobStatus = 'pending' | 'running' | 'completed' | 'failed';

export type OptimizerFallbackMode = 'websocket' | 'http-polling';

export interface OptimizerParameterSpace {
  base: Record<string, unknown[]>;
  features: Record<string, Record<string, unknown[]>>;
}

export interface OptimizerCombinationMetrics {
  sharpeRatio: number;
  maxDrawdown: number;
  totalReturn: number;
  score: number;
}

export interface OptimizerCombinationResult {
  index: number;
  feature: string | null;
  parameters: Record<string, unknown>;
  metrics: OptimizerCombinationMetrics;
}

export interface OptimizerResultRankings {
  sharpeRatio: number[];
  totalReturn: number[];
  maxDrawdown: number[];
}

export interface OptimizerJobResultSnapshot {
  bestParameters: Record<string, unknown>;
  metrics: Record<string, unknown>;
  samples: number;
  completedAt: string;
  combinations: OptimizerCombinationResult[];
  rankings: OptimizerResultRankings;
  combinationCount: number;
}

export interface OptimizerJobItem {
  id: string;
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
}

export interface OptimizerJobProgressDetail {
  samplesEvaluated?: number;
  lastParameters?: Record<string, unknown> | null;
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
