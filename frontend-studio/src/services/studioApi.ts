import { resolveApiUrl } from './config';

export interface StudioWorkspaceSummary {
  workspaceId: string;
  name: string;
  strategyName: string;
  boundStrategyId?: string | null;
  boundStrategyName?: string | null;
  online: boolean;
  origin?: StudioWorkflowOriginDefinition;
  updatedAt?: string | null;
}

export interface StudioWorkspaceListResponse {
  items: StudioWorkspaceSummary[];
  selectedWorkspaceId?: string | null;
}

export interface StudioWorkflowSummary {
  workflowId: string;
  name: string;
  category?: string;
  description?: string | null;
  tags: string[];
  status?: 'draft' | 'active' | 'archived';
  publishable: boolean;
  sourceWorkspaceId: string;
  boundStrategyId?: string | null;
  boundStrategyName?: string | null;
  online: boolean;
  origin?: StudioWorkflowOriginDefinition;
  metadata?: Record<string, unknown>;
  updatedAt?: string | null;
}

export interface StudioWorkflowListResponse {
  items: StudioWorkflowSummary[];
  total: number;
  page?: number | null;
  pageSize?: number | null;
}

export interface StudioWorkflowNodeDefinition {
  nodeId: string;
  type: string;
  title: string;
  description?: string | null;
  enabled: boolean;
  config: Record<string, unknown>;
}

export interface StudioWorkflowEdgeDefinition {
  fromNodeId: string;
  toNodeId: string;
  toInputKey: string;
  fromPath?: string;
}

export interface StudioWorkflowConfigDefinition {
  assetFamily?: string | null;
  runtimeMode?: 'research' | 'backtest' | 'paper' | 'live' | 'replay' | null;
  timezone?: string | null;
  stateful?: boolean | null;
  positionScope?: string | null;
  previewSupported?: boolean | null;
  simulationSupported?: boolean | null;
  liveTradingEnabled?: boolean | null;
}

export interface StudioUniverseSpecDefinition {
  symbols: string[];
  instrumentType?: string | null;
  exchange?: string | null;
  currency?: string | null;
  primaryTimeframe?: string | null;
}

export interface StudioSubscriptionTargetDefinition {
  subscriptionId?: string | null;
  symbol: string;
  stream: 'bars' | 'ticker' | 'dom' | 'news' | 'calendar' | 'custom';
  timeframe?: string | null;
  historyLookback?: string | null;
  realtimeRequired?: boolean;
  metadata?: Record<string, unknown>;
}

export interface StudioRuntimeSpecsDefinition {
  riskSpec?: Record<string, unknown>;
  eeSpec?: Record<string, unknown>;
  orderSpec?: Record<string, unknown>;
}

export interface StudioWorkflowOriginDefinition {
  sourceType?: 'manual' | 'preset' | 'agent_generated' | 'imported';
  presetId?: string | null;
  presetVersion?: string | null;
  presetName?: string | null;
  agentId?: string | null;
}

export interface StudioPackageBindingDefinition {
  packageKey?: string | null;
  versionLabel?: string | null;
}

export interface StudioWorkflowDefinition {
  workflowId: string;
  name: string;
  category?: string;
  description?: string | null;
  tags: string[];
  status?: 'draft' | 'active' | 'archived';
  executionProfile: {
    mode: 'research' | 'backtest' | 'paper' | 'live' | 'replay';
    symbol?: string | null;
    timeframe?: string | null;
    duration?: string | null;
    timezone?: string | null;
    maxConcurrency?: number | null;
    subscriptionTargets?: StudioSubscriptionTargetDefinition[];
  };
  workflowConfig?: StudioWorkflowConfigDefinition;
  universeSpec?: StudioUniverseSpecDefinition;
  dataSubscriptionSpec?: {
    subscriptions: StudioSubscriptionTargetDefinition[];
  };
  runtimeSpecs?: StudioRuntimeSpecsDefinition;
  simulationSpec?: Record<string, unknown>;
  metricsSpec?: Record<string, unknown>;
  tradePlan?: Record<string, unknown>;
  runtimeBindings?: Record<string, unknown>;
  uiLayout?: Record<string, unknown>;
  origin?: StudioWorkflowOriginDefinition;
  packageBinding?: StudioPackageBindingDefinition;
  nodes: StudioWorkflowNodeDefinition[];
  edges: StudioWorkflowEdgeDefinition[];
  outputNodeId?: string | null;
  layout?: Record<string, unknown>;
  settings?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
}

export interface StudioWorkflowDetailResponse {
  workflow: StudioWorkflowDefinition;
  sourceWorkspaceId: string;
  versionNumber?: number | null;
  syncedToPreset?: boolean;
  syncedToPresetAt?: string | null;
  activeVersionNumber?: number | null;
  latestVersionNumber?: number | null;
  isActiveVersion?: boolean;
  isLatestVersion?: boolean;
  updatedAt?: string | null;
}

export interface StudioWorkflowVersionSummary {
  workflowId: string;
  version: number;
  changeNote?: string | null;
  syncedToPreset: boolean;
  syncedToPresetAt?: string | null;
  isActiveVersion: boolean;
  isLatestVersion: boolean;
  updatedAt?: string | null;
}

export interface StudioWorkflowVersionListResponse {
  workflowId: string;
  page: number;
  pageSize: number;
  total: number;
  items: StudioWorkflowVersionSummary[];
}

export interface StudioWorkflowValidationIssue {
  severity: 'error' | 'warning';
  path: string;
  message: string;
}

export interface StudioWorkflowValidateResponse {
  ok: boolean;
  workflowId: string;
  issues: StudioWorkflowValidationIssue[];
  normalizedWorkflow: StudioWorkflowDefinition;
}

export interface StudioSpecTemplateListResponse {
  kind: 'risk' | 'ee';
  items: Array<Record<string, unknown>>;
}

export interface StudioRiskEEValidateResponse {
  ok: boolean;
  issues: StudioWorkflowValidationIssue[];
  normalizedSpec: Record<string, unknown>;
}

export interface StudioEffectiveRuntimePreviewResponse {
  specHash: string;
  riskManagementSpec: Record<string, unknown>;
  exitEngineSpec?: Record<string, unknown> | null;
  orderSpec: Record<string, unknown>;
  simulationSpec: Record<string, unknown>;
  issues: StudioWorkflowValidationIssue[];
}

export interface StudioWorkflowBindingResolutionResponse {
  workflowId: string;
  items: Array<{
    nodeId: string;
    nodeType: string;
    inputs: Array<{
      inputKey: string;
      sourceType: string;
      sourceValue?: string | null;
      transform?: string | null;
    }>;
    configKeys: string[];
  }>;
}

export interface StudioNodeRegistryResponse {
  items: Array<{
    nodeType: string;
    title: string;
    category: string;
    description: string;
    inputKeys: string[];
    optionalInputKeys?: string[];
    configSchema: Record<string, unknown>;
    outputSchema: Record<string, unknown>;
    inputContracts?: Record<string, Record<string, unknown>>;
    outputContract?: Record<string, unknown>;
  }>;
}

export interface StudioWorkspaceDetail {
  workspaceId: string;
  name: string;
  strategyName: string;
  notes?: string | null;
  strategySpecHash?: string | null;
  strategySpecUpdatedAt?: string | null;
  binding?: {
    strategyId?: string | null;
    strategyName?: string | null;
    online: boolean;
  };
}

export interface StudioWorkspaceResponse {
  workspace: StudioWorkspaceDetail;
  updatedAt?: string | null;
}

export interface StudioSpecSubscriptionSummary {
  subscriptionId: string;
  symbol: string;
  stream: string;
  timeframe?: string | null;
  historyLookback?: string | null;
  realtimeRequired: boolean;
  source?: string | null;
}

export interface StudioSpecNodeSummary {
  nodeId: string;
  nodeType: string;
  title: string;
  inputKeys: string[];
  outputObjectType: string;
  enabled: boolean;
}

export interface StudioMountedRiskSummary {
  strategyRuleCount: number;
  assetRuleCount: number;
  globalRuleCount: number;
}

export interface StudioSpecSummaryResponse {
  workspaceId: string;
  workflowId: string;
  workflowName: string;
  schemaVersion: string;
  specHash: string;
  generatedAt?: string | null;
  mappings: Record<string, unknown>;
  subscriptions: StudioSpecSubscriptionSummary[];
  nodes: StudioSpecNodeSummary[];
  mountedRisk: StudioMountedRiskSummary;
  executionWiring: Record<string, unknown>;
}

export interface StudioRiskSpecRulePayload {
  ruleId: string;
  scope: string;
  symbol?: string | null;
  enabled: boolean;
  ruleType: string;
  config: Record<string, unknown>;
  notes?: string | null;
}

export interface StudioRiskSpecSummaryResponse {
  specVersion: string;
  generatedAt: string;
  symbol?: string | null;
  strategyRules: StudioRiskSpecRulePayload[];
  assetRules: StudioRiskSpecRulePayload[];
  globalRules: StudioRiskSpecRulePayload[];
  exitTemplates: StudioRiskSpecRulePayload[];
  globalSettings: Record<string, unknown>;
  globalStatus: Record<string, unknown>;
  haltDiagnostics: Record<string, unknown>;
  simulationSettings: Record<string, unknown>;
  guardrails?: Record<string, unknown> | null;
}

export interface StudioSimulationTemplate {
  template_id: string;
  name: string;
  enabled: boolean;
  config: Record<string, unknown>;
}

export interface StudioWorkflowNodeRun {
  nodeId: string;
  nodeType: string;
  status: 'completed' | 'failed' | 'skipped';
  inputs: Record<string, unknown>;
  output?: unknown;
  metrics?: Record<string, unknown>;
  error?: string | null;
  durationMs?: number | null;
  startedAt?: string | null;
  finishedAt?: string | null;
}

export interface StudioWorkflowRunState {
  runId: string;
  workflowId: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'validated';
  startedAt: string;
  finishedAt?: string | null;
  outputNodeId?: string | null;
  output?: unknown;
  nodeRuns: StudioWorkflowNodeRun[];
  validationIssues: Array<{ severity: string; path: string; message: string }>;
  error?: string | null;
}

export interface StudioWorkflowRunResponse {
  run: StudioWorkflowRunState;
}

export interface StudioWorkflowRunListResponse {
  items: StudioWorkflowRunState[];
}

export interface StudioWorkflowNodeRunListResponse {
  runId: string;
  items: StudioWorkflowNodeRun[];
}

export interface StudioWorkflowRunEvent {
  runId: string;
  workflowId?: string;
  nodeId?: string;
  nodeType?: string;
  kind: string;
  status?: string;
  timestamp?: string;
  metrics?: Record<string, unknown>;
  error?: string | null;
}

export interface StudioWorkflowRunEventListResponse {
  runId: string;
  items: StudioWorkflowRunEvent[];
}

export interface StudioBacktestRunSummary {
  runId: string;
  batchId?: string | null;
  workflowId: string;
  workflowVersion?: number | null;
  strategyName: string;
  symbols: string[];
  timeframe: string;
  timeframes?: string[];
  startTime?: string | null;
  endTime?: string | null;
  eeVariantId?: string | null;
  status: 'queued' | 'running' | 'completed' | 'passed' | 'failed' | 'cancelled';
  progress: number;
  processedBars: number;
  totalBars: number;
  currentBarTime?: string | null;
  liveTradeCount: number;
  statusMessage?: string | null;
  totalPnl?: number | null;
  winRate?: number | null;
  evaluation?: Record<string, unknown>;
  reportAvailable?: boolean;
  specHash?: string | null;
  createdAt: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  updatedAt: string;
  error?: string | null;
}

export interface StudioBacktestRunsResponse {
  items: StudioBacktestRunSummary[];
  total: number;
  page?: number;
  pageSize?: number;
}

export interface StudioBacktestRunResponse {
  run: StudioBacktestRunSummary;
  request?: Record<string, unknown> | null;
}

export interface StudioSimulationRunSummary {
  runId: string;
  workflowId: string;
  workflowVersion?: number | null;
  strategyName: string;
  templateId: string;
  symbols: string[];
  timeframe: string;
  timeframes?: string[];
  startTime?: string | null;
  endTime?: string | null;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled';
  progress: number;
  statusMessage?: string | null;
  verdict?: 'ready' | 'watch' | 'not_ready' | null;
  confidenceScore?: number | null;
  createdAt: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  updatedAt: string;
  error?: string | null;
}

export interface StudioSimulationRunsResponse {
  items: StudioSimulationRunSummary[];
  total: number;
}

export interface StudioSimulationRunResponse {
  run: StudioSimulationRunSummary;
}

export interface StudioSimulationLogEntry {
  logId: string;
  timestamp: string;
  level: string;
  message: string;
  context: Record<string, unknown>;
}

export interface StudioSimulationStageResult {
  stageId: string;
  status: string;
  progress: number;
  summary: Record<string, unknown>;
  diagnostics: Record<string, unknown>;
  startedAt?: string | null;
  finishedAt?: string | null;
  updatedAt?: string | null;
}

export interface StudioSimulationReport {
  runId: string;
  workflow: Record<string, unknown>;
  window: Record<string, unknown>;
  template: Record<string, unknown>;
  verdict: 'ready' | 'watch' | 'not_ready';
  confidenceScore: number;
  stageSummaries: Array<Record<string, unknown>>;
  signalDiagnostics: Record<string, unknown>;
  riskDiagnostics: Record<string, unknown>;
  exitDiagnostics: Record<string, unknown>;
  orderDiagnostics: Record<string, unknown>;
  activityDiagnostics?: Record<string, unknown>;
  tradeDiagnostics?: Record<string, unknown>;
  recommendations: Array<Record<string, unknown>>;
  generatedAt: string;
}

export interface StudioSimulationAiEvaluation {
  evaluationId?: string;
  runId: string;
  status: string;
  templateId?: string | null;
  llmLogId?: string | null;
  verdict?: string | null;
  recommendation?: string | null;
  confidenceScore?: number | null;
  inputSummary?: Record<string, unknown>;
  evaluation?: Record<string, unknown> | null;
  error?: string | null;
  createdAt?: string | null;
  updatedAt?: string | null;
  [key: string]: unknown;
}

export interface StudioSimulationRecommendationPatch {
  runId: string;
  workflowId: string;
  workflowVersion?: number | null;
  applicable: boolean;
  reason: string;
  summary?: string | null;
  candidate?: Record<string, unknown> | null;
  patch: Record<string, unknown>;
  operations: Array<Record<string, unknown>>;
}

export interface StudioSimulationSuggestedSweep {
  runId: string;
  workflowId: string;
  workflowVersion?: number | null;
  available: boolean;
  selectionPolicy: string;
  source: string;
  candidateCount: number;
  candidates: Array<Record<string, unknown>>;
  reason?: string | null;
  summary?: string | null;
  templatePatch: Record<string, unknown>;
}

export interface StudioBacktestBar {
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number | null;
}

export interface StudioBacktestTradeRecord {
  tradeId: string;
  symbol: string;
  side: 'LONG' | 'SHORT';
  quantity: number;
  entryTime: string;
  entryPrice: number;
  exitTime: string;
  exitPrice: number;
  pnl: number;
  exitReason: string;
  holdingSeconds: number;
  mae?: number | null;
  mfe?: number | null;
  eeRuleId?: string | null;
}

export interface StudioBacktestLogEntry {
  timestamp: string;
  level: string;
  message: string;
  context: Record<string, unknown>;
}

export interface StudioBacktestReport {
  runId: string;
  batchId?: string | null;
  workflow: Record<string, unknown>;
  window: Record<string, unknown>;
  universe: Record<string, unknown>;
  execution: Record<string, unknown>;
  orders: Record<string, unknown>;
  trades: Record<string, unknown>;
  exitEngine: Record<string, unknown>;
  request?: Record<string, unknown>;
  curves: Record<string, Array<Record<string, unknown>>>;
  chart: {
    bars?: StudioBacktestBar[];
    markers?: Array<Record<string, unknown>>;
    offset?: number;
    limit?: number;
    total?: number;
  };
  tradeList: StudioBacktestTradeRecord[];
  logs: StudioBacktestLogEntry[];
  notes: string[];
  generatedAt: string;
}

export type StudioBacktestReportSummary = Omit<StudioBacktestReport, 'curves' | 'chart' | 'tradeList' | 'logs'>;

export interface StudioBacktestCurvesResponse {
  runId: string;
  curves: StudioBacktestReport['curves'];
}

export interface StudioBacktestChartResponse {
  runId: string;
  chart: StudioBacktestReport['chart'];
}

export interface StudioBacktestAiEvaluation {
  evaluationId?: string;
  runId: string;
  status: string;
  templateId?: string | null;
  llmLogId?: string | null;
  recommendation?: string | null;
  paperTestRecommendation?: string | null;
  confidenceScore?: number | null;
  summary?: string;
  strengths?: string[];
  weaknesses?: string[];
  riskWarnings?: string[];
  overfittingConcerns?: string[];
  nextActions?: string[];
  inputSummary?: Record<string, unknown>;
  evaluation?: Record<string, unknown> | null;
  error?: string | null;
  createdAt?: string | null;
  updatedAt?: string | null;
}

export interface StudioBacktestCompareEntry {
  runId: string;
  workflowId: string;
  workflowVersion?: number | null;
  strategyName: string;
  symbols: string[];
  timeframe: string;
  eeVariantId?: string | null;
  annualizedReturn: number;
  calmarRatio: number;
  sharpeRatio: number;
  sortinoRatio: number;
  totalPnl: number;
  commissionToPnlRatio: number;
  maxDrawdownPct: number;
  winRate: number;
  profitFactor: number;
  tradesPerYear: number;
  expectancyPerTrade: number;
  avgHoldingSeconds: number;
  largestWin: number;
  largestLossPct: number;
  eeTriggerCounts: Record<string, number>;
  mc?: StudioBacktestMonteCarloCompareMetrics | null;
}

export interface StudioBacktestMonteCarloCompareMetrics {
  status: string;
  analysisId?: string | null;
  reliabilityScore?: number | null;
  sampleStatus?: string | null;
  tradeCount?: number | null;
  originalPnlPercentile?: number | null;
  originalMaxDrawdownPercentile?: number | null;
  expectancyCiLow?: number | null;
  expectancyCiHigh?: number | null;
  sharpeCiLow?: number | null;
  sharpeCiHigh?: number | null;
  profitFactorCiLow?: number | null;
  profitFactorCiHigh?: number | null;
  p50MaxDrawdownPct?: number | null;
  p90MaxDrawdownPct?: number | null;
  p95MaxDrawdownPct?: number | null;
  p99MaxDrawdownPct?: number | null;
  currentRuinProbability?: number | null;
  costStressBreakEvenSlippageTicks?: number | null;
  costStressWorstPnlPct?: number | null;
  overfitRisk?: string | null;
}

export interface StudioMonteCarloAnalysisSummary {
  analysisId: string;
  sourceType: string;
  sourceRunId: string;
  workflowId?: string | null;
  workflowVersion?: number | null;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled' | 'blocked';
  progress: number;
  seed: number;
  iterationCount: number;
  inputHash?: string | null;
  algorithmVersion: string;
  verdict?: string | null;
  reliabilityScore?: number | null;
  error?: string | null;
  createdAt: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  updatedAt: string;
}

export interface StudioMonteCarloAnalysesResponse {
  items: StudioMonteCarloAnalysisSummary[];
  total: number;
}

export interface StudioMonteCarloAnalysisResponse {
  analysis: StudioMonteCarloAnalysisSummary;
}

export interface StudioMonteCarloReportResponse {
  analysisId: string;
  report: Record<string, unknown>;
}

export interface StudioBacktestCompareResponse {
  items: StudioBacktestCompareEntry[];
  bestRunId?: string | null;
}

export interface StudioBacktestBatchPreviewResponse {
  candidates: Array<Record<string, unknown>>;
  total: number;
}

export interface StudioBacktestBatchResponse {
  batchId: string;
  runIds: string[];
  status: string;
  total: number;
}

export interface StudioStageRunResponse {
  ok: boolean;
  stageId: 'screener' | 'technical' | 'options' | 'signal';
  llmModule: string;
  text?: string | null;
  jsonPayload?: unknown;
  dataContext: Record<string, unknown>;
  error?: string | null;
  status?: string | null;
  durationMs?: number | null;
  model?: string | null;
  logId?: string | null;
  logs: Array<{
    phase: string;
    level?: string | null;
    message: string;
    details?: Record<string, unknown> | null;
    timestamp?: string | null;
  }>;
}

export interface StudioStageJobStatusResponse {
  jobId: string;
  clientRequestId?: string | null;
  action: 'collect' | 'analyze';
  stageId: 'screener' | 'technical' | 'options' | 'signal';
  status: 'queued' | 'running' | 'completed' | 'failed';
  createdAt: string;
  updatedAt: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  error?: string | null;
  result?: StudioStageRunResponse | null;
}

export interface StudioArtifactPreviewResponse {
  artifactId: string;
  type: string;
  preview: Record<string, unknown>;
}

export interface StudioArtifactPageResponse {
  artifactId: string;
  type: string;
  page: number;
  pageSize: number;
  total: number;
  columns: string[];
  rows: Array<Record<string, unknown>>;
}

export interface StudioArtifactChartResponse {
  artifactId: string;
  chart: Record<string, unknown>;
}

export interface StudioPresetSummary {
  presetId: string;
  version: string;
  revisionNumber: number;
  baseName?: string | null;
  name: string;
  category?: string;
  description?: string | null;
  source?: string | null;
  status: string;
  requiresReview: boolean;
  tags: string[];
  updatedAt?: string | null;
  installCount: number;
}

export interface StudioPresetListResponse {
  items: StudioPresetSummary[];
  total: number;
  page?: number | null;
  pageSize?: number | null;
}

export interface StudioPresetDefinition {
  presetId: string;
  version: string;
  revisionNumber: number;
  baseName?: string | null;
  name: string;
  category: string;
  description?: string | null;
  lifecycle: Record<string, unknown>;
  tags: string[];
  parameters: Record<string, unknown>;
  workflow: StudioWorkflowDefinition;
  source?: string | null;
  createdBy?: string | null;
  updatedAt?: string | null;
  installCount: number;
}

export interface StudioPresetDetailResponse {
  preset: StudioPresetDefinition;
  presetYaml?: string | null;
  isLatestVersion?: boolean;
  updatedAt?: string | null;
}

export interface StudioPresetVersionSummary {
  presetId: string;
  version: string;
  revisionNumber: number;
  name: string;
  baseName?: string | null;
  isLatestVersion: boolean;
  updatedAt?: string | null;
}

export interface StudioPresetVersionListResponse {
  presetId: string;
  page: number;
  pageSize: number;
  total: number;
  items: StudioPresetVersionSummary[];
}

export interface StudioPresetValidateIssue {
  severity: 'error' | 'warning';
  path: string;
  message: string;
}

export interface StudioPresetValidateResponse {
  ok: boolean;
  presetId?: string | null;
  issues: StudioPresetValidateIssue[];
  normalizedPreset?: StudioPresetDefinition | null;
}

export interface StudioPresetImportResponse {
  preset: StudioPresetDefinition;
  created: boolean;
  updatedAt?: string | null;
}

export interface StudioWorkflowFromPresetResponse {
  presetId: string;
  workflow: {
    workflowId: string;
    name: string;
    category?: string;
  };
  sourceWorkspaceId: string;
  updatedAt?: string | null;
}

export interface StudioWorkflowSyncPresetResponse {
  workflowId: string;
  presetId: string;
  workflowVersion?: number | null;
  presetUpdated: boolean;
  presetRevisionNumber?: number | null;
  presetVersion?: string | null;
  syncedAt?: string | null;
}

class StudioApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'StudioApiError';
  }
}

const parseErrorText = (raw: string): string => {
  const text = raw.trim();
  if (!text) {
    return 'Strategy Studio request failed';
  }
  try {
    const parsed = JSON.parse(text) as { detail?: unknown };
    if (typeof parsed.detail === 'string' && parsed.detail.trim()) {
      return parsed.detail.trim();
    }
  } catch {
    return text;
  }
  return text;
};

type StudioRequestInit = RequestInit & {
  cacheTtlMs?: number;
};

const inFlightGetRequests = new Map<string, Promise<unknown>>();
const cachedGetResponses = new Map<string, { expiresAt: number; value: unknown }>();

async function requestJson<T>(path: string, init: StudioRequestInit = {}): Promise<T> {
  const { cacheTtlMs, ...fetchInit } = init;
  const method = String(fetchInit.method ?? 'GET').toUpperCase();
  const url = resolveApiUrl(path);
  const cacheKey = method === 'GET' ? url : null;
  if (cacheKey && cacheTtlMs && cacheTtlMs > 0) {
    const cached = cachedGetResponses.get(cacheKey);
    if (cached && cached.expiresAt > Date.now()) {
      return cached.value as T;
    }
    cachedGetResponses.delete(cacheKey);
  }
  if (cacheKey) {
    const existing = inFlightGetRequests.get(cacheKey);
    if (existing) {
      return existing as Promise<T>;
    }
  }

  const request = (async (): Promise<T> => {
    const response = await fetch(url, {
      ...fetchInit,
      headers: {
        Accept: 'application/json',
        ...(fetchInit.body ? { 'Content-Type': 'application/json' } : {}),
        ...(fetchInit.headers ?? {})
      }
    });
    if (!response.ok) {
      const text = await response.text();
      throw new StudioApiError(parseErrorText(text), response.status);
    }
    if (response.status === 204) {
      return undefined as T;
    }
    const value = (await response.json()) as T;
    if (cacheKey && cacheTtlMs && cacheTtlMs > 0) {
      cachedGetResponses.set(cacheKey, { expiresAt: Date.now() + cacheTtlMs, value });
    }
    return value;
  })();

  if (cacheKey) {
    inFlightGetRequests.set(cacheKey, request);
    request.then(
      () => {
        inFlightGetRequests.delete(cacheKey);
      },
      () => {
        inFlightGetRequests.delete(cacheKey);
      }
    );
  }
  return request;
}

const buildQuery = (params: Record<string, string | null | undefined>): string => {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value) {
      search.set(key, value);
    }
  });
  const query = search.toString();
  return query ? `?${query}` : '';
};

export function fetchWorkspaces() {
  return requestJson<StudioWorkspaceListResponse>('/strategy-studio/workspaces');
}

export function fetchActiveWorkspace() {
  return requestJson<StudioWorkspaceResponse>('/strategy-studio/workspace');
}

export function selectWorkspace(workspaceId: string) {
  return requestJson<StudioWorkspaceResponse>(`/strategy-studio/workspaces/${encodeURIComponent(workspaceId)}/select`, {
    method: 'POST'
  });
}

export function fetchWorkflows(params: {
  sourceWorkspaceId?: string | null;
  availability?: 'available' | 'all' | 'archived' | null;
  query?: string | null;
  page?: number;
  pageSize?: number;
} = {}) {
  return requestJson<StudioWorkflowListResponse>(
    `/strategy-studio/workflows${buildQuery({
      source_workspace_id: params.sourceWorkspaceId,
      availability: params.availability,
      query: params.query,
      page: params.page == null ? undefined : String(params.page),
      page_size: params.pageSize == null ? undefined : String(params.pageSize)
    })}`
  );
}

export function createWorkspace(payload: { name?: string | null; strategyName?: string | null }) {
  return requestJson<StudioWorkspaceResponse>('/strategy-studio/workspaces', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function createWorkflow(payload: {
  name?: string | null;
  description?: string | null;
  category?: string | null;
  cloneFromWorkflowId?: string | null;
}) {
  return requestJson<{ workflow: { workflowId: string; name: string }; sourceWorkspaceId: string; updatedAt?: string | null }>(
    '/strategy-studio/workflows',
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
}

export function fetchWorkflowDetail(workflowId: string) {
  return requestJson<StudioWorkflowDetailResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}`
  );
}

export function fetchWorkflowVersions(
  workflowId: string,
  params: { page?: number; pageSize?: number; excludeSynced?: boolean } = {}
) {
  return requestJson<StudioWorkflowVersionListResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/versions${buildQuery({
      page: String(params.page ?? 1),
      page_size: String(params.pageSize ?? 10),
      exclude_synced: String(params.excludeSynced ?? true)
    })}`
  );
}

export function fetchWorkflowVersionDetail(workflowId: string, version: number) {
  return requestJson<StudioWorkflowDetailResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/versions/${encodeURIComponent(String(version))}`
  );
}

export function activateWorkflowVersion(workflowId: string, version: number) {
  return requestJson<StudioWorkflowDetailResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/versions/${encodeURIComponent(String(version))}/activate`,
    {
      method: 'POST'
    }
  );
}

export function saveWorkflow(
  workflowId: string,
  payload: {
    workflow: StudioWorkflowDefinition;
    sourceWorkspaceId?: string | null;
    changeNote?: string | null;
  }
) {
  return requestJson<StudioWorkflowDetailResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload)
    }
  );
}

export function saveWorkflowMetadata(
  workflowId: string,
  payload: {
    workflow: StudioWorkflowDefinition;
    sourceWorkspaceId?: string | null;
  }
) {
  return requestJson<StudioWorkflowDetailResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/metadata`,
    {
      method: 'PUT',
      body: JSON.stringify(payload)
    }
  );
}

export function archiveWorkflow(workflowId: string, payload: { sourceWorkspaceId?: string | null } = {}) {
  return requestJson<StudioWorkflowDetailResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/archive`,
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
}

export function deleteWorkflow(workflowId: string) {
  return requestJson<{ deleted: boolean }>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}`,
    {
      method: 'DELETE'
    }
  );
}

export function validateWorkflow(workflowId: string, payload: { workflow: StudioWorkflowDefinition }) {
  return requestJson<StudioWorkflowValidateResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/validate`,
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
}

export function fetchSpecTemplates(kind: 'risk' | 'ee') {
  return requestJson<StudioSpecTemplateListResponse>(`/strategy-studio/spec-templates/${kind}`, { cacheTtlMs: 60_000 });
}

export function validateRiskEeSpec(payload: {
  workflow?: StudioWorkflowDefinition;
  workflowId?: string | null;
  spec?: Record<string, unknown>;
}) {
  return requestJson<StudioRiskEEValidateResponse>('/strategy-studio/specs/validate-risk-ee', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function previewEffectiveRuntime(payload: {
  workflow?: StudioWorkflowDefinition;
  workflowId?: string | null;
  spec?: Record<string, unknown>;
}) {
  return requestJson<StudioEffectiveRuntimePreviewResponse>('/strategy-studio/specs/preview-effective-runtime', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function resolveWorkflowBindings(workflowId: string, payload: { workflow: StudioWorkflowDefinition }) {
  return requestJson<StudioWorkflowBindingResolutionResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/resolve-bindings`,
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
}

export function fetchNodeRegistry() {
  return requestJson<StudioNodeRegistryResponse>('/strategy-studio/node-registry', { cacheTtlMs: 60_000 });
}

export function fetchSpecSummary(params: { workspaceId?: string | null; workflowId?: string | null }) {
  return requestJson<StudioSpecSummaryResponse>(
    `/strategy-studio/spec/summary${buildQuery({
      workspace_id: params.workspaceId,
      workflow_id: params.workflowId
    })}`
  );
}

export function fetchPresets(params: {
  availability?: 'available' | 'all' | 'archived' | null;
  query?: string | null;
  page?: number;
  pageSize?: number;
} = {}) {
  return requestJson<StudioPresetListResponse>(
    `/strategy-studio/presets${buildQuery({
      availability: params.availability,
      query: params.query,
      page: params.page == null ? undefined : String(params.page),
      page_size: params.pageSize == null ? undefined : String(params.pageSize)
    })}`
  );
}

export function fetchPresetDetail(presetId: string) {
  return requestJson<StudioPresetDetailResponse>(`/strategy-studio/presets/${encodeURIComponent(presetId)}`);
}

export function fetchPresetVersions(presetId: string, params: { page?: number; pageSize?: number } = {}) {
  return requestJson<StudioPresetVersionListResponse>(
    `/strategy-studio/presets/${encodeURIComponent(presetId)}/versions${buildQuery({
      page: String(params.page ?? 1),
      page_size: String(params.pageSize ?? 10)
    })}`
  );
}

export function fetchPresetVersionDetail(presetId: string, revisionNumber: number) {
  return requestJson<StudioPresetDetailResponse>(
    `/strategy-studio/presets/${encodeURIComponent(presetId)}/versions/${encodeURIComponent(String(revisionNumber))}`
  );
}

export function validatePreset(payload: {
  contentType: 'yaml' | 'json';
  content: string | Record<string, unknown>;
}) {
  return requestJson<StudioPresetValidateResponse>('/strategy-studio/presets/validate', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function importPreset(payload: {
  contentType: 'yaml' | 'json';
  content: string | Record<string, unknown>;
  conflictPolicy?: 'reject' | 'overwrite' | 'version';
}) {
  return requestJson<StudioPresetImportResponse>('/strategy-studio/presets/import', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function updatePreset(
  presetId: string,
  payload: {
    contentType: 'yaml' | 'json';
    content: string | Record<string, unknown>;
    conflictPolicy?: 'reject' | 'overwrite' | 'version';
  }
) {
  return requestJson<StudioPresetImportResponse>(`/strategy-studio/presets/${encodeURIComponent(presetId)}`, {
    method: 'PUT',
    body: JSON.stringify(payload)
  });
}

export function deletePreset(presetId: string) {
  return requestJson<{ deleted: boolean }>(`/strategy-studio/presets/${encodeURIComponent(presetId)}`, {
    method: 'DELETE'
  });
}

export function archivePreset(presetId: string) {
  return requestJson<StudioPresetDetailResponse>(
    `/strategy-studio/presets/${encodeURIComponent(presetId)}/archive`,
    { method: 'POST' }
  );
}

export function createWorkflowFromPreset(payload: {
  presetId: string;
  workspaceId?: string | null;
  name?: string | null;
  parameters?: Record<string, unknown>;
}) {
  return requestJson<StudioWorkflowFromPresetResponse>('/strategy-studio/workflows/from-preset', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function syncWorkflowToPreset(
  workflowId: string,
  payload: {
    presetId?: string | null;
    syncRuntimeSpecs?: boolean;
    syncSimulationSpec?: boolean;
    syncDataSubscriptions?: boolean;
    syncLayout?: boolean;
  } = {}
) {
  return requestJson<StudioWorkflowSyncPresetResponse>(
    `/strategy-studio/workflows/${encodeURIComponent(workflowId)}/sync-to-preset`,
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
}

export function fetchStudioRiskSpecSummary(params: { symbol?: string | null } = {}) {
  return requestJson<StudioRiskSpecSummaryResponse>(
    `/risk/spec-summary${buildQuery({
      symbol: params.symbol
    })}`
  );
}

export function fetchStudioSimulationTemplates() {
  return requestJson<StudioSimulationTemplate[]>('/sim/templates', { cacheTtlMs: 60_000 });
}

export function runWorkflowAsync(payload: {
  workflowId?: string | null;
  inputs?: Record<string, unknown>;
  variables?: Record<string, unknown>;
}) {
  return requestJson<StudioWorkflowRunResponse>('/strategy-studio/workflows/run-async', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function fetchWorkflowRun(runId: string) {
  return requestJson<StudioWorkflowRunState>(`/strategy-studio/runs/${encodeURIComponent(runId)}`);
}

export function fetchWorkflowRuns(params: { workflowId?: string | null } = {}) {
  return requestJson<StudioWorkflowRunListResponse>(
    `/strategy-studio/runs${buildQuery({ workflow_id: params.workflowId })}`
  );
}

export function fetchWorkflowRunNodes(runId: string) {
  return requestJson<StudioWorkflowNodeRunListResponse>(`/strategy-studio/runs/${encodeURIComponent(runId)}/nodes`);
}

export function fetchWorkflowRunEvents(runId: string) {
  return requestJson<StudioWorkflowRunEventListResponse>(`/strategy-studio/runs/${encodeURIComponent(runId)}/events`);
}

export function fetchArtifactPreview(artifactId: string) {
  return requestJson<StudioArtifactPreviewResponse>(
    `/strategy-studio/artifacts/${encodeURIComponent(artifactId)}/preview`
  );
}

export function fetchArtifactPage(artifactId: string, page = 1, pageSize = 20) {
  return requestJson<StudioArtifactPageResponse>(
    `/strategy-studio/artifacts/${encodeURIComponent(artifactId)}/page?page=${encodeURIComponent(String(page))}&page_size=${encodeURIComponent(String(pageSize))}`
  );
}

export function fetchArtifactChart(artifactId: string, params: { offset?: number; limit?: number } = {}) {
  const query = buildQuery({
    offset: params.offset === undefined ? undefined : String(Math.max(0, params.offset)),
    limit: params.limit === undefined ? undefined : String(Math.max(1, params.limit))
  });
  return requestJson<StudioArtifactChartResponse>(
    `/strategy-studio/artifacts/${encodeURIComponent(artifactId)}/chart${query}`
  );
}

export function debugRunNode(
  nodeType: string,
  payload: {
    config: Record<string, unknown>;
    resolvedInputs?: Record<string, unknown>;
    runtimeMode?: 'research' | 'backtest' | 'paper' | 'live' | 'replay';
    workflowId?: string | null;
    variables?: Record<string, unknown>;
  }
) {
  return requestJson<StudioWorkflowNodeRun>(
    `/strategy-studio/nodes/${encodeURIComponent(nodeType)}/debug-run`,
    {
      method: 'POST',
      body: JSON.stringify(payload)
    }
  );
}

export function startStageJob(payload: {
  action: 'collect' | 'analyze';
  stageId: 'screener' | 'technical' | 'options' | 'signal';
  symbol?: string | null;
  variables?: Record<string, unknown>;
}) {
  return requestJson<StudioStageJobStatusResponse>('/strategy-studio/stages/jobs', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function fetchStageJob(jobId: string) {
  return requestJson<StudioStageJobStatusResponse>(
    `/strategy-studio/stages/jobs/${encodeURIComponent(jobId)}`
  );
}

export function fetchBacktestRuns(params: {
  workflowId?: string | null;
  status?: StudioBacktestRunSummary['status'] | '' | null;
  symbol?: string | null;
  page?: number;
  pageSize?: number;
} = {}) {
  return requestJson<StudioBacktestRunsResponse>(
    `/strategy-studio/backtests/runs${buildQuery({
      workflow_id: params.workflowId,
      status: params.status,
      symbol: params.symbol,
      page: params.page == null ? undefined : String(params.page),
      page_size: params.pageSize == null ? undefined : String(params.pageSize)
    })}`
  );
}

export function createBacktestRun(payload: Record<string, unknown>) {
  return requestJson<StudioBacktestRunResponse>('/strategy-studio/backtests/runs', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function fetchBacktestRun(runId: string) {
  return requestJson<StudioBacktestRunResponse>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}`
  );
}

export function rerunBacktestRun(runId: string) {
  return requestJson<StudioBacktestRunResponse>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/rerun`,
    { method: 'POST' }
  );
}

export function fetchBacktestReport(runId: string) {
  return requestJson<StudioBacktestReport>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/report`
  );
}

export function fetchBacktestReportSummary(runId: string) {
  return requestJson<StudioBacktestReportSummary>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/report/summary`
  );
}

export function fetchBacktestCurves(runId: string) {
  return requestJson<StudioBacktestCurvesResponse>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/curves`
  );
}

export function fetchBacktestChart(runId: string, params: { offset?: number; limit?: number } = {}) {
  const queryParams: Record<string, string | undefined> = {
    offset: params.offset == null ? undefined : String(params.offset),
    limit: params.limit == null ? undefined : String(params.limit)
  };
  return requestJson<StudioBacktestChartResponse>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/chart${buildQuery(queryParams)}`
  );
}

export function fetchBacktestTrades(runId: string, params: { offset?: number; limit?: number; sortBy?: string; sortOrder?: 'asc' | 'desc' } = {}) {
  const queryParams: Record<string, string | undefined> = {
    offset: params.offset == null ? undefined : String(params.offset),
    limit: params.limit == null ? undefined : String(params.limit),
    sort_by: params.sortBy,
    sort_order: params.sortOrder
  };
  return requestJson<{ runId: string; items: StudioBacktestTradeRecord[]; total: number }>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/trades${buildQuery(queryParams)}`
  );
}

export function fetchBacktestLogs(runId: string) {
  return requestJson<{ runId: string; items: StudioBacktestLogEntry[]; total: number }>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/logs`
  );
}

export function fetchBacktestAiEvaluation(runId: string) {
  return requestJson<{ runId: string; evaluation: StudioBacktestAiEvaluation | null }>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/ai-evaluation`
  );
}

export function generateBacktestAiEvaluation(runId: string, payload: { templateId?: string; includeTrades?: number; includeCurves?: boolean } = {}) {
  return requestJson<{ ok: boolean; runId: string; evaluation: StudioBacktestAiEvaluation | null; error?: string | null }>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/ai-evaluation`,
    { method: 'POST', body: JSON.stringify(payload) }
  );
}

export function saveBacktestAiEvaluation(runId: string, payload: { templateId?: string; evaluation: Record<string, unknown> }) {
  return requestJson<{ ok: boolean; runId: string; evaluation: StudioBacktestAiEvaluation | null; error?: string | null }>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/ai-evaluation`,
    { method: 'PUT', body: JSON.stringify(payload) }
  );
}

export function cancelBacktestRun(runId: string) {
  return requestJson<StudioBacktestRunResponse>(
    `/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/cancel`,
    { method: 'POST' }
  );
}

export function deleteBacktestRun(runId: string) {
  return fetch(resolveApiUrl(`/strategy-studio/backtests/runs/${encodeURIComponent(runId)}`), {
    method: 'DELETE',
    headers: { Accept: 'application/json' }
  }).then((response) => {
    if (!response.ok) {
      return response.text().then((text) => {
        throw new StudioApiError(parseErrorText(text), response.status);
      });
    }
  });
}

export function deleteBacktestRuns(runIds: string[]) {
  return requestJson<{ deleted: string[]; total: number }>('/strategy-studio/backtests/runs/delete', {
    method: 'POST',
    body: JSON.stringify({ runIds })
  });
}

export function compareBacktests(runIds: string[]) {
  return requestJson<StudioBacktestCompareResponse>('/strategy-studio/backtests/compare', {
    method: 'POST',
    body: JSON.stringify({ runIds })
  });
}

export function createMonteCarloAnalysis(payload: Record<string, unknown>) {
  return requestJson<StudioMonteCarloAnalysisResponse>('/strategy-studio/monte-carlo/analyses', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function fetchMonteCarloAnalyses(params: { sourceType?: string; sourceRunId?: string } = {}) {
  return requestJson<StudioMonteCarloAnalysesResponse>(
    `/strategy-studio/monte-carlo/analyses${buildQuery({ source_type: params.sourceType, source_run_id: params.sourceRunId })}`
  );
}

export function fetchMonteCarloReport(analysisId: string) {
  return requestJson<StudioMonteCarloReportResponse>(
    `/strategy-studio/monte-carlo/analyses/${encodeURIComponent(analysisId)}/report`
  );
}

export function rerunMonteCarloAnalysis(analysisId: string) {
  return requestJson<StudioMonteCarloAnalysisResponse>(
    `/strategy-studio/monte-carlo/analyses/${encodeURIComponent(analysisId)}/rerun`,
    { method: 'POST' }
  );
}

export function buildMonteCarloStreamUrl(analysisId: string) {
  return resolveApiUrl(`/strategy-studio/monte-carlo/analyses/${encodeURIComponent(analysisId)}/stream`);
}

export function previewBacktestBatch(payload: Record<string, unknown>) {
  return requestJson<StudioBacktestBatchPreviewResponse>('/strategy-studio/backtests/batches/preview', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function createBacktestBatch(payload: Record<string, unknown>) {
  return requestJson<StudioBacktestBatchResponse>('/strategy-studio/backtests/batches', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function buildBacktestStreamUrl(runId: string) {
  return resolveApiUrl(`/strategy-studio/backtests/runs/${encodeURIComponent(runId)}/stream`);
}

export function fetchSimulationRuns(params: { workflowId?: string | null } = {}) {
  return requestJson<StudioSimulationRunsResponse>(
    `/strategy-studio/simulations/runs${buildQuery({ workflow_id: params.workflowId })}`
  );
}

export function createSimulationRun(payload: Record<string, unknown>) {
  return requestJson<StudioSimulationRunResponse>('/strategy-studio/simulations/runs', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function fetchSimulationRun(runId: string) {
  return requestJson<StudioSimulationRunResponse>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}`
  );
}

export function rerunSimulationRun(runId: string) {
  return requestJson<StudioSimulationRunResponse>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/rerun`,
    { method: 'POST' }
  );
}

export function rerunSimulationWithSuggestedSweep(runId: string) {
  return requestJson<StudioSimulationRunResponse>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/suggested-sweep-rerun`,
    { method: 'POST' }
  );
}

export function cancelSimulationRun(runId: string) {
  return requestJson<StudioSimulationRunResponse>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/cancel`,
    { method: 'POST' }
  );
}

export function deleteSimulationRun(runId: string) {
  return fetch(resolveApiUrl(`/strategy-studio/simulations/runs/${encodeURIComponent(runId)}`), {
    method: 'DELETE',
    headers: { Accept: 'application/json' }
  }).then((response) => {
    if (!response.ok) {
      return response.text().then((text) => {
        throw new StudioApiError(parseErrorText(text), response.status);
      });
    }
  });
}

export function deleteSimulationRuns(runIds: string[]) {
  return requestJson<{ deleted: string[]; total: number }>('/strategy-studio/simulations/runs/delete', {
    method: 'POST',
    body: JSON.stringify({ runIds })
  });
}

export function fetchSimulationLogs(runId: string) {
  return requestJson<{ runId: string; items: StudioSimulationLogEntry[]; total: number }>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/logs`
  );
}

export function fetchSimulationStages(runId: string) {
  return requestJson<{ runId: string; items: StudioSimulationStageResult[]; total: number }>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/stages`
  );
}

export function fetchSimulationReportSummary(runId: string) {
  return requestJson<StudioSimulationReport>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/report/summary`
  );
}

export function fetchSimulationRecommendationPatch(runId: string) {
  return requestJson<StudioSimulationRecommendationPatch>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/recommendation-patch`
  );
}

export function fetchSimulationSuggestedSweep(runId: string) {
  return requestJson<StudioSimulationSuggestedSweep>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/suggested-sweep`
  );
}

export function fetchSimulationAiEvaluation(runId: string) {
  return requestJson<{ runId: string; evaluation: StudioSimulationAiEvaluation | null }>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/ai-evaluation`
  );
}

export function generateSimulationAiEvaluation(runId: string, payload: { templateId?: string; includeEvents?: number } = {}) {
  return requestJson<{ ok: boolean; runId: string; evaluation: StudioSimulationAiEvaluation | null; error?: string | null }>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/ai-evaluation`,
    { method: 'POST', body: JSON.stringify(payload) }
  );
}

export function saveManualSimulationAiEvaluation(
  runId: string,
  payload: { templateId?: string; evaluation: Record<string, unknown> }
) {
  return requestJson<{ ok: boolean; runId: string; evaluation: StudioSimulationAiEvaluation | null; error?: string | null }>(
    `/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/ai-evaluation/manual`,
    { method: 'POST', body: JSON.stringify(payload) }
  );
}

export function buildSimulationStreamUrl(runId: string) {
  return resolveApiUrl(`/strategy-studio/simulations/runs/${encodeURIComponent(runId)}/stream`);
}

export interface StudioResearchSettings {
  collectEnabled: boolean;
  allowedSources: string[];
  manualEntryAutoEvaluate: boolean;
  collectCron: string;
  maxSourcesPerRun: number;
  sourceUrls: Record<string, string[]>;
  dedup: {
    enabled: boolean;
    titleSimilarityThreshold: number;
    contentHashEnabled: boolean;
  };
  llm: {
    enabled: boolean;
    summaryTemplateId: string;
    evaluationTemplateId: string;
  };
  thresholds: {
    rejectBelow: number;
    watchBelow: number;
    reviewBelow: number;
  };
  researchDailyReportEnabled: boolean;
}

export interface StudioResearchSource {
  sourceId: string;
  sourceType: string;
  title: string;
  url?: string | null;
  author?: string | null;
  collectedAt?: string | null;
  symbolsMentioned: string[];
  timeframesMentioned: string[];
  rightsStatus: string;
  processingStatus: string;
  duplicateOfSourceId?: string | null;
  latestEvaluation?: Record<string, unknown> | null;
  latestAction?: Record<string, unknown> | null;
  source: Record<string, unknown>;
}

export interface StudioResearchCollectRunItem {
  sourceType: string;
  url?: string | null;
  title?: string | null;
  textSummary?: string | null;
  sourceId?: string | null;
  status: string;
  error?: string | null;
}

export interface StudioResearchCollectRun {
  runId: string;
  status: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  sourcesRequested: string[];
  totalFound: number;
  totalCreated: number;
  totalDuplicates: number;
  totalFailed: number;
  items: StudioResearchCollectRunItem[];
  logs: string[];
}

export function fetchResearchSettings() {
  return requestJson<{ settings: StudioResearchSettings; updatedAt?: string | null }>(
    '/strategy-studio/research/settings'
  );
}

export function saveResearchSettings(settings: StudioResearchSettings) {
  return requestJson<{ settings: StudioResearchSettings; updatedAt?: string | null }>(
    '/strategy-studio/research/settings',
    { method: 'PUT', body: JSON.stringify(settings) }
  );
}

export function fetchResearchSources(params: {
  status?: string;
  sourceType?: string;
  query?: string;
  page?: number;
  pageSize?: number;
} = {}) {
  const search = new URLSearchParams();
  if (params.status) search.set('status', params.status);
  if (params.sourceType) search.set('source_type', params.sourceType);
  if (params.query) search.set('query', params.query);
  if (params.page) search.set('page', String(params.page));
  if (params.pageSize) search.set('page_size', String(params.pageSize));
  const suffix = search.toString() ? `?${search.toString()}` : '';
  return requestJson<{ items: StudioResearchSource[]; total: number; page: number; pageSize: number }>(
    `/strategy-studio/research/sources${suffix}`
  );
}

export function fetchResearchSource(sourceId: string) {
  return requestJson<{ source: StudioResearchSource }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}`
  );
}

export function createManualResearchSource(payload: {
  title?: string | null;
  description: string;
  contentFormat?: 'text' | 'markdown';
  sourceUrl?: string | null;
  author?: string | null;
  symbolsMentioned?: string[];
  timeframesMentioned?: string[];
  tags?: string[];
  note?: string | null;
}) {
  return requestJson<{ source: StudioResearchSource }>('/strategy-studio/research/sources/manual', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function createResearchSourcesFromInput(payload: { content: string }) {
  return requestJson<{ sources: StudioResearchSource[] }>('/strategy-studio/research/sources/input', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function crawlResearchSource(sourceId: string) {
  return requestJson<{ source: StudioResearchSource }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}/crawl`,
    { method: 'POST' }
  );
}

export function deleteResearchSource(sourceId: string) {
  return requestJson<{ ok: boolean }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}`,
    { method: 'DELETE' }
  );
}

export function createResearchCollectRun(payload: {
  sourceTypes?: string[] | null;
  maxSources?: number | null;
  sourceUrls?: Record<string, string[]>;
} = {}) {
  return requestJson<{ run: StudioResearchCollectRun }>('/strategy-studio/research/collect-runs', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
}

export function fetchResearchCollectRuns(params: { page?: number; pageSize?: number } = {}) {
  const search = new URLSearchParams();
  if (params.page) search.set('page', String(params.page));
  if (params.pageSize) search.set('page_size', String(params.pageSize));
  const suffix = search.toString() ? `?${search.toString()}` : '';
  return requestJson<{ items: StudioResearchCollectRun[]; total: number }>(
    `/strategy-studio/research/collect-runs${suffix}`
  );
}

export function evaluateResearchSource(sourceId: string) {
  return requestJson<{
    ok: boolean;
    sourceId: string;
    status?: string | null;
    source?: StudioResearchSource | null;
    evaluation?: Record<string, unknown> | null;
    error?: string | null;
  }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}/evaluate`,
    { method: 'POST' }
  );
}

export function applyResearchSourceAction(
  sourceId: string,
  payload: {
    actionType: 'reject' | 'watch' | 'unwatch' | 'review' | 'mark_duplicate' | 'link_strategy' | 'add_note' | 'manual_input';
    note?: string | null;
    duplicateOfSourceId?: string | null;
    linkedPresetId?: string | null;
    linkedWorkflowId?: string | null;
    linkedStrategyId?: string | null;
    metadata?: Record<string, unknown>;
  }
) {
  return requestJson<{ action: Record<string, unknown>; source: StudioResearchSource }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}/actions`,
    { method: 'POST', body: JSON.stringify(payload) }
  );
}

export function generateResearchPreset(
  sourceId: string,
  payload: { presetId?: string | null; name?: string | null; category?: string; conflictPolicy?: 'reject' | 'overwrite' | 'version' } = {}
) {
  return requestJson<{ preset: StudioPresetDefinition; source: StudioResearchSource; created: boolean; issues: StudioWorkflowValidationIssue[]; updatedAt?: string | null }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}/generate-preset`,
    { method: 'POST', body: JSON.stringify(payload) }
  );
}

export function generateResearchWorkflow(
  sourceId: string,
  payload: { workflowId?: string | null; name?: string | null } = {}
) {
  return requestJson<{ workflow: StudioWorkflowDefinition; source: StudioResearchSource; created: boolean; issues: StudioWorkflowValidationIssue[]; updatedAt?: string | null }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}/generate-workflow`,
    { method: 'POST', body: JSON.stringify(payload) }
  );
}

export function generateResearchSubtitles(sourceId: string) {
  return requestJson<{
    ok: boolean;
    status?: string | null;
    source: StudioResearchSource;
    subtitleLanguage?: string | null;
    subtitleFormat?: string | null;
    subtitleSource?: string | null;
    error?: string | null;
  }>(
    `/strategy-studio/research/sources/${encodeURIComponent(sourceId)}/generate-subtitles`,
    { method: 'POST' }
  );
}
