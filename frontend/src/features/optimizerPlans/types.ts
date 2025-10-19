import type { OptimizerCombinationResult } from '@features/optimizer/types';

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

export interface OptimizerPlanReport {
  taskId: string;
  state: string;
  createdAt: string;
  completedAt: string | null;
  report: Record<string, unknown> | null;
  runtime: Record<string, unknown> | null;
  message: string | null;
  combinations: OptimizerCombinationResult[];
}

export interface OptimizerPlanRunResult {
  plan: OptimizerPlan;
  report: OptimizerPlanReport;
}
