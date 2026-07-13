import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import clsx from 'clsx';
import {
  buildSimulationStreamUrl,
  cancelSimulationRun,
  createSimulationRun,
  deleteSimulationRuns,
  fetchMonteCarloAnalyses,
  fetchMonteCarloReport,
  fetchSimulationAiEvaluation,
  fetchSimulationLogs,
  fetchSimulationRecommendationPatch,
  fetchSimulationReportSummary,
  fetchSimulationRun,
  fetchSimulationRuns,
  fetchSimulationStages,
  fetchSimulationSuggestedSweep,
  fetchWorkflowDetail,
  fetchWorkflowVersions,
  generateSimulationAiEvaluation,
  saveManualSimulationAiEvaluation,
  StudioApiError,
  type StudioWorkflowDefinition,
  type StudioWorkflowVersionSummary,
  type StudioMonteCarloAnalysisSummary,
  type StudioSimulationAiEvaluation,
  type StudioSimulationRecommendationPatch,
  type StudioSimulationSuggestedSweep,
  rerunSimulationWithSuggestedSweep,
  type StudioSimulationLogEntry,
  type StudioSimulationReport,
  type StudioSimulationRunSummary,
  type StudioSimulationStageResult,
  type StudioCloudConfigResponse
} from '../services/studioApi';
import { useAppDispatch } from '../store/hooks';
import { addToast } from '../store/toastSlice';
import { useTopModalDismiss } from '../utils/modalDismiss';
import { CreditCostMark, GuidedIntro, useOnceGuidance } from '../components/StudioGuidance';
import type { StudioSimulationPrefill } from './StudioBacktestsPage';
import styles from './StudioBacktestsPage.module.css';

interface StudioSimulationsPageProps {
  embedded?: boolean;
  initialWorkflowId?: string | null;
  initialRunId?: string | null;
  initialWorkflowName?: string | null;
  initialWorkflowVersion?: number | null;
  initialPrefill?: StudioSimulationPrefill | null;
  autoOpenCreateKey?: number;
  onAutoOpenCreateHandled?: (key: number) => void;
  onApplyRecommendationPatch?: (patch: StudioSimulationRecommendationPatch) => Promise<void> | void;
  onOpenWorkflow?: (workflowId: string) => void;
  studioCloudConfig?: StudioCloudConfigResponse | null;
  onCreditAction?: () => void;
}

type SimulationStreamPayload = {
  run?: StudioSimulationRunSummary;
  recentLogs?: StudioSimulationLogEntry[];
  stages?: StudioSimulationStageResult[];
  aiEvaluation?: StudioSimulationAiEvaluation | null;
};

type SimulationFormState = {
  workflowId: string;
  workflowVersion: string;
  symbols: string;
  timeframe: string;
  timeframes: string;
  startDate: string;
  endDate: string;
  templateIds: string[];
  phaseIds: string[];
  optimizationObjective: string;
  simulationSpecMode: string;
  targetSignalsPerDay: string;
  monteCarloStressEnabled: boolean;
  parameterSweepMode: string;
  customCandidatesJson: string;
  guidedRiskDailyLimit: string;
  guidedEntryMaxDistance: string;
  guidedOrderMaxSlippage: string;
  guidedEeHardStop: string;
  initialCash: string;
  defaultQuantity: string;
  commissionModel: string;
  slippageTicks: string;
};

const todayDate = () => new Date().toISOString().slice(0, 10);

const daysAgoDate = (days: number) => {
  const date = new Date();
  date.setUTCDate(date.getUTCDate() - days);
  return date.toISOString().slice(0, 10);
};

const toUtcWindow = (startDate: string, endDate: string) => ({
  startTime: `${startDate}T00:00:00.000Z`,
  endTime: `${endDate}T23:59:59.000Z`
});

const formatTime = (value?: string | null) => {
  if (!value) return '-';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
};

const formatPercent = (value?: number | null) => `${Math.round((value ?? 0) * 100)}%`;

const formatDuration = (seconds: unknown) => {
  const total = Math.max(0, Math.floor(asNumber(seconds, 0)));
  const minutes = Math.floor(total / 60);
  const remainingSeconds = total % 60;
  if (minutes <= 0) return `${remainingSeconds}s`;
  const hours = Math.floor(minutes / 60);
  const remainingMinutes = minutes % 60;
  if (hours <= 0) return `${minutes}m ${remainingSeconds}s`;
  return `${hours}h ${remainingMinutes}m`;
};

const isActiveAiEvaluationStatus = (status?: unknown) => ['queued', 'running'].includes(String(status ?? '').toLowerCase());

const formatAge = (value?: string | null) => {
  if (!value) return '-';
  const timestamp = new Date(value).getTime();
  if (Number.isNaN(timestamp)) return '-';
  return `${formatDuration((Date.now() - timestamp) / 1000)} ago`;
};

const isTerminalSimulationStatus = (status?: string | null) => (
  status === 'completed' || status === 'failed' || status === 'cancelled'
);

const formatActivityTime = (value: string | null | undefined, terminal: boolean) => (
  terminal ? formatTime(value) : formatAge(value)
);

const asRecord = (value: unknown): Record<string, unknown> => (
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
);

const asNumber = (value: unknown, fallback = 0) => {
  const numeric = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(numeric) ? numeric : fallback;
};

const formatDecimal = (value: unknown, digits = 2) => asNumber(value).toFixed(digits);

const formatRatio = (value: unknown) => `${Math.round(asNumber(value) * 100)}%`;

const signedMetricTone = (value: unknown) => {
  const numeric = asNumber(value);
  return numeric > 0 ? styles.positive : numeric < 0 ? styles.negative : undefined;
};

const asArray = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);

const formatJsonPreview = (value: unknown) => JSON.stringify(value ?? {}, null, 2);

const uniqueTimeframes = (items: Array<string | null | undefined>): string[] =>
  Array.from(new Set(items.map((item) => String(item || '').trim()).filter(Boolean)));

const workflowTimeframes = (workflow: Pick<StudioWorkflowDefinition, 'executionProfile' | 'universeSpec' | 'dataSubscriptionSpec' | 'nodes'>): string[] => {
  const nodeTimeframes = (workflow.nodes ?? [])
    .filter((node) => node.type === 'input.market_bars' || node.type === 'source.market_bars')
    .map((node) => (typeof node.config?.timeframe === 'string' ? node.config.timeframe : null));
  const subscriptionTimeframes = [
    ...(workflow.executionProfile?.subscriptionTargets ?? []),
    ...(workflow.dataSubscriptionSpec?.subscriptions ?? [])
  ]
    .filter((item) => item.stream === 'bars')
    .map((item) => item.timeframe);
  return uniqueTimeframes([
    workflow.executionProfile?.timeframe,
    workflow.universeSpec?.primaryTimeframe,
    ...subscriptionTimeframes,
    ...nodeTimeframes
  ]);
};

const formatSimulationSourceLabel = (value: unknown) => {
  const source = String(value ?? '').trim();
  if (!source || source === 'not_configured') return 'Not configured';
  if (source.startsWith('workflow.simulationSpec.')) {
    const field = source.slice('workflow.simulationSpec.'.length).replace(/\./g, ' / ');
    return `Strategy Simulation Spec: ${field}`;
  }
  if (source.startsWith('latest_matching_backtest.')) {
    const match = source.match(/^latest_matching_backtest\.([^.]+)\.tradesPerYear=([^;]+)/);
    const version = source.match(/workflowVersion=([^;]+)/);
    const riskIncompatible = source.includes('riskPolicy=incompatible');
    const details = [
      match ? `${Number(match[2]).toFixed(2)} trades/year` : null,
      version ? `workflow V${version[1]}` : null,
      riskIncompatible ? 'Risk settings differ' : null
    ].filter(Boolean);
    return `Latest matching backtest${match ? ` (${match[1]})` : ''}${details.length ? `: ${details.join(', ')}` : ''}`;
  }
  if (source.startsWith('latest_matching_backtest_file.')) {
    const match = source.match(/^latest_matching_backtest_file\.([^.]+)\.tradesPerYear=([^;]+)/);
    const riskIncompatible = source.includes('riskPolicy=incompatible');
    const details = [
      match ? `${Number(match[2]).toFixed(2)} trades/year` : null,
      riskIncompatible ? 'Risk settings differ' : null
    ].filter(Boolean);
    return `Latest matching backtest file${match ? ` (${match[1]})` : ''}${details.length ? `: ${details.join(', ')}` : ''}`;
  }
  return source;
};

const formatSignalTargetReference = (target: unknown, source: unknown) => {
  const targetValue = Number(target);
  const targetText = Number.isFinite(targetValue) && targetValue > 0
    ? `${targetValue.toFixed(2)} signals/day`
    : 'Not configured';
  const sourceText = String(source ?? '').trim();
  if (!sourceText || sourceText === 'not_configured') return targetText;
  if (sourceText === 'request.template.parameterSweep.targetSignalsPerDay') {
    return `Manual target: ${targetText}`;
  }
  return `${targetText} (${formatSimulationSourceLabel(sourceText)})`;
};

const VERDICT_LABELS: Record<string, string> = {
  ready: 'Ready for paper deployment',
  watch: 'Needs monitoring',
  not_ready: 'Not ready for deployment'
};

const OPTIMIZATION_OBJECTIVES: Record<string, { label: string; description: string }> = {
  balanced_activity: {
    label: 'Balanced activity',
    description: '保持与 backtest 可比的交易活跃度，同时优化 signal / Risk / EE / Order 诊断。'
  },
  increase_trade_count: {
    label: 'Increase trade count',
    description: '优先验证哪些 signal 阈值、Risk/EE/Order gate 可以提高可执行交易数量。'
  },
  decrease_trade_count: {
    label: 'Decrease trade count',
    description: '优先验证哪些参数可以降低过高的交易频率，并避免样本坍缩。'
  },
  optimize_ee_rules: {
    label: 'Optimize EE rules',
    description: '优先评估 Exit Engine 规则、持仓时间和退出触发质量。'
  },
  optimize_risk_rules: {
    label: 'Optimize Risk rules',
    description: '优先评估 Risk Policy 的 pass/block 行为和入场 gate。'
  },
  optimize_order_rules: {
    label: 'Optimize Order rules',
    description: '优先评估 Order Spec 的成交、滑点和执行质量。'
  }
};

const MANUAL_EVALUATION_TEMPLATE = JSON.stringify({
  summary: 'Short human-reviewed assessment of the simulation report.',
  verdict: 'watch',
  recommendation: 'paper_test_after_parameter_sweep',
  confidenceScore: 0.65,
  strengths: ['Replay completed and produced enough signal events for signal diagnostics.'],
  weaknesses: ['Current candidate sweep does not prove a better trend filter.'],
  riskWarnings: ['Risk, Exit Engine, and Order metrics should be reviewed before deployment.'],
  nextActions: ['Run targeted candidates for trend confirmation accuracy and direction stability.']
}, null, 2);

const normalizeSimulationSummary = (item: string, verdict: string) => {
  const verdictLabel = VERDICT_LABELS[verdict] ?? verdict;
  if (item.startsWith('Verdict is ')) {
    return item.replace(/^Verdict is [^:]+:/, `Deployment-readiness verdict is ${verdictLabel}:`);
  }
  if (item.startsWith('Trend flip rate is ')) {
    return item.replace(
      '; these values are computed from replayed signal events.',
      '; these are direction-stability diagnostics computed from replayed signal events, not external trend-label accuracy.'
    );
  }
  return item;
};

const finiteOrNull = (value: string) => {
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : null;
};

const compactLogContext = (context: Record<string, unknown>) => {
  const items = [
    context.experimentIndex && context.experimentTotal ? `experiment ${context.experimentIndex}/${context.experimentTotal}` : null,
    context.elapsedSeconds != null ? `elapsed ${formatDuration(context.elapsedSeconds)}` : null,
    context.primaryBars != null ? `${formatDecimal(context.primaryBars, 0)} bars` : null,
    context.primaryTimeframe ? `${context.primaryTimeframe}` : null,
    context.signals != null ? `${formatDecimal(context.signals, 0)} signals` : null,
    context.orderEvents != null ? `${formatDecimal(context.orderEvents, 0)} orders` : null,
  ].filter(Boolean);
  return items.join(' · ');
};

const TEMPLATE_DETAILS: Record<string, { label: string; tooltip: string; stages: string }> = {
  deployment_readiness: {
    label: 'Deployment readiness',
    tooltip: 'Full deployment-readiness simulation. Covers signal, Risk, Exit Engine, Order Spec, slippage stress, and counterfactual parameter stages.',
    stages: 'Signals, Risk, Exit Engine, Orders, slippage stress, counterfactual parameters'
  },
  signal_diagnostics: {
    label: 'Signal diagnostics',
    tooltip: 'Signal-quality simulation for unstable trends and excessive signal frequency. Focuses on raw signals, spacing, multi-timeframe alignment, and parameter sweeps.',
    stages: 'Raw signals, spacing audit, multi-timeframe alignment, counterfactual parameters'
  },
  execution_readiness: {
    label: 'Execution readiness',
    tooltip: 'Execution-layer simulation for validating Exit Engine and Order Spec behavior. Focuses on exits, order assumptions, slippage, and order-type sweeps.',
    stages: 'Historical signal replay, Risk + Exit Engine, full execution, slippage and order-type sweeps'
  }
};

const TEMPLATE_GOALS: Record<string, string> = {
  deployment_readiness:
    '目标是判断当前 StrategySpec 是否具备 paper trading 前的研究与回测条件，并定位问题主要来自 signal、Risk、Exit Engine 还是 Order Spec。',
  signal_diagnostics:
    '目标是诊断趋势判断稳定性和信号频率，重点检查 raw signals、spacing、多周期一致性和参数敏感性。',
  execution_readiness:
    '目标是验证执行层是否可靠，重点检查 Exit Engine、Order Spec、成交假设、滑点压力和订单类型选择。'
};

const TEMPLATE_CONCLUSIONS: Record<string, string> = {
  deployment_readiness:
    '报告会给出 ready / watch / not_ready 结论、各阶段差异、paper 验证风险，以及是否需要调整 Risk、EE、Order 或策略参数。',
  signal_diagnostics:
    '报告会给出信号是否过密、趋势是否不稳定、哪些参数组合更接近目标信号频率，以及推荐的 signalPolicy / filter 调整。',
  execution_readiness:
    '报告会给出执行链路是否可接受、滑点和手续费影响、退出/订单配置风险，以及推荐的执行层设置。'
};

const SIMULATION_PHASES: Record<string, { label: string; tooltip: string; stages: string }> = {
  phase1: {
    label: 'Phase 1 - Baseline',
    tooltip: 'Loads real historical bars and replays baseline signal wiring before runtime policies are applied.',
    stages: 'historical_data_load, signal_replay'
  },
  phase2: {
    label: 'Phase 2 - Runtime execution',
    tooltip: 'Applies Risk Policy, Exit Engine, Order Spec, asset-level execution simulation, spacing, and multi-timeframe checks.',
    stages: 'risk_policy_replay, exit_engine_replay, order_spec_replay, asset_execution_simulation'
  },
  phase3: {
    label: 'Phase 3 - Deep replay + sweep',
    tooltip: 'Runs parameter candidates against the same historical replay. This produces verified signal-frequency and trend-stability comparisons.',
    stages: 'signal_spacing_audit, multi_timeframe_alignment, parameter_sweep'
  }
};

const TEMPLATE_PHASE_STAGES: Record<string, Record<string, string[]>> = {
  deployment_readiness: {
    phase1: ['historical_data_load', 'signal_replay'],
    phase2: ['risk_policy_replay', 'exit_engine_replay', 'order_spec_replay', 'asset_execution_simulation'],
    phase3: ['signal_spacing_audit', 'multi_timeframe_alignment', 'parameter_sweep']
  },
  signal_diagnostics: {
    phase1: ['historical_data_load', 'signal_replay'],
    phase2: ['signal_spacing_audit', 'multi_timeframe_alignment'],
    phase3: ['parameter_sweep']
  },
  execution_readiness: {
    phase1: ['historical_data_load', 'signal_replay'],
    phase2: ['risk_policy_replay', 'exit_engine_replay', 'order_spec_replay', 'asset_execution_simulation'],
    phase3: ['parameter_sweep']
  }
};

const DEFAULT_CUSTOM_CANDIDATES_JSON = JSON.stringify(
  [
    {
      id: 'custom_stricter_signal_score',
      description: 'Require one additional TrendTracker score point.',
      nodeOverrides: {
        star_filtered_signal: {
          signalRules: {
            BUY: { minScore: 5 },
            SELL: { minScore: 6 }
          }
        }
      }
    },
    {
      id: 'custom_stricter_guardrail_adx',
      description: 'Raise Trend Guardrails minimum ADX.',
      nodeOverrides: {
        trend_guardrails: {
          minAdx: 25
        }
      }
    }
  ],
  null,
  2
);

const buildSimulationStages = (templateId: string, phaseIds: string[]) => {
  const template = TEMPLATE_PHASE_STAGES[templateId] ?? TEMPLATE_PHASE_STAGES.deployment_readiness;
  return Array.from(new Set(phaseIds.flatMap((phaseId) => template[phaseId] ?? [])));
};

const dateInputValue = (value: unknown, fallback: string) => {
  if (typeof value !== 'string' || !value.trim()) return fallback;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value.slice(0, 10) : date.toISOString().slice(0, 10);
};

const simulationPhaseIdsFromStages = (templateIds: string[], stages: unknown): string[] => {
  const stageSet = new Set(asArray(stages).map((item) => String(item || '').trim()).filter(Boolean));
  if (!stageSet.size) return ['phase1', 'phase2', 'phase3'];
  return Object.keys(SIMULATION_PHASES).filter((phaseId) => (
    templateIds.some((templateId) => buildSimulationStages(templateId, [phaseId]).some((stage) => stageSet.has(stage)))
  ));
};

const formFromSimulationRequest = (
  request: Record<string, unknown>,
  fallback: SimulationFormState
) => {
  const template = asRecord(request.template);
  const sweep = asRecord(template.parameterSweep);
  const execution = asRecord(request.execution);
  const postRunAnalyses = asRecord(request.postRunAnalyses);
  const monteCarloStress = asRecord(postRunAnalyses.monteCarloStress);
  const templateIds = asArray(template.templateIds).map((item) => String(item || '').trim()).filter(Boolean);
  const normalizedTemplateIds = templateIds.length
    ? templateIds
    : [String(template.templateId || 'deployment_readiness')].filter(Boolean);
  const candidates = asArray(sweep.candidates);
  const parameterSweepMode = String(sweep.mode || fallback.parameterSweepMode || 'auto');
  return {
    ...fallback,
    workflowId: String(request.workflowId || fallback.workflowId),
    workflowVersion: request.workflowVersion == null ? '' : String(request.workflowVersion),
    symbols: asArray(request.symbols).map((item) => String(item || '').trim()).filter(Boolean).join(', ') || fallback.symbols,
    timeframe: String(request.timeframe || fallback.timeframe),
    timeframes: asArray(request.timeframes).map((item) => String(item || '').trim()).filter(Boolean).join(', ') || fallback.timeframes,
    startDate: dateInputValue(request.startTime, fallback.startDate),
    endDate: dateInputValue(request.endTime, fallback.endDate),
    templateIds: normalizedTemplateIds,
    phaseIds: simulationPhaseIdsFromStages(normalizedTemplateIds, template.stages),
    optimizationObjective: String(request.optimizationObjective || fallback.optimizationObjective),
    simulationSpecMode: template.useCurrentSimulationSpec === false ? 'template_defaults' : 'workflow_current',
    targetSignalsPerDay: sweep.targetSignalsPerDay == null ? fallback.targetSignalsPerDay : String(sweep.targetSignalsPerDay),
    monteCarloStressEnabled: monteCarloStress.enabled !== false,
    parameterSweepMode,
    customCandidatesJson: parameterSweepMode === 'custom' ? JSON.stringify(candidates, null, 2) : fallback.customCandidatesJson,
    initialCash: execution.initialCash == null ? fallback.initialCash : String(execution.initialCash),
    defaultQuantity: execution.defaultQuantity == null ? fallback.defaultQuantity : String(execution.defaultQuantity),
    commissionModel: String(execution.commissionModel || fallback.commissionModel),
    slippageTicks: asArray(execution.slippageTicks).map((item) => String(item)).join(', ') || fallback.slippageTicks
  };
};

export default function StudioSimulationsPage({
  embedded = false,
  initialWorkflowId,
  initialRunId,
  initialWorkflowName,
  initialWorkflowVersion,
  initialPrefill = null,
  autoOpenCreateKey = 0,
  onAutoOpenCreateHandled,
  onApplyRecommendationPatch,
  onOpenWorkflow,
  studioCloudConfig,
  onCreditAction
}: StudioSimulationsPageProps) {
  const dispatch = useAppDispatch();
  const [runs, setRuns] = useState<StudioSimulationRunSummary[]>([]);
  const [runsTotal, setRunsTotal] = useState(0);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [logs, setLogs] = useState<StudioSimulationLogEntry[]>([]);
  const [stages, setStages] = useState<StudioSimulationStageResult[]>([]);
  const [report, setReport] = useState<StudioSimulationReport | null>(null);
  const [mcAnalyses, setMcAnalyses] = useState<StudioMonteCarloAnalysisSummary[]>([]);
  const [mcReport, setMcReport] = useState<Record<string, unknown> | null>(null);
  const [aiEvaluation, setAiEvaluation] = useState<StudioSimulationAiEvaluation | null>(null);
  const [recommendationPatch, setRecommendationPatch] = useState<StudioSimulationRecommendationPatch | null>(null);
  const [suggestedSweepPreview, setSuggestedSweepPreview] = useState<StudioSimulationSuggestedSweep | null>(null);
  const [aiEvaluating, setAiEvaluating] = useState(false);
  const [manualEvaluationOpen, setManualEvaluationOpen] = useState(false);
  const [manualEvaluationText, setManualEvaluationText] = useState(MANUAL_EVALUATION_TEMPLATE);
  const [manualEvaluationSaving, setManualEvaluationSaving] = useState(false);
  const [mcLoading, setMcLoading] = useState(false);
  const [manualEvaluationError, setManualEvaluationError] = useState<string | null>(null);
  const [applyingRecommendationPatch, setApplyingRecommendationPatch] = useState(false);
  const [suggestedSweepSubmitting, setSuggestedSweepSubmitting] = useState(false);
  const [detailExpanded, setDetailExpanded] = useState(false);
  const [stagesExpanded, setStagesExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [simulationPlanExpanded, setSimulationPlanExpanded] = useState(false);
  const [workflowVersions, setWorkflowVersions] = useState<StudioWorkflowVersionSummary[]>([]);
  const selectedRunIdRef = useRef<string | null>(null);
  const detailRequestRef = useRef(0);
  const workflowDefaultsRequestRef = useRef(0);
  const modalDismiss = useTopModalDismiss(modalOpen, () => setModalOpen(false));
  const manualEvaluationDismiss = useTopModalDismiss(manualEvaluationOpen, () => setManualEvaluationOpen(false));
  const createSimulationGuide = useOnceGuidance('simulation-create-v1', modalOpen);
  const [form, setForm] = useState<SimulationFormState>({
    workflowId: initialWorkflowId ?? '',
    workflowVersion: initialWorkflowVersion == null ? '' : String(initialWorkflowVersion),
    symbols: initialPrefill?.symbols.join(', ') || 'MNQ',
    timeframe: initialPrefill?.timeframe || '5m',
    timeframes: initialPrefill?.timeframes.join(', ') || '5m, 1h, 1d',
    startDate: initialPrefill?.startDate || daysAgoDate(60),
    endDate: initialPrefill?.endDate || todayDate(),
    templateIds: ['deployment_readiness', 'signal_diagnostics', 'execution_readiness'],
    phaseIds: ['phase1', 'phase2', 'phase3'],
    optimizationObjective: 'balanced_activity',
    simulationSpecMode: 'workflow_current',
    targetSignalsPerDay: '',
    monteCarloStressEnabled: true,
    parameterSweepMode: 'auto',
    customCandidatesJson: DEFAULT_CUSTOM_CANDIDATES_JSON,
    guidedRiskDailyLimit: '3',
    guidedEntryMaxDistance: '8',
    guidedOrderMaxSlippage: '1',
    guidedEeHardStop: '8',
    initialCash: initialPrefill?.initialCash || '100000',
    defaultQuantity: initialPrefill?.defaultQuantity || '1',
    commissionModel: initialPrefill?.commissionModel || 'IBKR_DEFAULT',
    slippageTicks: '0, 1, 2'
  });

  const openCreateModal = useCallback(() => {
    setSimulationPlanExpanded(false);
    setModalOpen(true);
  }, []);

  const loadWorkflowVersions = useCallback(async (workflowId: string, preferredVersion?: string | number | null) => {
    const normalizedWorkflowId = workflowId.trim();
    if (!normalizedWorkflowId) {
      setWorkflowVersions([]);
      setForm((current) => ({ ...current, workflowVersion: '' }));
      return;
    }
    try {
      const response = await fetchWorkflowVersions(normalizedWorkflowId, { pageSize: 100 });
      const versions = response.items;
      setWorkflowVersions(versions);
      const selectedVersion = preferredVersion == null || preferredVersion === ''
        ? versions.find((item) => item.isActiveVersion)?.version ?? versions[0]?.version
        : preferredVersion;
      setForm((current) => (
        current.workflowId === normalizedWorkflowId
          ? { ...current, workflowVersion: selectedVersion == null ? '' : String(selectedVersion) }
          : current
      ));
    } catch (err) {
      setWorkflowVersions([]);
      setError(err instanceof Error ? err.message : 'Failed to load workflow versions.');
    }
  }, []);

  useEffect(() => {
    void loadWorkflowVersions(form.workflowId, undefined);
  }, [form.workflowId, loadWorkflowVersions]);

  const selectedRun = useMemo(
    () => runs.find((item) => item.runId === selectedRunId) ?? null,
    [runs, selectedRunId]
  );

  useEffect(() => {
    selectedRunIdRef.current = selectedRunId;
  }, [selectedRunId]);

  useEffect(() => {
    if (!detailExpanded) return undefined;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setDetailExpanded(false);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [detailExpanded]);

  const allVisibleSelected = runs.length > 0 && runs.every((run) => selectedIds.has(run.runId));
  const selectedTemplates = form.templateIds
    .map((templateId) => TEMPLATE_DETAILS[templateId] ? { templateId, ...TEMPLATE_DETAILS[templateId] } : null)
    .filter((item): item is { templateId: string; label: string; tooltip: string; stages: string } => item !== null);
  const selectedTemplateLabels = selectedTemplates.map((item) => item.label).join(', ') || TEMPLATE_DETAILS.deployment_readiness.label;
  const selectedPhases = form.phaseIds
    .map((phaseId) => SIMULATION_PHASES[phaseId] ? { phaseId, ...SIMULATION_PHASES[phaseId] } : null)
    .filter((item): item is { phaseId: string; label: string; tooltip: string; stages: string } => item !== null);
  const selectedTemplateStages = selectedTemplates
    .map((item) => `${item.label}: ${buildSimulationStages(item.templateId, form.phaseIds).join(', ')}`)
    .join(' | ');
  const selectedPhaseLabels = selectedPhases.map((item) => item.label).join(', ');
  const workflowDisplayName = initialWorkflowName?.trim() || form.workflowId;
  const workflowVersionLabel = form.workflowVersion ? `V${form.workflowVersion}` : 'V-';
  const simulationSpecSourceText = form.simulationSpecMode === 'workflow_current'
    ? '使用策略当前 Simulation Spec；Template 负责选择自动化仿真阶段。'
    : '忽略策略当前 Simulation Spec，使用所选 Template 的默认仿真配置。';
  const selectedOptimizationObjective = OPTIMIZATION_OBJECTIVES[form.optimizationObjective] ?? OPTIMIZATION_OBJECTIVES.balanced_activity;
  const requiresTargetSignalsPerDay = ['increase_trade_count', 'decrease_trade_count'].includes(form.optimizationObjective);
  const targetSignalsPerDayPreview = Number(form.targetSignalsPerDay);
  const targetSignalsPerDayText = Number.isFinite(targetSignalsPerDayPreview) && targetSignalsPerDayPreview > 0
    ? `${targetSignalsPerDayPreview} signals/day`
    : requiresTargetSignalsPerDay
      ? '需要在创建任务前填写目标 signals/day。'
      : '未设置；该优化目标不需要固定的 signals/day 目标。';
  const parameterSweepText = !form.phaseIds.includes('phase3') || form.parameterSweepMode === 'disabled'
    ? '不会运行参数候选对比。'
    : form.parameterSweepMode === 'guided'
      ? '会使用弹窗里的 Guided candidate builder 生成 Risk/EE/Order runtimeSpec 候选并真实回放对比。'
    : form.parameterSweepMode === 'custom'
      ? '会使用下方 Custom candidates JSON 中的候选参数进行真实回放对比。'
      : '如果没有手工指定 candidates，后端会先跑 baseline，再按 optimization objective 和 target signals/day 与 baseline 的偏离方向生成系统候选并真实回放对比。';
  const simulationPlanDescription = [
    `本次会对 ${workflowDisplayName || 'selected strategy'} ${workflowVersionLabel} 在 ${form.startDate} 至 ${form.endDate} 的 ${form.symbols || '-'} / ${form.timeframes || form.timeframe} 数据窗口上运行 ${selectedTemplateLabels} 模板。`,
    `只会创建一个综合 Simulation 任务；后端会在同一个 run 内部展开 baseline、所选模板覆盖范围和参数候选，并最终生成一个综合报告。`,
    `任务阶段：${selectedPhaseLabels || 'no phases selected'}。默认覆盖 Phase 1 baseline、Phase 2 runtime execution、Phase 3 deep historical replay + parameter sweep。`,
    `优化目标：${selectedOptimizationObjective.label}；${selectedOptimizationObjective.description}`,
    `信号活跃度目标：${targetSignalsPerDayText}`,
    form.monteCarloStressEnabled
      ? 'Simulation 完成前会执行内联 Monte Carlo stress，并在报告里生成 MC stress 结果。'
      : '本次不会执行 Monte Carlo stress；报告会只包含确定性 simulation 结果。',
    `参数候选：${parameterSweepText}`,
    simulationSpecSourceText,
    `执行假设为 ${form.commissionModel} commission、${form.defaultQuantity || '1'} 口/股默认数量，并会覆盖 slippage ticks: ${form.slippageTicks || '-'}.`,
    `阶段覆盖：${selectedTemplateStages || TEMPLATE_DETAILS.deployment_readiness.stages}`,
    selectedTemplates.length === 1
      ? (TEMPLATE_GOALS[selectedTemplates[0].templateId] ?? TEMPLATE_GOALS.deployment_readiness)
      : '目标是一次性覆盖多个仿真视角，并在同一个综合报告中合并部署、信号诊断和执行层验证结论。',
    selectedTemplates.length === 1
      ? (TEMPLATE_CONCLUSIONS[selectedTemplates[0].templateId] ?? TEMPLATE_CONCLUSIONS.deployment_readiness)
      : '最终只生成一个 ready / watch / not_ready 综合结论，并保留各模板和候选参数的分项对比。'
  ];
  const currentExperimentStage = stages.find((stage) => (
    stage.status === 'running' && String(stage.stageId).startsWith('experiment_')
  )) ?? stages.find((stage) => stage.status === 'running') ?? null;
  const currentExperimentDiagnostics = asRecord(currentExperimentStage?.diagnostics);
  const currentExperimentSummary = asRecord(currentExperimentStage?.summary);
  const latestLog = logs[logs.length - 1] ?? null;
  const latestHeartbeatAt = String(
    currentExperimentDiagnostics.heartbeatAt
    ?? currentExperimentStage?.updatedAt
    ?? latestLog?.timestamp
    ?? selectedRun?.updatedAt
    ?? ''
  );
  const progressWindow = asRecord(currentExperimentDiagnostics.progressWindow);
  const selectedRunTitle = selectedRun
    ? `${selectedRun.strategyName}${selectedRun.workflowVersion != null ? ` - V${selectedRun.workflowVersion}` : ''}`
    : '';
  const aiEvaluationActive = aiEvaluating || isActiveAiEvaluationStatus(aiEvaluation?.status);

  const buildGuidedCandidates = () => {
    const candidates: Array<Record<string, unknown>> = [];
    const dailyLimit = finiteOrNull(form.guidedRiskDailyLimit);
    if (dailyLimit !== null && dailyLimit > 0) {
      candidates.push({
        id: 'guided_risk_daily_trade_limit',
        description: `Guided: test Risk daily trade limit = ${dailyLimit}.`,
        generatedBy: 'studio_guided_candidate_builder',
        runtimeSpecOverrides: {
          riskSpec: {
            rules: {
              preEntry: [
                {
                  ruleId: 'daily_trade_limit.guided',
                  type: 'daily_trade_limit',
                  enabled: true,
                  params: { maxTradesPerDay: dailyLimit }
                }
              ]
            }
          }
        }
      });
    }
    const entryDistance = finiteOrNull(form.guidedEntryMaxDistance);
    if (entryDistance !== null && entryDistance > 0) {
      candidates.push({
        id: 'guided_risk_entry_location',
        description: `Guided: test Risk entry max distance = ${entryDistance} points.`,
        generatedBy: 'studio_guided_candidate_builder',
        runtimeSpecOverrides: {
          riskSpec: {
            rules: {
              preEntry: [
                {
                  ruleId: 'entry_location.guided',
                  type: 'entry_location_gate',
                  enabled: true,
                  params: {
                    maxDistancePoints: entryDistance,
                    degradeDistancePoints: entryDistance * 0.7,
                    degradePositionMultiplier: 0.5
                  }
                }
              ]
            }
          }
        }
      });
    }
    const maxSlippage = finiteOrNull(form.guidedOrderMaxSlippage);
    if (maxSlippage !== null && maxSlippage >= 0) {
      candidates.push({
        id: 'guided_order_slippage_guard',
        description: `Guided: test OrderSpec max slippage = ${maxSlippage} ticks.`,
        generatedBy: 'studio_guided_candidate_builder',
        runtimeSpecOverrides: {
          orderSpec: {
            riskGuards: { maxSlippageTicks: maxSlippage }
          }
        }
      });
    }
    const hardStop = finiteOrNull(form.guidedEeHardStop);
    if (hardStop !== null && hardStop > 0) {
      candidates.push({
        id: 'guided_ee_hard_stop',
        description: `Guided: test EE hard stop = ${hardStop} points.`,
        generatedBy: 'studio_guided_candidate_builder',
        runtimeSpecOverrides: {
          eeSpec: {
            strategyEESpec: {
              rules: {
                risk: [
                  {
                    ruleId: 'hard_stop.guided',
                    type: 'hardStop',
                    enabled: true,
                    params: { mode: 'fixed_points', value: hardStop, unit: 'points', orderType: 'stop_market' }
                  }
                ]
              }
            }
          }
        }
      });
    }
    return candidates;
  };

  const loadRuns = async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await fetchSimulationRuns({ workflowId: initialWorkflowId ?? undefined });
      setRuns(response.items);
      setRunsTotal(response.total);
      setSelectedRunId((current) => {
        if (initialRunId && response.items.some((item) => item.runId === initialRunId)) {
          return initialRunId;
        }
        if (current && response.items.some((item) => item.runId === current)) {
          return current;
        }
        return response.items[0]?.runId ?? null;
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load simulations');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadRuns();
  }, [initialRunId, initialWorkflowId]);

  useEffect(() => {
    if (initialRunId && runs.some((item) => item.runId === initialRunId)) {
      setSelectedRunId(initialRunId);
    }
  }, [initialRunId, runs]);

  useEffect(() => {
    if (initialWorkflowId) {
      setForm((current) => ({
        ...current,
        workflowId: initialWorkflowId,
        workflowVersion: initialWorkflowVersion == null ? current.workflowVersion : String(initialWorkflowVersion)
      }));
    }
  }, [initialWorkflowId, initialWorkflowVersion]);

  useEffect(() => {
    const workflowId = initialWorkflowId?.trim();
    if (!workflowId) return;
    const requestId = workflowDefaultsRequestRef.current + 1;
    workflowDefaultsRequestRef.current = requestId;
    void fetchWorkflowDetail(workflowId).then((detail) => {
      if (workflowDefaultsRequestRef.current !== requestId) return;
      const timeframe =
        detail.workflow.executionProfile?.timeframe ||
        detail.workflow.universeSpec?.primaryTimeframe ||
        '1m';
      const timeframes = workflowTimeframes(detail.workflow);
      const symbols =
        detail.workflow.universeSpec?.symbols?.length
          ? detail.workflow.universeSpec.symbols.join(',')
          : detail.workflow.executionProfile?.symbol || 'MNQ';
      const detailWorkflowVersion = initialWorkflowVersion == null
        ? detail.versionNumber == null ? null : String(detail.versionNumber)
        : String(initialWorkflowVersion);
      setForm((current) => ({
        ...current,
        workflowId,
        workflowVersion: detailWorkflowVersion ?? current.workflowVersion,
        symbols: initialPrefill?.symbols.length ? initialPrefill.symbols.join(', ') : symbols,
        timeframe: initialPrefill?.timeframe || timeframe,
        timeframes: (initialPrefill?.timeframes.length ? initialPrefill.timeframes : timeframes.length ? timeframes : [timeframe]).join(', '),
        startDate: initialPrefill?.startDate || current.startDate,
        endDate: initialPrefill?.endDate || current.endDate,
        initialCash: initialPrefill?.initialCash || current.initialCash,
        defaultQuantity: initialPrefill?.defaultQuantity || current.defaultQuantity,
        commissionModel: initialPrefill?.commissionModel || current.commissionModel
      }));
      void loadWorkflowVersions(workflowId, detailWorkflowVersion);
    }).catch((err: unknown) => {
      if (workflowDefaultsRequestRef.current !== requestId) return;
      setError(err instanceof Error ? err.message : 'Failed to load workflow defaults.');
    });
  }, [initialPrefill, initialWorkflowId, initialWorkflowVersion, loadWorkflowVersions]);

  useEffect(() => {
    if (autoOpenCreateKey > 0) {
      openCreateModal();
      onAutoOpenCreateHandled?.(autoOpenCreateKey);
    }
  }, [autoOpenCreateKey, onAutoOpenCreateHandled, openCreateModal]);

  useEffect(() => {
    const requestId = detailRequestRef.current + 1;
    detailRequestRef.current = requestId;
    if (!selectedRunId) {
      setLogs([]);
      setStages([]);
      setStagesExpanded(false);
      setReport(null);
      setMcAnalyses([]);
      setMcReport(null);
      setAiEvaluation(null);
      setRecommendationPatch(null);
      setSuggestedSweepPreview(null);
      return;
    }
    const runId = selectedRunId;
    const isCurrentRequest = () => detailRequestRef.current === requestId && selectedRunIdRef.current === runId;
    setLogs([]);
    setStages([]);
    setStagesExpanded(selectedRun ? !isTerminalSimulationStatus(selectedRun.status) : false);
    setReport(null);
    setMcAnalyses([]);
    setMcReport(null);
    setAiEvaluation(null);
    setRecommendationPatch(null);
    setSuggestedSweepPreview(null);
    fetchSimulationLogs(runId)
      .then((payload) => {
        if (isCurrentRequest() && payload.runId === runId) setLogs(payload.items);
      })
      .catch(() => {
        if (isCurrentRequest()) setLogs([]);
      });
    fetchSimulationStages(runId)
      .then((payload) => {
        if (isCurrentRequest() && payload.runId === runId) setStages(payload.items);
      })
      .catch(() => {
        if (isCurrentRequest()) setStages([]);
      });
    if (selectedRun?.status === 'completed') {
      fetchSimulationReportSummary(runId)
        .then((payload) => {
          if (!isCurrentRequest() || payload.runId !== runId) return;
          setReport(payload);
          void fetchSimulationRecommendationPatch(runId)
            .then((patch) => {
              if (isCurrentRequest() && patch.runId === runId) setRecommendationPatch(patch);
            })
            .catch(() => {
              if (isCurrentRequest()) setRecommendationPatch(null);
            });
          void fetchSimulationSuggestedSweep(runId)
            .then((preview) => {
              if (isCurrentRequest() && preview.runId === runId) setSuggestedSweepPreview(preview);
            })
            .catch(() => {
              if (isCurrentRequest()) setSuggestedSweepPreview(null);
            });
        })
        .catch(() => {
          if (isCurrentRequest()) {
            setReport(null);
            setRecommendationPatch(null);
            setSuggestedSweepPreview(null);
          }
        });
      setMcLoading(true);
      fetchMonteCarloAnalyses({ sourceType: 'studio_simulation', sourceRunId: runId })
        .then((payload) => {
          if (!isCurrentRequest()) return;
          setMcAnalyses(payload.items);
          const latestReport = payload.items.find((item) => ['completed', 'blocked'].includes(item.status));
          if (!latestReport) {
            setMcReport(null);
            return;
          }
          void fetchMonteCarloReport(latestReport.analysisId)
            .then((response) => {
              if (isCurrentRequest() && response.analysisId === latestReport.analysisId) setMcReport(response.report);
            })
            .catch(() => {
              if (isCurrentRequest()) setMcReport(null);
            });
        })
        .catch(() => {
          if (isCurrentRequest()) {
            setMcAnalyses([]);
            setMcReport(null);
          }
        })
        .finally(() => {
          if (isCurrentRequest()) setMcLoading(false);
        });
    }
    fetchSimulationAiEvaluation(runId)
      .then((payload) => {
        if (isCurrentRequest()) setAiEvaluation(payload.evaluation);
      })
      .catch(() => {
        if (isCurrentRequest()) setAiEvaluation(null);
      });
  }, [selectedRunId, selectedRun?.status]);

  useEffect(() => {
    const shouldStream = selectedRun
      ? ['queued', 'running'].includes(selectedRun.status) || isActiveAiEvaluationStatus(aiEvaluation?.status)
      : false;
    if (!selectedRunId || !selectedRun || !shouldStream) {
      return;
    }
    const runId = selectedRunId;
    const source = new EventSource(buildSimulationStreamUrl(runId));
    const applyPayload = (payload: SimulationStreamPayload) => {
      if (selectedRunIdRef.current !== runId || (payload.run && payload.run.runId !== runId)) {
        return;
      }
      if (payload.run) {
        setRuns((current) => current.map((item) => (item.runId === payload.run?.runId ? payload.run : item)));
        setStagesExpanded(!isTerminalSimulationStatus(payload.run.status));
      }
      if (payload.recentLogs) {
        setLogs(payload.recentLogs);
      }
      if (payload.stages) {
        setStages(payload.stages);
      }
      if ('aiEvaluation' in payload) {
        setAiEvaluation(payload.aiEvaluation ?? null);
        setAiEvaluating(isActiveAiEvaluationStatus(payload.aiEvaluation?.status));
      }
    };
    source.addEventListener('progress', (event) => {
      applyPayload(JSON.parse((event as MessageEvent).data) as SimulationStreamPayload);
    });
    source.addEventListener('done', (event) => {
      applyPayload(JSON.parse((event as MessageEvent).data) as SimulationStreamPayload);
      source.close();
      void loadRuns();
    });
    source.onerror = () => source.close();
    return () => source.close();
  }, [aiEvaluation?.status, selectedRunId, selectedRun?.status]);

  const submit = async () => {
    onCreditAction?.();
    const workflowId = form.workflowId.trim();
    if (!workflowId) {
      setError('Strategy is required.');
      return;
    }
    if (!form.templateIds.length) {
      setError('Select at least one simulation template.');
      return;
    }
    if (!form.phaseIds.length) {
      setError('Select at least one simulation phase.');
      return;
    }
    const targetSignalsPerDay = Number(form.targetSignalsPerDay);
    const requiresTargetSignalsPerDay = ['increase_trade_count', 'decrease_trade_count'].includes(form.optimizationObjective);
    if (requiresTargetSignalsPerDay && (!Number.isFinite(targetSignalsPerDay) || targetSignalsPerDay <= 0)) {
      setError('Target signals/day is required and must be greater than 0.');
      return;
    }
    let customCandidates: unknown[] = [];
    if (form.phaseIds.includes('phase3') && form.parameterSweepMode === 'custom') {
      try {
        const parsed = JSON.parse(form.customCandidatesJson);
        if (!Array.isArray(parsed)) {
          setError('Custom candidates JSON must be an array.');
          return;
        }
        customCandidates = parsed;
      } catch (err) {
        setError(err instanceof Error ? `Invalid custom candidates JSON: ${err.message}` : 'Invalid custom candidates JSON.');
        return;
      }
    }
    if (form.phaseIds.includes('phase3') && form.parameterSweepMode === 'guided') {
      customCandidates = buildGuidedCandidates();
      if (!customCandidates.length) {
        setError('Guided candidates require at least one valid numeric parameter.');
        return;
      }
    }
    const parameterSweepEnabled = form.phaseIds.includes('phase3') && form.parameterSweepMode !== 'disabled';
    setSubmitting(true);
    setError(null);
    try {
      const payload = {
        workflowId,
        workflowVersion: form.workflowVersion ? Number(form.workflowVersion) : undefined,
        symbols: form.symbols.split(',').map((item) => item.trim()).filter(Boolean),
        timeframe: form.timeframe.trim(),
        timeframes: form.timeframes.split(',').map((item) => item.trim()).filter(Boolean),
        ...toUtcWindow(form.startDate, form.endDate),
        optimizationObjective: form.optimizationObjective,
        template: {
          templateId: form.templateIds.length > 1 ? 'all_templates' : form.templateIds[0],
          templateIds: form.templateIds,
          stages: Array.from(new Set(form.templateIds.flatMap((templateId) => buildSimulationStages(templateId, form.phaseIds)))),
          useCurrentSimulationSpec: form.simulationSpecMode === 'workflow_current',
          parameterSweep: {
            enabled: parameterSweepEnabled,
            mode: form.parameterSweepMode,
            ...(Number.isFinite(targetSignalsPerDay) && targetSignalsPerDay > 0 ? { targetSignalsPerDay } : {}),
            candidates: ['custom', 'guided'].includes(form.parameterSweepMode) ? customCandidates : []
          }
        },
        execution: {
          initialCash: Number(form.initialCash || 0),
          defaultQuantity: Number(form.defaultQuantity || 1),
          commissionModel: form.commissionModel,
          fillModel: 'next_bar_open',
          slippageTicks: form.slippageTicks.split(',').map((item) => Number(item.trim())).filter((item) => Number.isFinite(item))
        },
        postRunAnalyses: {
          monteCarloStress: {
            enabled: form.monteCarloStressEnabled,
            disabledByUser: !form.monteCarloStressEnabled,
            profile: 'execution_readiness',
            seed: 20260613,
            iterationCount: 1000,
            methods: ['execution_stress', 'risk_rule_stress', 'parameter_fragility'],
            constraints: {},
            stress: {}
          }
        }
      };
      const response = await createSimulationRun(payload);
      setRuns((current) => [
        response.run,
        ...current.filter((item) => item.runId !== response.run.runId)
      ]);
      setRunsTotal((current) => current + (runs.some((item) => item.runId === response.run.runId) ? 0 : 1));
      setSelectedRunId(response.run.runId);
      setModalOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create simulation');
    } finally {
      setSubmitting(false);
    }
  };

  const handleCancel = async () => {
    if (!selectedRunId) return;
    const response = await cancelSimulationRun(selectedRunId);
    setRuns((current) => current.map((item) => (item.runId === response.run.runId ? response.run : item)));
  };

  const handleRerun = async () => {
    if (!selectedRunId) return;
    try {
      const response = await fetchSimulationRun(selectedRunId);
      const request = asRecord(response.request);
      if (!Object.keys(request).length) {
        dispatch(addToast({ message: 'Current simulation request is not available for prefill.', variant: 'warning', duration: 5000 }));
        return;
      }
      setError(null);
      setForm((current) => formFromSimulationRequest(request, current));
      void loadWorkflowVersions(
        String(request.workflowId || ''),
        request.workflowVersion == null ? undefined : String(request.workflowVersion)
      );
      setSimulationPlanExpanded(false);
      setModalOpen(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load simulation request');
    }
  };

  const handleSuggestedSweepRerun = async () => {
    onCreditAction?.();
    if (!selectedRunId || selectedRun?.status !== 'completed') return;
    setSuggestedSweepSubmitting(true);
    setError(null);
    try {
      const response = await rerunSimulationWithSuggestedSweep(selectedRunId);
      setRuns((current) => [response.run, ...current.filter((item) => item.runId !== response.run.runId)]);
      setRunsTotal((current) => current + (runs.some((item) => item.runId === response.run.runId) ? 0 : 1));
      setSelectedRunId(response.run.runId);
      dispatch(addToast({ message: `Started suggested sweep ${response.run.runId}.`, variant: 'success', duration: 3000 }));
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to start suggested sweep';
      if (err instanceof StudioApiError && err.status && err.status >= 400 && err.status < 500) {
        dispatch(addToast({ message, variant: 'warning', duration: 5000 }));
      } else {
        setError(message);
      }
    } finally {
      setSuggestedSweepSubmitting(false);
    }
  };

  const runAiEvaluation = async () => {
    onCreditAction?.();
    if (!selectedRunId || selectedRun?.status !== 'completed') return;
    setAiEvaluating(true);
    setError(null);
    try {
      const response = await generateSimulationAiEvaluation(selectedRunId, {
        templateId: 'strategy-simulation-evaluation-default',
        includeEvents: 40
      });
      setAiEvaluation(response.evaluation);
      setAiEvaluating(isActiveAiEvaluationStatus(response.evaluation?.status));
      if (!response.ok && response.error) {
        setError(response.error);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to generate AI evaluation');
      setAiEvaluating(false);
    }
  };

  const openManualEvaluation = () => {
    setManualEvaluationError(null);
    const existingEvaluation = asRecord(aiEvaluation?.evaluation);
    if (Object.keys(existingEvaluation).length) {
      setManualEvaluationText(JSON.stringify(existingEvaluation, null, 2));
    } else {
      setManualEvaluationText(MANUAL_EVALUATION_TEMPLATE);
    }
    setManualEvaluationOpen(true);
  };

  const saveManualEvaluation = async () => {
    if (!selectedRunId || selectedRun?.status !== 'completed') return;
    setManualEvaluationSaving(true);
    setManualEvaluationError(null);
    try {
      const parsed = JSON.parse(manualEvaluationText);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('Manual evaluation must be a JSON object.');
      }
      const response = await saveManualSimulationAiEvaluation(selectedRunId, {
        templateId: 'manual-simulation-evaluation',
        evaluation: parsed as Record<string, unknown>
      });
      setAiEvaluation(response.evaluation);
      setManualEvaluationOpen(false);
      setError(null);
    } catch (err) {
      setManualEvaluationError(err instanceof Error ? err.message : 'Failed to save manual evaluation');
    } finally {
      setManualEvaluationSaving(false);
    }
  };

  const applyRecommendationPatch = async () => {
    if (!selectedRunId || !onApplyRecommendationPatch) return;
    setApplyingRecommendationPatch(true);
    setError(null);
    try {
      const patch = await fetchSimulationRecommendationPatch(selectedRunId);
      setRecommendationPatch(patch);
      if (!patch.applicable) {
        setError(patch.reason || 'No verified simulation recommendation can be applied to the strategy draft.');
        return;
      }
      await onApplyRecommendationPatch(patch);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to apply simulation recommendation');
    } finally {
      setApplyingRecommendationPatch(false);
    }
  };

  const selectRun = (runId: string) => {
    setSelectedRunId(runId);
  };

  const toggleSelected = (runId: string) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(runId)) next.delete(runId);
      else next.add(runId);
      return next;
    });
  };

  const toggleSelectAllVisible = () => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (allVisibleSelected) {
        runs.forEach((run) => next.delete(run.runId));
      } else {
        runs.forEach((run) => next.add(run.runId));
      }
      return next;
    });
  };

  const deleteSelected = async () => {
    const ids = Array.from(selectedIds);
    if (!ids.length) return;
    const confirmed = window.confirm(`Delete ${ids.length} selected simulation${ids.length > 1 ? 's' : ''}? This cannot be undone.`);
    if (!confirmed) return;
    setError(null);
    try {
      await deleteSimulationRuns(ids);
      if (selectedRunId && selectedIds.has(selectedRunId)) {
        setSelectedRunId(null);
        setLogs([]);
        setStages([]);
        setReport(null);
        setAiEvaluation(null);
        setRecommendationPatch(null);
      }
      setSelectedIds(new Set());
      await loadRuns();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete simulations');
    }
  };

  const runCountLabel = loading && !runs.length ? '...' : `(${runs.length}/${runsTotal})`;

  return (
    <div className={clsx(styles.page, embedded && styles.embeddedPage)}>
      <aside className={styles.sidebar}>
        <div className={styles.sidebarHeader}>
          <div className={styles.titleRow}>
            <div>
              <h1 className={styles.title}>Simulations {runCountLabel}</h1>
              <p className={styles.subtitle}>Strategy-level simulation runs backed by MariaDB.</p>
            </div>
            <button className={styles.primaryButton} type="button" onClick={openCreateModal}>
              New
            </button>
          </div>
          <div className={styles.actionRow}>
            <button className={styles.secondaryButton} type="button" onClick={() => void loadRuns()}>
              Refresh
            </button>
            <button className={styles.dangerButton} type="button" disabled={!selectedIds.size} onClick={() => void deleteSelected()}>
              Delete
            </button>
          </div>
          {error ? <div className={styles.errorText}>{error}</div> : null}
        </div>
        <div className={styles.filters}>
          <label className={styles.selectAllRow}>
            <input
              type="checkbox"
              checked={allVisibleSelected}
              disabled={!runs.length}
              onChange={toggleSelectAllVisible}
            />
            <span>Select all visible ({runs.length}/{runsTotal})</span>
          </label>
        </div>
        <div className={styles.runList}>
          {loading ? <div className={styles.empty}>Loading simulations...</div> : null}
          {!loading && !runs.length ? <div className={styles.empty}>No simulations found.</div> : null}
          {runs.map((run) => (
            <div
              key={run.runId}
              className={clsx(styles.runItem, selectedRunId === run.runId && styles.runItemActive)}
              onClick={() => selectRun(run.runId)}
            >
              <input
                type="checkbox"
                checked={selectedIds.has(run.runId)}
                onClick={(event) => event.stopPropagation()}
                onChange={() => toggleSelected(run.runId)}
              />
              <div className={styles.runMain}>
                <div className={styles.runTitle}>
                  {run.strategyName}
                  {run.workflowVersion ? ` - V${run.workflowVersion}` : ''}
                </div>
                <div className={styles.runMeta}>
                  <span className={styles.statusTag}>{run.status}</span>
                  <span>V{run.workflowVersion ?? '-'}</span>
                  <span>{run.templateId}</span>
                </div>
                <div className={styles.runSummary}>
                  <span>{run.symbols.join(', ')}</span>
                  <span>{run.timeframe}</span>
                  <span>{formatPercent(run.progress)}</span>
                  <span>{formatTime(run.updatedAt)}</span>
                </div>
              </div>
            </div>
          ))}
        </div>
      </aside>

      <main className={clsx(styles.main, styles.content, detailExpanded && styles.simulationExpandedContent)}>
        {!selectedRun ? <div className={styles.empty}>Select a simulation run.</div> : null}
        {selectedRun ? (
          <>
            <section className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <h2 className={styles.cardTitle}>
                    {onOpenWorkflow ? (
                      <button type="button" className={styles.titleLinkButton} onClick={() => onOpenWorkflow(selectedRun.workflowId)}>
                        {selectedRunTitle}
                      </button>
                    ) : selectedRunTitle}
                  </h2>
                  <p className={styles.subtitle}>{selectedRun.runId} · {selectedRun.statusMessage ?? selectedRun.status}</p>
                </div>
                <div className={styles.headerActions}>
                  <button
                    className={styles.secondaryButton}
                    type="button"
                    aria-label={detailExpanded ? 'Collapse simulation details' : 'Expand simulation details'}
                    title={detailExpanded ? 'Collapse simulation details' : 'Expand simulation details'}
                    onClick={() => setDetailExpanded((current) => !current)}
                  >
                    {detailExpanded ? '][' : '[ ]'}
                  </button>
                  <button className={styles.secondaryButton} type="button" onClick={() => void handleRerun()}>Simulation Again</button>
                  {['queued', 'running'].includes(selectedRun.status) ? (
                    <button className={styles.dangerButton} type="button" onClick={handleCancel}>Cancel</button>
                  ) : null}
                </div>
              </div>
              <div className={styles.metricGrid}>
                <div><span className={styles.metricLabel}>Progress</span><strong>{formatPercent(selectedRun.progress)}</strong></div>
                <div><span className={styles.metricLabel}>Last Heartbeat</span><strong>{formatActivityTime(latestHeartbeatAt, isTerminalSimulationStatus(selectedRun.status))}</strong></div>
                <div><span className={styles.metricLabel}>Verdict</span><strong>{selectedRun.verdict ?? '-'}</strong></div>
                <div><span className={styles.metricLabel}>Confidence</span><strong>{selectedRun.confidenceScore ?? '-'}</strong></div>
                <div><span className={styles.metricLabel}>Window</span><strong>{formatTime(selectedRun.startTime)} - {formatTime(selectedRun.endTime)}</strong></div>
              </div>
              {currentExperimentStage ? (
                <div className={styles.progressDetail}>
                  <strong>{String(currentExperimentDiagnostics.label ?? currentExperimentSummary.experimentId ?? currentExperimentStage.stageId)}</strong>
                  <span>
                    {formatDecimal(currentExperimentDiagnostics.primaryBars, 0)} bars · {String(currentExperimentDiagnostics.primarySymbol ?? selectedRun.symbols.join(', '))} {String(currentExperimentDiagnostics.primaryTimeframe ?? selectedRun.timeframe)}
                    {progressWindow.start != null && progressWindow.end != null ? ` · progress window ${formatPercent(asNumber(progressWindow.start))}-${formatPercent(asNumber(progressWindow.end))}` : ''}
                  </span>
                  <span>{String(currentExperimentDiagnostics.note ?? selectedRun.statusMessage ?? '')}</span>
                </div>
              ) : null}
            </section>

            <section className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <h3 className={styles.cardTitle}>Stages</h3>
                  <p className={styles.subtitle}>
                    {isTerminalSimulationStatus(selectedRun.status) ? 'Collapsed after completion.' : 'Live execution progress.'}
                  </p>
                </div>
                <button className={styles.secondaryButton} type="button" onClick={() => setStagesExpanded((current) => !current)}>
                  {stagesExpanded ? '^' : 'v'}
                </button>
              </div>
              {stagesExpanded ? (
                <div className={styles.tableWrap}>
                  <table className={styles.table}>
                    <thead><tr><th>Phase</th><th>Stage</th><th>Status</th><th>Progress</th><th>Updated</th><th>Scope</th><th>Note</th></tr></thead>
                    <tbody>
                      {stages.map((stage) => {
                        const stageDiagnostics = asRecord(stage.diagnostics);
                        const stageProgress = stage.status === 'running' && stageDiagnostics.elapsedSeconds != null
                          ? `running · ${formatDuration(stageDiagnostics.elapsedSeconds)}`
                          : formatPercent(stage.progress);
                        return (
                          <tr key={stage.stageId}>
                            <td>{String(stage.summary.phaseLabel ?? stage.summary.phaseId ?? '-')}</td>
                            <td>{stage.stageId}</td>
                            <td>{stage.status}</td>
                            <td>{stageProgress}</td>
                            <td>{formatActivityTime(stage.updatedAt ?? stage.finishedAt ?? stage.startedAt, isTerminalSimulationStatus(stage.status))}</td>
                            <td>{Array.isArray(stage.summary.scope) ? stage.summary.scope.join(', ') : '-'}</td>
                            <td>{String(stageDiagnostics.note ?? '')}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              ) : null}
            </section>

            <section className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <h3 className={styles.cardTitle}>Report</h3>
                  <p className={styles.subtitle}>
                    {aiEvaluation ? `AI evaluation status: ${aiEvaluation.status}` : 'Generate a structured LLM review after the simulation completes.'}
                  </p>
                </div>
                <div className={styles.headerActions}>
                  <button
                    className={styles.secondaryButton}
                    type="button"
                    disabled={aiEvaluationActive || selectedRun.status !== 'completed'}
                    onClick={() => void runAiEvaluation()}
                  >
                    {aiEvaluationActive ? 'Analyzing...' : 'Analyze with LLM'} <CreditCostMark estimateKey="simulation_ai_evaluate" estimates={studioCloudConfig?.creditEstimates} />
                  </button>
                  {aiEvaluation && ['llm_request_failed', 'llm_parse_failed', 'llm_not_configured'].includes(String(aiEvaluation.status)) ? (
                    <button
                      className={styles.primaryButton}
                      type="button"
                      disabled={selectedRun.status !== 'completed'}
                      onClick={openManualEvaluation}
                    >
                      Manual entry
                    </button>
                  ) : null}
                </div>
              </div>
              {report ? (() => {
                const signalDiagnostics = asRecord(report.signalDiagnostics);
                const metrics = asRecord(signalDiagnostics.metrics);
                const suggestedNextSweep = asRecord(signalDiagnostics.suggestedNextSweep);
                const suggestedSweepAvailable = suggestedSweepPreview?.available ?? true;
                const suggestedSweepCandidates = (
                  suggestedSweepPreview
                    ? suggestedSweepPreview.candidates
                    : asArray(suggestedNextSweep.candidates).map(asRecord)
                );
                const suggestedSweepStopSummary = suggestedSweepPreview && !suggestedSweepPreview.available
                  ? suggestedSweepPreview.summary || suggestedSweepPreview.reason || 'No further suggested sweep is available for this run.'
                  : '';
                const suggestedSweepPatch = suggestedSweepPreview?.templatePatch ?? {
                  parameterSweep: {
                    enabled: true,
                    mode: 'suggested_next_sweep',
                    candidates: suggestedSweepCandidates
                  }
                };
                const riskDiagnostics = asRecord(report.riskDiagnostics);
                const exitDiagnostics = asRecord(report.exitDiagnostics);
                const orderDiagnostics = asRecord(report.orderDiagnostics);
                const tradeDiagnostics = asRecord(report.tradeDiagnostics);
                const activityDiagnostics = asRecord(report.activityDiagnostics);
                const signalActivity = asRecord(activityDiagnostics.signalActivity);
                const orderActivity = asRecord(activityDiagnostics.orderActivity);
                const tradeMetrics = asRecord(tradeDiagnostics.baseline);
                const storedConfidenceModel = asRecord(signalDiagnostics.confidenceModel);
                const targetPerDay = metrics.targetSignalsPerDay == null ? null : asNumber(metrics.targetSignalsPerDay);
                const avgSignalsPerDay = asNumber(metrics.avgSignalsPerDay);
                const referenceOrdersPerDay = orderActivity.referenceOrdersPerDay == null ? null : asNumber(orderActivity.referenceOrdersPerDay);
                const avgOrdersPerDay = orderActivity.avgOrdersPerDay == null ? asNumber(orderDiagnostics.avgOrdersPerDay) : asNumber(orderActivity.avgOrdersPerDay);
                const signalPressure = targetPerDay && targetPerDay > 0 ? Math.abs(avgSignalsPerDay - targetPerDay) / targetPerDay : 0;
                const orderPressure = referenceOrdersPerDay && referenceOrdersPerDay > 0 ? Math.abs(avgOrdersPerDay - referenceOrdersPerDay) / referenceOrdersPerDay : 0;
                const directionPressure = String(metrics.directionSequencePolicy ?? '') === 'emits_on_direction_change_only'
                  ? 0
                  : asNumber(metrics.directionAlternationRate ?? metrics.trendFlipRate);
                const slippagePressure = Math.min(asNumber(orderDiagnostics.avgExpectedSlippage) / 10, 1);
                const fallbackPressure = signalPressure + orderPressure + directionPressure + slippagePressure;
                const confidenceModel = Object.keys(storedConfidenceModel).length ? storedConfidenceModel : {
                  meaning: 'confidence_in_verdict_not_deployment_probability',
                  formula: 'clamp(0.86 - readinessPressure * 0.16, 0.45, 0.92)',
                  readinessPressure: fallbackPressure,
                  rawConfidence: 0.86 - fallbackPressure * 0.16,
                  finalConfidence: report.confidenceScore,
                  components: [
                    {
                      key: 'signal_target_deviation_pressure',
                      value: signalPressure,
                      reason: targetPerDay && targetPerDay > 0 ? `avgSignalsPerDay ${formatDecimal(avgSignalsPerDay, 4)} versus target ${formatDecimal(targetPerDay, 4)}` : 'no signal target configured'
                    },
                    {
                      key: 'order_frequency_pressure',
                      value: orderPressure,
                      reason: referenceOrdersPerDay && referenceOrdersPerDay > 0 ? `avgOrdersPerDay ${formatDecimal(avgOrdersPerDay, 4)} versus backtestOrdersPerDay ${formatDecimal(referenceOrdersPerDay, 4)}` : 'no backtest order reference configured'
                    },
                    {
                      key: 'direction_alternation_pressure',
                      value: directionPressure,
                      reason: String(metrics.directionSequencePolicy ?? '') === 'emits_on_direction_change_only' ? 'not counted for direction-change-only signal streams' : 'raw direction alternation pressure'
                    },
                    {
                      key: 'execution_slippage_pressure',
                      value: slippagePressure,
                      reason: `avgExpectedSlippage ${formatDecimal(orderDiagnostics.avgExpectedSlippage, 4)} divided by 10.0`
                    }
                  ]
                };
                const confidenceComponents = asArray(confidenceModel.components).map(asRecord);
                const summary = Array.isArray(signalDiagnostics.summary)
                  ? signalDiagnostics.summary.map((item) => normalizeSimulationSummary(String(item), report.verdict))
                  : [];
                const candidateComparisons = asArray(signalDiagnostics.candidateComparisons).map(asRecord);
                const aiPayload = asRecord(aiEvaluation?.evaluation);
                const aiSummary = String(aiPayload.summary ?? aiEvaluation?.summary ?? '');
                const aiStrengths = asArray(aiPayload.strengths ?? aiEvaluation?.strengths).map(String);
                const aiWeaknesses = asArray(aiPayload.weaknesses ?? aiEvaluation?.weaknesses).map(String);
                const aiRiskWarnings = asArray(aiPayload.riskWarnings ?? aiEvaluation?.riskWarnings).map(String);
                const aiNextActions = asArray(aiPayload.nextActions ?? aiEvaluation?.nextActions).map(String);
                const aiRecommendation = String(aiPayload.recommendation ?? aiPayload.paperTestRecommendation ?? aiEvaluation?.recommendation ?? 'n/a');
                const baselineSignalCount = asNumber(metrics.signalCount);
                const reportObjective = String(report.template.optimizationObjective ?? metrics.optimizationObjective ?? 'balanced_activity');
                const reportObjectiveDetail = OPTIMIZATION_OBJECTIVES[reportObjective] ?? OPTIMIZATION_OBJECTIVES.balanced_activity;
                const verdictLabel = VERDICT_LABELS[report.verdict] ?? report.verdict;
                const latestMc = mcAnalyses[0] ?? null;
                const mcExecutionStress = asRecord(mcReport?.executionStress);
                const mcRiskRuleStress = asRecord(mcReport?.riskRuleStress);
                const mcParameterFragility = asRecord(mcReport?.parameterFragility);
                const mcWorstScenario = asRecord(mcExecutionStress.worstScenario);
                const mcCompareMetrics = asRecord(mcReport?.compareMetrics);
                const mcRiskBreakdown = asRecord(mcRiskRuleStress.blockedEventBreakdown);
                const mcRiskByRule = asRecord(mcRiskBreakdown.byRule);
                const mcRiskBySource = asRecord(mcRiskBreakdown.bySource);
                const mcEventMetrics = asRecord(mcParameterFragility.eventMetrics);
                const diagnosticNotes = [
                  'This deterministic report is a deployment-readiness gate for the selected simulation templates; it is not a profit forecast.',
                  'The automated objective is strategy-parameter quality: preserve a comparable activity sample while improving signal, Risk, Exit Engine, Order, and closed-trade diagnostics.'
                ];
                return (
                  <div className={styles.reportGrid}>
                    <div className={styles.reportMainColumn}>
                      <div>
                        <p className={styles.subtitle}>Strategy</p>
                        <strong>{String(report.workflow.name ?? selectedRun.strategyName)} · V{String(report.workflow.workflowVersion ?? selectedRun.workflowVersion ?? '-')}</strong>
                        <div className={styles.metricGrid}>
                          <div className={styles.metric}><span className={styles.metricLabel}>Verdict</span><div className={styles.metricValue}>{verdictLabel}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Verdict confidence</span><div className={styles.metricValue}>{formatRatio(report.confidenceScore)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Signals/day</span><div className={styles.metricValue}>{formatDecimal(metrics.avgSignalsPerDay)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Orders/day</span><div className={styles.metricValue}>{formatDecimal(avgOrdersPerDay)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Backtest orders/day</span><div className={styles.metricValue}>{referenceOrdersPerDay == null ? 'n/a' : formatDecimal(referenceOrdersPerDay)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Objective</span><div className={styles.metricValue}>{reportObjectiveDetail.label}</div></div>
                        </div>
                        <p className={styles.fieldHint}>
                          Signal target: {formatSignalTargetReference(signalActivity.targetSignalsPerDay ?? metrics.targetSignalsPerDay, signalActivity.targetSignalsSource ?? metrics.targetSignalsSource)}; order reference source: {formatSimulationSourceLabel(orderActivity.referenceOrdersSource)}; objective: {reportObjectiveDetail.description}
                        </p>
                        <div className={styles.infoPanel}>
                          <div className={styles.aiEvalSectionTitle}>Confidence calculation</div>
                          <p className={styles.fieldHint}>
                            This is confidence in the verdict, not the probability that the strategy is deployable. Formula: {String(confidenceModel.formula ?? 'n/a')}; readinessPressure {formatDecimal(confidenceModel.readinessPressure, 4)} gives raw {formatDecimal(confidenceModel.rawConfidence, 4)} and final {formatRatio(report.confidenceScore)}.
                          </p>
                          {confidenceComponents.length ? (
                            <ul className={styles.simPlainList}>
                              {confidenceComponents.map((component, index) => (
                                <li key={String(component.key ?? index)}>
                                  <strong>{String(component.key ?? 'component')}</strong>: {formatDecimal(component.value, 4)} ({String(component.reason ?? '')})
                                </li>
                              ))}
                            </ul>
                          ) : null}
                        </div>
                        <div className={styles.infoPanel}>
                          <div className={styles.aiEvalSectionTitle}>What this run checks</div>
                          <ul className={styles.simPlainList}>
                            {diagnosticNotes.map((item, index) => <li key={index}>{item}</li>)}
                          </ul>
                        </div>
                      </div>

                      <div>
                        <p className={styles.subtitle}>Conclusion</p>
                        <ul className={styles.simPlainList}>
                          {summary.map((item, index) => <li key={index}>{item}</li>)}
                        </ul>
                      </div>

                      <div>
                        <p className={styles.subtitle}>Diagnostics</p>
                        <div className={styles.metricGrid}>
                          <div className={styles.metric}><span className={styles.metricLabel}>Trend flips</span><div className={styles.metricValue}>{formatRatio(metrics.trendFlipRate)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Repeat rate</span><div className={styles.metricValue}>{formatRatio(metrics.sameDirectionRepeatRate)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Risk coverage</span><div className={styles.metricValue}>{formatRatio(riskDiagnostics.coverage)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Exit events</span><div className={styles.metricValue}>{formatDecimal(exitDiagnostics.exitEvents, 0)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Fill prob</span><div className={styles.metricValue}>{formatRatio(orderDiagnostics.avgFillProbability)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Exp slip</span><div className={styles.metricValue}>{formatDecimal(orderDiagnostics.avgExpectedSlippage)}</div></div>
                        </div>
                      </div>

                      <div>
                        <p className={styles.subtitle}>Trade Performance</p>
                        <div className={styles.metricGrid}>
                          <div className={styles.metric}><span className={styles.metricLabel}>Closed trades</span><div className={styles.metricValue}>{formatDecimal(tradeMetrics.closedTrades, 0)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Total PnL</span><div className={clsx(styles.metricValue, signedMetricTone(tradeMetrics.totalPnl))}>{formatDecimal(tradeMetrics.totalPnl, 2)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Win rate</span><div className={styles.metricValue}>{formatRatio(tradeMetrics.winRate)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Profit factor</span><div className={clsx(styles.metricValue, tradeMetrics.profitFactor == null ? undefined : asNumber(tradeMetrics.profitFactor) >= 1 ? styles.positive : styles.negative)}>{tradeMetrics.profitFactor == null ? 'n/a' : formatDecimal(tradeMetrics.profitFactor, 2)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Max drawdown</span><div className={clsx(styles.metricValue, asNumber(tradeMetrics.maxDrawdown) !== 0 && styles.negative)}>{formatDecimal(tradeMetrics.maxDrawdown, 2)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Trades/year</span><div className={styles.metricValue}>{formatDecimal(tradeMetrics.tradesPerYear, 2)}</div></div>
                        </div>
                        <p className={styles.fieldHint}>
                          Source: {String(tradeMetrics.source ?? tradeDiagnostics.source ?? 'simulation_trade_ledger')}; pricing model: {String(tradeMetrics.pricingModel ?? tradeDiagnostics.pricingModel ?? 'bar_close_exit_ledger')}.
                        </p>
                      </div>

                      <div>
                        <p className={styles.subtitle}>Recommendations</p>
                        <ul className={styles.simPlainList}>
                          {report.recommendations.map((item, index) => (
                            <li key={index}>
                              <strong>{String(item.scope ?? 'simulation')}</strong>: {String(item.change ?? item.reason ?? '')}
                              {item.reason ? <span> ({String(item.reason)})</span> : null}
                            </li>
                          ))}
                        </ul>
                      </div>

                      <div>
                        <p className={styles.subtitle}>LLM Evaluation</p>
                        {aiEvaluation ? (
                          <div className={styles.aiEvalGrid}>
                            <div className={styles.metric}><span className={styles.metricLabel}>Recommendation</span><div className={styles.metricValue}>{aiRecommendation}</div></div>
                            <div className={styles.metric}><span className={styles.metricLabel}>Confidence</span><div className={styles.metricValue}>{aiEvaluation.confidenceScore == null ? 'n/a' : formatDecimal(aiEvaluation.confidenceScore, 2)}</div></div>
                            <div className={styles.metric}><span className={styles.metricLabel}>LLM Log</span><div className={styles.metricValue}>{aiEvaluation.llmLogId ?? 'n/a'}</div></div>
                            <div className={styles.metric}><span className={styles.metricLabel}>Updated</span><div className={styles.metricValue}>{formatTime(aiEvaluation.updatedAt)}</div></div>
                            {aiSummary ? <p className={styles.aiEvalSummary}>{aiSummary}</p> : null}
                            {aiEvaluation.error ? <div className={styles.errorText}>{aiEvaluation.error}</div> : null}
                            {aiStrengths.length ? (
                              <div><div className={styles.aiEvalSectionTitle}>Strengths</div><ul className={styles.aiEvalList}>{aiStrengths.map((item, index) => <li key={index}>{item}</li>)}</ul></div>
                            ) : null}
                            {aiWeaknesses.length ? (
                              <div><div className={styles.aiEvalSectionTitle}>Weaknesses</div><ul className={styles.aiEvalList}>{aiWeaknesses.map((item, index) => <li key={index}>{item}</li>)}</ul></div>
                            ) : null}
                            {aiRiskWarnings.length ? (
                              <div><div className={styles.aiEvalSectionTitle}>Risk Warnings</div><ul className={styles.aiEvalList}>{aiRiskWarnings.map((item, index) => <li key={index}>{item}</li>)}</ul></div>
                            ) : null}
                            {aiNextActions.length ? (
                              <div><div className={styles.aiEvalSectionTitle}>Next Actions</div><ul className={styles.aiEvalList}>{aiNextActions.map((item, index) => <li key={index}>{item}</li>)}</ul></div>
                            ) : null}
                          </div>
                        ) : (
                          <div className={styles.empty}>{aiEvaluationActive ? 'Loading AI evaluation...' : 'No AI evaluation generated yet.'}</div>
                        )}
                      </div>
                    </div>

                    <div className={styles.reportActionColumn}>
                      <div>
                        <div className={styles.headerActions}>
                          <p className={styles.subtitle}>Suggested Comparable Sweep</p>
                          <button
                            className={styles.secondaryButton}
                            type="button"
                            disabled={suggestedSweepSubmitting || selectedRun.status !== 'completed' || !suggestedSweepAvailable}
                            onClick={() => void handleSuggestedSweepRerun()}
                          >
                            {suggestedSweepSubmitting ? 'Starting...' : 'Run Suggested Sweep'} <CreditCostMark estimateKey="simulation_run" estimates={studioCloudConfig?.creditEstimates} />
                          </button>
                        </div>
                        {suggestedSweepCandidates.length ? (
                          <>
                            <p className={styles.aiEvalSummary}>
                              Creates a new simulation from this run's symbol, timeframe, date window, templates, and execution settings, replacing only parameterSweep.candidates.
                            </p>
                            <ul className={styles.simPlainList}>
                              {suggestedSweepCandidates.slice(0, 5).map((candidate, index) => (
                                <li key={String(candidate.id ?? index)}>
                                  <strong>{String(candidate.id ?? `candidate_${index + 1}`)}</strong>: {String(candidate.description ?? candidate.rationale ?? '')}
                                </li>
                              ))}
                              {suggestedSweepCandidates.length > 5 ? <li>{suggestedSweepCandidates.length - 5} more candidate(s) will be included.</li> : null}
                            </ul>
                            <div className={styles.aiEvalSectionTitle}>Custom parameter preview</div>
                            <pre className={styles.simCodeBlock}>{formatJsonPreview(suggestedSweepPatch)}</pre>
                          </>
                        ) : suggestedSweepStopSummary ? (
                          <div className={styles.empty}>{suggestedSweepStopSummary}</div>
                        ) : (
                          <div className={styles.empty}>No further suggested sweep candidates are available for this run.</div>
                        )}
                      </div>

                      <div>
                        <div className={styles.headerActions}>
                          <p className={styles.subtitle}>MC Stress</p>
                        </div>
                        {mcLoading ? (
                          <div className={styles.empty}>Loading MC stress report...</div>
                        ) : latestMc ? (
                          <>
                            <div className={styles.metricGrid}>
                              <div className={styles.metric}><span className={styles.metricLabel}>Status</span><div className={styles.metricValue}>{latestMc.status}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Verdict</span><div className={styles.metricValue}>{latestMc.verdict ?? String(mcReport?.verdict ?? '-')}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Score</span><div className={styles.metricValue}>{latestMc.reliabilityScore == null ? '-' : formatRatio(latestMc.reliabilityScore)}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Orders</span><div className={styles.metricValue}>{formatDecimal(mcCompareMetrics.orderEventCount, 0)}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Worst fill</span><div className={styles.metricValue}>{mcWorstScenario.fillProbability == null ? '-' : formatRatio(mcWorstScenario.fillProbability)}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Worst slip</span><div className={styles.metricValue}>{mcWorstScenario.expectedSlippage == null ? '-' : formatDecimal(mcWorstScenario.expectedSlippage)}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Commission</span><div className={styles.metricValue}>{mcWorstScenario.commissionMultiplier == null ? '-' : `${formatDecimal(mcWorstScenario.commissionMultiplier, 1)}x`}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Risk block</span><div className={styles.metricValue}>{mcEventMetrics.riskBlockRate == null ? '-' : formatRatio(mcEventMetrics.riskBlockRate)}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Order reject</span><div className={styles.metricValue}>{mcEventMetrics.orderRejectRate == null ? '-' : formatRatio(mcEventMetrics.orderRejectRate)}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Execution</span><div className={styles.metricValue}>{String(mcExecutionStress.status ?? mcCompareMetrics.executionFragility ?? '-')}</div></div>
                              <div className={styles.metric}><span className={styles.metricLabel}>Parameter</span><div className={styles.metricValue}>{String(mcParameterFragility.status ?? '-')}</div></div>
                            </div>
                            {asArray(mcRiskRuleStress.candidates).length ? (
                              <ul className={styles.simPlainList}>
                                {asArray(mcRiskRuleStress.candidates).map((item, index) => {
                                  const candidate = asRecord(item);
                                  return <li key={index}><strong>{String(candidate.rule ?? 'riskRule')}</strong>: {String(candidate.value ?? '-')} ({String(candidate.basis ?? 'simulation stress candidate')})</li>;
                                })}
                              </ul>
                            ) : null}
                            {Object.keys(mcRiskByRule).length || Object.keys(mcRiskBySource).length ? (
                              <ul className={styles.simPlainList}>
                                {Object.entries(mcRiskByRule).slice(0, 4).map(([rule, count]) => (
                                  <li key={`risk-rule-${rule}`}><strong>Risk rule</strong>: {rule} blocked/degraded {String(count)} event(s)</li>
                                ))}
                                {Object.entries(mcRiskBySource).slice(0, 4).map(([source, count]) => (
                                  <li key={`risk-source-${source}`}><strong>Risk source</strong>: {source} blocked/degraded {String(count)} event(s)</li>
                                ))}
                              </ul>
                            ) : null}
                          </>
                        ) : (
                          <div className={styles.empty}>No MC stress run has been created for this simulation.</div>
                        )}
                      </div>

                      <div>
                        <p className={styles.subtitle}>Strategy Draft Patch</p>
                        {recommendationPatch ? (
                          <>
                            <div className={styles.metricGrid}>
                              <div className={styles.metric}>
                                <span className={styles.metricLabel}>Applicable</span>
                                <div className={styles.metricValue}>{recommendationPatch.applicable ? 'yes' : 'no'}</div>
                              </div>
                              <div className={styles.metric}>
                                <span className={styles.metricLabel}>Operations</span>
                                <div className={styles.metricValue}>{recommendationPatch.operations.length}</div>
                              </div>
                            </div>
                            <p className={styles.aiEvalSummary}>{recommendationPatch.summary || recommendationPatch.reason}</p>
                            <div className={styles.aiEvalSectionTitle}>{recommendationPatch.applicable ? 'Patch preview' : 'Decision evidence'}</div>
                            {recommendationPatch.applicable ? (
                              <pre className={styles.simCodeBlock}>{formatJsonPreview({
                                operations: recommendationPatch.operations,
                                patch: recommendationPatch.patch
                              })}</pre>
                            ) : (
                              <>
                                <p className={styles.fieldHint}>
                                  No strategy draft patch is available because the verified candidate did not improve the configured/backtest reference enough to be safely applied.
                                  The object below is evidence for the decision, not an applicable patch.
                                </p>
                                <pre className={styles.simCodeBlock}>{formatJsonPreview({
                                  candidateEvidence: recommendationPatch.candidate,
                                  reason: recommendationPatch.reason,
                                  summary: recommendationPatch.summary
                                })}</pre>
                              </>
                            )}
                            <button
                              className={styles.secondaryButton}
                              type="button"
                              disabled={!onApplyRecommendationPatch || !recommendationPatch.applicable || applyingRecommendationPatch}
                              onClick={() => void applyRecommendationPatch()}
                            >
                              {applyingRecommendationPatch ? 'Applying...' : recommendationPatch.applicable ? 'Apply to Strategy Draft' : 'No verified patch to apply'}
                            </button>
                          </>
                        ) : (
                          <div className={styles.empty}>Strategy patch is not ready.</div>
                        )}
                      </div>
                    </div>

                    <div className={styles.formWide}>
                      <p className={styles.subtitle}>Candidate Comparison</p>
                      {candidateComparisons.length ? (
                        <div className={styles.tableWrap}>
                          <table className={styles.table}>
                            <thead>
                              <tr>
                                <th>Candidate</th>
                                <th>Signals/day</th>
                                <th>Orders/day</th>
                                <th>Signals</th>
                                <th>Risk allow/block</th>
                                <th>Orders</th>
                                <th>Order Δ</th>
                                <th>Flip Δ</th>
                                <th>Assessment</th>
                              </tr>
                            </thead>
                            <tbody>
                              {candidateComparisons.map((candidate, index) => {
                                const candidateSignals = asNumber(candidate.signalCount);
                                const signalRatio = baselineSignalCount > 0 ? candidateSignals / baselineSignalCount : 0;
                                const assessment = String(candidate.assessment ?? (
                                  candidateSignals <= 1
                                    ? 'Degenerate sample; not comparable'
                                    : signalRatio < 0.25
                                      ? 'Over-tightened; weak comparison'
                                      : 'Comparable replay sample'
                                ));
                                return (
                                  <tr key={String(candidate.experimentId ?? index)}>
                                    <td>{String(candidate.label ?? candidate.experimentId ?? '-')}</td>
                                    <td>{formatDecimal(candidate.avgSignalsPerDay, 4)}</td>
                                    <td>{formatDecimal(candidate.avgOrdersPerDay, 4)}</td>
                                    <td>{formatDecimal(candidate.signalCount, 0)}</td>
                                    <td>{formatDecimal(candidate.riskAllowed, 0)} / {formatDecimal(candidate.riskBlocked, 0)}</td>
                                    <td>{formatDecimal(candidate.orderEvents, 0)}</td>
                                    <td>{formatDecimal(candidate.orderEventsDelta, 0)}</td>
                                    <td>{formatDecimal(candidate.trendFlipRateDelta, 4)}</td>
                                    <td>{assessment}</td>
                                  </tr>
                                );
                              })}
                            </tbody>
                          </table>
                        </div>
                      ) : (
                        <div className={styles.empty}>No parameter candidates were evaluated for this run.</div>
                      )}
                    </div>
                  </div>
                );
              })() : (
                <div className={styles.empty}>Report is not ready.</div>
              )}
            </section>

            <section className={styles.card}>
              <h3 className={styles.cardTitle}>Logs</h3>
              <ul className={styles.logs}>
                {logs.map((log) => {
                  const contextText = compactLogContext(log.context);
                  return (
                    <li key={log.logId}>
                      <span>{formatTime(log.timestamp)}</span>
                      <strong>{log.level}</strong>
                      <span>
                        <span>{log.message}</span>
                        {contextText ? <small>{contextText}</small> : null}
                      </span>
                    </li>
                  );
                })}
              </ul>
            </section>
          </>
        ) : null}
      </main>

      {modalOpen ? (
        <div className={styles.modalBackdrop} onClick={modalDismiss.handleBackdropClick}>
          <div className={styles.modal} role="dialog" aria-modal="true">
            <div className={styles.cardHeader}>
              <div>
                <h2 className={styles.cardTitle}>Create Simulation</h2>
                <p className={styles.subtitle}>Runs automated StrategySpec simulation stages.</p>
              </div>
              <button className={styles.secondaryButton} type="button" onClick={() => setModalOpen(false)}>Close</button>
            </div>
            <div className={styles.infoPanel}>
              <strong>Available run data</strong>
              <span>
                Assets: {(studioCloudConfig?.runConstraints.allowedAssets ?? []).join(', ') || 'not configured'}.
                Limit {studioCloudConfig?.runConstraints.assetLimit ?? 20}. Timeframes: {(studioCloudConfig?.runConstraints.allowedTimeframes ?? []).join(', ') || 'not configured'}.
                Dates: {studioCloudConfig?.runConstraints.dateRange?.start ?? '-'} to {studioCloudConfig?.runConstraints.dateRange?.end ?? '-'}.
              </span>
            </div>
            <div className={styles.formGrid}>
              <label title="The strategy selected in Strategy Designer. Simulation runs against its internal id, while the name is shown for review.">
                Strategy
                <input
                  value={initialWorkflowName ? workflowDisplayName : form.workflowId}
                  onChange={(event) => setForm((current) => ({ ...current, workflowId: event.target.value }))}
                  disabled={Boolean(initialWorkflowName)}
                />
                {initialWorkflowName ? <span className={styles.fieldHint}>ID: {form.workflowId}</span> : null}
              </label>
              <label title="Select the strategy version used for this simulation run.">
                Strategy Version
                <select
                  value={form.workflowVersion}
                  disabled={!form.workflowId || workflowVersions.length === 0}
                  onChange={(event) => setForm((current) => ({ ...current, workflowVersion: event.target.value }))}
                >
                  {workflowVersions.length === 0 ? (
                    <option value="">No versions</option>
                  ) : null}
                  {workflowVersions.map((version) => (
                    <option key={`${version.workflowId}-${version.version}`} value={String(version.version)}>
                      V{version.version}
                      {version.isActiveVersion ? ' - Active' : ''}
                      {version.isLatestVersion && !version.isActiveVersion ? ' - Latest' : ''}
                    </option>
                  ))}
                </select>
              </label>
              <div className={styles.formWide} title="Select one or more templates. Selected templates are coverage sections inside one consolidated simulation task.">
                <div className={styles.scenarioTitle}>Templates</div>
                <div className={styles.checkboxGrid}>
                  {Object.entries(TEMPLATE_DETAILS).map(([value, detail]) => (
                    <label key={value} className={styles.checkboxLabel} title={detail.tooltip}>
                      <input
                        type="checkbox"
                        checked={form.templateIds.includes(value)}
                        onChange={(event) => setForm((current) => {
                          const next = event.target.checked
                            ? [...current.templateIds, value]
                            : current.templateIds.filter((item) => item !== value);
                          return { ...current, templateIds: Array.from(new Set(next)) };
                        })}
                      />
                      <span>{detail.label}</span>
                    </label>
                  ))}
                </div>
                <span className={styles.fieldHint}>{selectedTemplateStages || 'Select at least one template.'}</span>
              </div>
              <div className={styles.formWide} title="Select which simulation phases are executed for each selected template. All phases are selected by default so a task covers baseline, runtime execution, and deep replay/sweep in one run.">
                <div className={styles.scenarioTitle}>Simulation phases</div>
                <div className={styles.checkboxGrid}>
                  {Object.entries(SIMULATION_PHASES).map(([value, detail]) => (
                    <label key={value} className={styles.checkboxLabel} title={detail.tooltip}>
                      <input
                        type="checkbox"
                        checked={form.phaseIds.includes(value)}
                        onChange={(event) => setForm((current) => {
                          const next = event.target.checked
                            ? [...current.phaseIds, value]
                            : current.phaseIds.filter((item) => item !== value);
                          return { ...current, phaseIds: Array.from(new Set(next)) };
                        })}
                      />
                      <span>{detail.label}</span>
                    </label>
                  ))}
                </div>
                <span className={styles.fieldHint}>Phase 3 executes historical_signal_replay and parameter_sweep; it is selected by default.</span>
              </div>
              <label title="Controls the Simulation Spec source. Strategy current settings uses the selected strategy's Simulation Spec; template defaults ignores Strategy Simulation Spec and uses the selected template's default stage/runtime assumptions.">
                Simulation Spec
                <select value={form.simulationSpecMode} onChange={(event) => setForm((current) => ({ ...current, simulationSpecMode: event.target.value }))}>
                  <option value="workflow_current">Use strategy current Simulation Spec</option>
                  <option value="template_defaults">Use template defaults</option>
                </select>
                <span className={styles.fieldHint}>
                  {form.simulationSpecMode === 'workflow_current'
                    ? 'Uses the strategy current simulationSpec; template selects the automated stages.'
                    : 'Ignores strategy simulationSpec and runs with template defaults.'}
                </span>
              </label>
              <label title="Controls the direction used by automatic candidates, suggested sweeps, recommendations, and strategy patch selection.">
                Optimization objective
                <select value={form.optimizationObjective} onChange={(event) => setForm((current) => ({ ...current, optimizationObjective: event.target.value }))}>
                  {Object.entries(OPTIMIZATION_OBJECTIVES).map(([value, detail]) => (
                    <option key={value} value={value}>{detail.label}</option>
                  ))}
                </select>
                <span className={styles.fieldHint}>{selectedOptimizationObjective.description}</span>
              </label>
              <label title="Required only when the optimization objective is to increase or decrease trade count.">
                Target signals/day{requiresTargetSignalsPerDay ? ' *' : ' (optional)'}
                <input
                  type="number"
                  min="0.01"
                  step="0.01"
                  required={requiresTargetSignalsPerDay}
                  value={form.targetSignalsPerDay}
                  onChange={(event) => setForm((current) => ({ ...current, targetSignalsPerDay: event.target.value }))}
                  placeholder="e.g. 3"
                />
                <span className={styles.fieldHint}>
                  {requiresTargetSignalsPerDay
                    ? 'Required. Set the intended daily signal activity for this strategy and symbol window.'
                    : 'Optional. Only set this when you want a fixed signal-activity reference.'}
                </span>
              </label>
              <div className={styles.formWide} title="Runs Monte Carlo execution/risk/parameter stress inline before the simulation completes, while runtime event details are still available.">
                <label className={styles.checkboxLabel}>
                  <input
                    type="checkbox"
                    checked={form.monteCarloStressEnabled}
                    onChange={(event) => setForm((current) => ({ ...current, monteCarloStressEnabled: event.target.checked }))}
                  />
                  <span>Run Monte Carlo stress after simulation</span>
                </label>
                <span className={styles.fieldHint}>
                  Enabled by default. Simulation MC cannot be created later from the completed run because it uses in-memory runtime details.
                </span>
              </div>
              <label title="Controls how parameter candidates are selected for Phase 3. Auto lets the backend generate safe strategy-specific candidates; Custom JSON sends exactly the candidate list below; Disabled skips parameter sweep even if Phase 3 is selected.">
                Parameter candidates
                <select value={form.parameterSweepMode} onChange={(event) => setForm((current) => ({ ...current, parameterSweepMode: event.target.value }))}>
                  <option value="auto">Auto generated</option>
                  <option value="guided">Guided builder</option>
                  <option value="custom">Custom JSON</option>
                  <option value="disabled">Disabled</option>
                </select>
                <span className={styles.fieldHint}>
                  {form.parameterSweepMode === 'custom'
                    ? 'Sends the JSON candidates below. Each candidate can patch strategy node config or runtimeSpecs.'
                    : form.parameterSweepMode === 'guided'
                      ? 'Generates explicit Risk / EE / Order runtimeSpec candidates from the fields below.'
                    : form.parameterSweepMode === 'disabled'
                      ? 'Skips parameter_sweep and candidate comparison.'
                      : 'Backend runs baseline first, then generates candidates toward the selected objective and target signals/day before comparing them.'}
                </span>
              </label>
              {form.parameterSweepMode === 'guided' ? (
                <div className={styles.formWide} title="Guided candidates are converted to runtimeSpecOverrides and evaluated by the backend replay engine. Empty or invalid values are ignored.">
                  <div className={styles.scenarioTitle}>Guided Risk / EE / Order candidates</div>
                  <div className={styles.checkboxGrid}>
                    <label>
                      Risk daily trade limit
                      <input
                        type="number"
                        min="1"
                        step="1"
                        value={form.guidedRiskDailyLimit}
                        onChange={(event) => setForm((current) => ({ ...current, guidedRiskDailyLimit: event.target.value }))}
                      />
                    </label>
                    <label>
                      Entry max distance points
                      <input
                        type="number"
                        min="0"
                        step="0.25"
                        value={form.guidedEntryMaxDistance}
                        onChange={(event) => setForm((current) => ({ ...current, guidedEntryMaxDistance: event.target.value }))}
                      />
                    </label>
                    <label>
                      Order max slippage ticks
                      <input
                        type="number"
                        min="0"
                        step="0.25"
                        value={form.guidedOrderMaxSlippage}
                        onChange={(event) => setForm((current) => ({ ...current, guidedOrderMaxSlippage: event.target.value }))}
                      />
                    </label>
                    <label>
                      EE hard stop points
                      <input
                        type="number"
                        min="0"
                        step="0.25"
                        value={form.guidedEeHardStop}
                        onChange={(event) => setForm((current) => ({ ...current, guidedEeHardStop: event.target.value }))}
                      />
                    </label>
                  </div>
                  <span className={styles.fieldHint}>
                    Creates separate candidates for Risk daily limit, Risk entry location, Order slippage guard, and EE hard stop, then compares them against the baseline.
                  </span>
                </div>
              ) : null}
              {form.parameterSweepMode === 'custom' ? (
                <label className={styles.formWide} title="Custom candidates array. Each item should include id, description, and nodeOverrides or runtimeSpecOverrides.">
                  Custom candidates JSON
                  <textarea
                    rows={10}
                    value={form.customCandidatesJson}
                    onChange={(event) => setForm((current) => ({ ...current, customCandidatesJson: event.target.value }))}
                    spellCheck={false}
                  />
                  <span className={styles.fieldHint}>
                    This must be a JSON array. Candidates may include nodeOverrides and runtimeSpecOverrides for riskSpec, eeSpec, or orderSpec.
                  </span>
                </label>
              ) : null}
              <label>Symbols<input value={form.symbols} onChange={(event) => setForm((current) => ({ ...current, symbols: event.target.value }))} /></label>
              <label>Primary timeframe<input value={form.timeframe} onChange={(event) => setForm((current) => ({ ...current, timeframe: event.target.value }))} /></label>
              <label>Timeframes<input value={form.timeframes} onChange={(event) => setForm((current) => ({ ...current, timeframes: event.target.value }))} /></label>
              <label>Start<input type="date" value={form.startDate} onChange={(event) => setForm((current) => ({ ...current, startDate: event.target.value }))} /></label>
              <label>End<input type="date" value={form.endDate} onChange={(event) => setForm((current) => ({ ...current, endDate: event.target.value }))} /></label>
              <label>Initial cash<input value={form.initialCash} onChange={(event) => setForm((current) => ({ ...current, initialCash: event.target.value }))} /></label>
              <label>Quantity<input value={form.defaultQuantity} onChange={(event) => setForm((current) => ({ ...current, defaultQuantity: event.target.value }))} /></label>
              <label title="Commission model used by the execution simulation. IBKR Default matches the Backtest commission model and applies futures/stock defaults by instrument.">
                Commission
                <select value={form.commissionModel} onChange={(event) => setForm((current) => ({ ...current, commissionModel: event.target.value }))}>
                  <option value="IBKR_DEFAULT">IBKR Default</option>
                  <option value="none">None</option>
                </select>
              </label>
              <label>Slippage ticks<input value={form.slippageTicks} onChange={(event) => setForm((current) => ({ ...current, slippageTicks: event.target.value }))} /></label>
            </div>
            <section className={styles.simPlanNote}>
              <div className={styles.simPlanHeader}>
                <h3>Simulation run plan</h3>
                <button
                  className={styles.ghostButton}
                  type="button"
                  aria-expanded={simulationPlanExpanded}
                  onClick={() => setSimulationPlanExpanded((current) => !current)}
                >
                  {simulationPlanExpanded ? 'Hide details' : 'Show details'}
                </button>
              </div>
              {simulationPlanExpanded ? (
                <ul>
                  {simulationPlanDescription.map((item, index) => (
                    <li key={index}>{item}</li>
                  ))}
                </ul>
              ) : null}
            </section>
            <div className={styles.headerActions}>
              <button className={styles.secondaryButton} type="button" onClick={() => setModalOpen(false)}>Cancel</button>
              <button className={styles.primaryButton} type="button" onClick={() => void submit()} disabled={submitting}>
                {submitting ? 'Creating...' : 'Run Simulation'} <CreditCostMark estimateKey="simulation_run" estimates={studioCloudConfig?.creditEstimates} />
              </button>
            </div>
          </div>
        </div>
      ) : null}
      <GuidedIntro
        open={createSimulationGuide.open}
        title="Create simulation task"
        onClose={createSimulationGuide.close}
        steps={[
          {
            title: 'Assets',
            body: <p>You can choose from the Cloud Admin maintained asset list. The current list is limited to {studioCloudConfig?.runConstraints.assetLimit ?? 20} assets.</p>
          },
          {
            title: 'Date range',
            body: <p>The supported date window should follow the cached historical data range and be refreshed daily by watchdog.</p>
          },
          {
            title: 'Timeframes',
            body: <p>Supported timeframes come from cached data availability. Use the configured values shown in this dialog.</p>
          }
        ]}
      />

      {manualEvaluationOpen ? (
        <div className={styles.modalBackdrop} onClick={manualEvaluationDismiss.handleBackdropClick}>
          <div className={styles.modal} role="dialog" aria-modal="true">
            <div className={styles.cardHeader}>
              <div>
                <h2 className={styles.cardTitle}>Manual AI Evaluation</h2>
                <p className={styles.subtitle}>Paste a structured evaluation JSON to attach it to the current simulation report.</p>
              </div>
              <button className={styles.secondaryButton} type="button" onClick={() => setManualEvaluationOpen(false)}>Close</button>
            </div>
            <label className={styles.manualEvaluationField}>
              Evaluation JSON
              <textarea
                rows={16}
                value={manualEvaluationText}
                onChange={(event) => setManualEvaluationText(event.target.value)}
                spellCheck={false}
              />
              <span className={styles.fieldHint}>
                Required: recommendation. Optional: summary, verdict, confidenceScore from 0 to 1, strengths, weaknesses, riskWarnings, nextActions.
              </span>
            </label>
            {manualEvaluationError ? <div className={styles.errorText}>{manualEvaluationError}</div> : null}
            <div className={styles.headerActions}>
              <button className={styles.secondaryButton} type="button" onClick={() => setManualEvaluationOpen(false)}>Cancel</button>
              <button className={styles.primaryButton} type="button" onClick={() => void saveManualEvaluation()} disabled={manualEvaluationSaving}>
                {manualEvaluationSaving ? 'Saving...' : 'Save manual evaluation'}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
