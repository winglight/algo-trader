import type { OptimizerCombinationResult, OptimizerMetricSet } from '@features/optimizer/types';
export type { OptimizerCombinationResult } from '@features/optimizer/types';

export interface OptimizerPlanDownloadReference {
  uri: string | null;
  id: string | null;
  chunk?: number | null;
}

export interface OptimizerPlanParameters {
  base: Record<string, unknown>;
  features: Record<string, Record<string, unknown>>;
}

export interface OptimizerPlan {
  id: string;
  legacyId: string | null;
  name: string;
  symbol: string;
  algorithm: string;
  baseMetrics: string[];
  featureMetrics: string[];
  parameters: OptimizerPlanParameters;
  startDate: string | null;
  endDate: string | null;
  frequencyMinutes: number | null;
  iterations: number | null;
  createdAt: string;
  updatedAt: string;
  isActive: boolean;
  lastRunAt: string | null;
}

export interface OptimizerPlanReportChunkResult {
  index: number | null;
  summary: Record<string, unknown>;
  samples: number | null;
  download: OptimizerPlanDownloadReference | null;
  completedAt: string | null;
  horizons?: Record<string, OptimizerMetricSet>;
}

export interface OptimizerPlanReportChunkProgress {
  chunk: number | null;
  index: number | null;
  total: number | null;
  percent: number | null;
  status: string | null;
  updatedAt: string | null;
  samples: number | null;
  download: OptimizerPlanDownloadReference | null;
  message?: string | null;
}

export interface OptimizerPlanReportChunks {
  count: number | null;
  completed: number | null;
  size: number | null;
  completedChunks: number[];
  staging: OptimizerPlanReportChunkResult | null;
  results: Record<string, OptimizerPlanReportChunkResult>;
  progress: Record<string, OptimizerPlanReportChunkProgress>;
  download: OptimizerPlanDownloadReference | null;
}

export interface OptimizerPlanReport {
  taskId: string;
  state: string;
  jobId: string | null;
  createdAt: string;
  completedAt: string | null;
  report: Record<string, unknown> | null;
  runtime: Record<string, unknown> | null;
  message: string | null;
  summary: Record<string, unknown>;
  download: OptimizerPlanDownloadReference | null;
  chunks: OptimizerPlanReportChunks | null;
  lastProgress: Record<string, unknown> | null;
}

export interface OptimizerPlanRunResult {
  plan: OptimizerPlan;
  report: OptimizerPlanReport;
}

export type OptimizerPlanReportChunkStatus = 'completed' | 'running' | 'pending';

export interface OptimizerPlanReportChunkEntry {
  index: number;
  status: OptimizerPlanReportChunkStatus;
  percent: number | null;
  samples: number | null;
  updatedAt: string | null;
  completedAt: string | null;
  summary: Record<string, unknown>;
  download: OptimizerPlanDownloadReference | null;
}

export interface OptimizerPlanDetailReportView {
  report: OptimizerPlanReport;
  jobSummary: Record<string, unknown> | null;
  effectiveDownload: OptimizerPlanDownloadReference | null;
  chunks: OptimizerPlanReportChunkEntry[];
}

export type OptimizerPlanCombinationFieldValue = number | string | null;

export interface OptimizerPlanCombinationAggregateEntry {
  taskId: string;
  jobId: string | null;
  combinationIndex: number | null;
  feature: string | null;
  completedAt: string | null;
  score: number | null;
  metrics: Record<string, OptimizerPlanCombinationFieldValue>;
  summary: Record<string, OptimizerPlanCombinationFieldValue>;
  horizons: Record<string, Record<string, OptimizerPlanCombinationFieldValue>>;
  parameters: Record<string, unknown>;
}

export interface OptimizerPlanCombinationAggregate {
  planId: string;
  total: number;
  offset: number;
  limit: number;
  sortBy: string;
  sortOrder: 'asc' | 'desc';
  metrics: string[];
  summaryFields: string[];
  horizonFields: Record<string, string[]>;
  entries: OptimizerPlanCombinationAggregateEntry[];
}
