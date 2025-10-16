export type OptimizerJobStatus = 'pending' | 'running' | 'completed' | 'failed';

export type OptimizerFallbackMode = 'websocket' | 'http-polling';

export interface OptimizerJobResultSnapshot {
  bestParameters: Record<string, unknown>;
  metrics: Record<string, unknown>;
  samples: number;
  completedAt: string;
}

export interface OptimizerJobItem {
  id: string;
  strategyId: string;
  objective: string;
  status: OptimizerJobStatus;
  progress: number;
  createdAt: string;
  updatedAt: string;
  metadata: Record<string, unknown>;
  parameterSpace: Record<string, unknown[]>;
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
