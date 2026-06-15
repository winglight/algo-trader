import { useEffect, useMemo, useRef, useState } from 'react';
import clsx from 'clsx';
import {
  buildSimulationStreamUrl,
  cancelSimulationRun,
  createMonteCarloAnalysis,
  createSimulationRun,
  deleteSimulationRuns,
  fetchMonteCarloAnalyses,
  fetchMonteCarloReport,
  fetchSimulationAiEvaluation,
  fetchSimulationLogs,
  fetchSimulationRecommendationPatch,
  fetchSimulationReportSummary,
  fetchSimulationRuns,
  fetchSimulationStages,
  fetchSimulationSuggestedSweep,
  generateSimulationAiEvaluation,
  saveManualSimulationAiEvaluation,
  type StudioMonteCarloAnalysisSummary,
  type StudioSimulationAiEvaluation,
  type StudioSimulationRecommendationPatch,
  type StudioSimulationSuggestedSweep,
  rerunSimulationRun,
  rerunSimulationWithSuggestedSweep,
  type StudioSimulationLogEntry,
  type StudioSimulationReport,
  type StudioSimulationRunSummary,
  type StudioSimulationStageResult
} from '../services/studioApi';
import { useAppDispatch } from '../store/hooks';
import { addToast } from '../store/toastSlice';
import { useTopModalDismiss } from '../utils/modalDismiss';
import styles from './StudioBacktestsPage.module.css';

interface StudioSimulationsPageProps {
  embedded?: boolean;
  initialWorkflowId?: string | null;
  initialWorkflowName?: string | null;
  initialWorkflowVersion?: number | null;
  autoOpenCreateKey?: number;
  onAutoOpenCreateHandled?: (key: number) => void;
  onApplyRecommendationPatch?: (patch: StudioSimulationRecommendationPatch) => Promise<void> | void;
}

type SimulationStreamPayload = {
  run?: StudioSimulationRunSummary;
  recentLogs?: StudioSimulationLogEntry[];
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

const asArray = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);

const formatJsonPreview = (value: unknown) => JSON.stringify(value ?? {}, null, 2);

const containsAnyText = (value: string, patterns: RegExp[]) => patterns.some((pattern) => pattern.test(value));

const VERDICT_LABELS: Record<string, string> = {
  ready: 'Ready for paper deployment',
  watch: 'Needs monitoring',
  not_ready: 'Not ready for deployment'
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
    '目标是判断当前 StrategySpec 是否具备 paper/live 前的部署条件，并定位问题主要来自 signal、Risk、Exit Engine 还是 Order Spec。',
  signal_diagnostics:
    '目标是诊断趋势判断稳定性和信号频率，重点检查 raw signals、spacing、多周期一致性和参数敏感性。',
  execution_readiness:
    '目标是验证执行层是否可靠，重点检查 Exit Engine、Order Spec、成交假设、滑点压力和订单类型选择。'
};

const TEMPLATE_CONCLUSIONS: Record<string, string> = {
  deployment_readiness:
    '报告会给出 ready / watch / not_ready 结论、各阶段差异、部署风险，以及是否需要调整 Risk、EE、Order 或策略参数。',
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

export default function StudioSimulationsPage({
  embedded = false,
  initialWorkflowId,
  initialWorkflowName,
  initialWorkflowVersion,
  autoOpenCreateKey = 0,
  onAutoOpenCreateHandled,
  onApplyRecommendationPatch
}: StudioSimulationsPageProps) {
  const dispatch = useAppDispatch();
  const [runs, setRuns] = useState<StudioSimulationRunSummary[]>([]);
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
  const [mcSubmitting, setMcSubmitting] = useState(false);
  const [manualEvaluationError, setManualEvaluationError] = useState<string | null>(null);
  const [applyingRecommendationPatch, setApplyingRecommendationPatch] = useState(false);
  const [suggestedSweepSubmitting, setSuggestedSweepSubmitting] = useState(false);
  const [detailExpanded, setDetailExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const selectedRunIdRef = useRef<string | null>(null);
  const detailRequestRef = useRef(0);
  const modalDismiss = useTopModalDismiss(modalOpen, () => setModalOpen(false));
  const manualEvaluationDismiss = useTopModalDismiss(manualEvaluationOpen, () => setManualEvaluationOpen(false));
  const [form, setForm] = useState({
    workflowId: initialWorkflowId ?? '',
    workflowVersion: initialWorkflowVersion == null ? '' : String(initialWorkflowVersion),
    symbols: 'MNQ',
    timeframe: '5m',
    timeframes: '5m, 1h, 1d',
    startDate: daysAgoDate(60),
    endDate: todayDate(),
    templateIds: ['deployment_readiness', 'signal_diagnostics', 'execution_readiness'],
    phaseIds: ['phase1', 'phase2', 'phase3'],
    simulationSpecMode: 'workflow_current',
    parameterSweepMode: 'auto',
    customCandidatesJson: DEFAULT_CUSTOM_CANDIDATES_JSON,
    guidedRiskDailyLimit: '3',
    guidedEntryMaxDistance: '8',
    guidedOrderMaxSlippage: '1',
    guidedEeHardStop: '8',
    initialCash: '100000',
    defaultQuantity: '1',
    commissionModel: 'IBKR_DEFAULT',
    slippageTicks: '0, 1, 2'
  });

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
    ? '使用 workflow 当前 Simulation Spec；Template 负责选择自动化仿真阶段。'
    : '忽略 workflow 当前 Simulation Spec，使用所选 Template 的默认仿真配置。';
  const parameterSweepText = !form.phaseIds.includes('phase3') || form.parameterSweepMode === 'disabled'
    ? '不会运行参数候选对比。'
    : form.parameterSweepMode === 'guided'
      ? '会使用弹窗里的 Guided candidate builder 生成 Risk/EE/Order runtimeSpec 候选并真实回放对比。'
    : form.parameterSweepMode === 'custom'
      ? '会使用下方 Custom candidates JSON 中的候选参数进行真实回放对比。'
      : '如果没有手工指定 candidates，后端会为支持的策略生成保守系统候选并真实回放对比。';
  const simulationPlanDescription = [
    `本次会对 ${workflowDisplayName || 'selected workflow'} ${workflowVersionLabel} 在 ${form.startDate} 至 ${form.endDate} 的 ${form.symbols || '-'} / ${form.timeframes || form.timeframe} 数据窗口上运行 ${selectedTemplateLabels} 模板。`,
    `只会创建一个综合 Simulation 任务；后端会在同一个 run 内部展开 baseline、所选模板覆盖范围和参数候选，并最终生成一个综合报告。`,
    `任务阶段：${selectedPhaseLabels || 'no phases selected'}。默认覆盖 Phase 1 baseline、Phase 2 runtime execution、Phase 3 deep historical replay + parameter sweep。`,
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
      const response = await fetchSimulationRuns();
      setRuns(response.items);
      setSelectedRunId((current) => current ?? response.items[0]?.runId ?? null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load simulations');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadRuns();
  }, []);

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
    if (autoOpenCreateKey > 0) {
      setModalOpen(true);
      onAutoOpenCreateHandled?.(autoOpenCreateKey);
    }
  }, [autoOpenCreateKey, onAutoOpenCreateHandled]);

  useEffect(() => {
    const requestId = detailRequestRef.current + 1;
    detailRequestRef.current = requestId;
    if (!selectedRunId) {
      setLogs([]);
      setStages([]);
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
    if (!selectedRunId || !selectedRun || !['queued', 'running'].includes(selectedRun.status)) {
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
      }
      if (payload.recentLogs) {
        setLogs(payload.recentLogs);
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
  }, [selectedRunId, selectedRun?.status]);

  const submit = async () => {
    const workflowId = form.workflowId.trim();
    if (!workflowId) {
      setError('Workflow is required.');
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
        template: {
          templateId: form.templateIds.length > 1 ? 'all_templates' : form.templateIds[0],
          templateIds: form.templateIds,
          stages: Array.from(new Set(form.templateIds.flatMap((templateId) => buildSimulationStages(templateId, form.phaseIds)))),
          useCurrentSimulationSpec: form.simulationSpecMode === 'workflow_current',
          parameterSweep: {
            enabled: parameterSweepEnabled,
            mode: form.parameterSweepMode,
            candidates: ['custom', 'guided'].includes(form.parameterSweepMode) ? customCandidates : []
          }
        },
        execution: {
          initialCash: Number(form.initialCash || 0),
          defaultQuantity: Number(form.defaultQuantity || 1),
          commissionModel: form.commissionModel,
          fillModel: 'next_bar_open',
          slippageTicks: form.slippageTicks.split(',').map((item) => Number(item.trim())).filter((item) => Number.isFinite(item))
        }
      };
      const response = await createSimulationRun(payload);
      setRuns((current) => [
        response.run,
        ...current.filter((item) => item.runId !== response.run.runId)
      ]);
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
    const response = await rerunSimulationRun(selectedRunId);
    setRuns((current) => [response.run, ...current]);
    setSelectedRunId(response.run.runId);
  };

  const handleSuggestedSweepRerun = async () => {
    if (!selectedRunId || selectedRun?.status !== 'completed') return;
    setSuggestedSweepSubmitting(true);
    setError(null);
    try {
      const response = await rerunSimulationWithSuggestedSweep(selectedRunId);
      setRuns((current) => [response.run, ...current.filter((item) => item.runId !== response.run.runId)]);
      setSelectedRunId(response.run.runId);
      dispatch(addToast({ message: `Started suggested sweep ${response.run.runId}.`, variant: 'success', duration: 3000 }));
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to start suggested sweep';
      setError(message);
      dispatch(addToast({ message, variant: 'error', duration: 3000 }));
    } finally {
      setSuggestedSweepSubmitting(false);
    }
  };

  const runAiEvaluation = async () => {
    if (!selectedRunId || selectedRun?.status !== 'completed') return;
    setAiEvaluating(true);
    setError(null);
    try {
      const response = await generateSimulationAiEvaluation(selectedRunId, {
        templateId: 'strategy-simulation-evaluation-default',
        includeEvents: 40
      });
      setAiEvaluation(response.evaluation);
      if (!response.ok && response.error) {
        setError(response.error);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to generate AI evaluation');
    } finally {
      setAiEvaluating(false);
    }
  };

  const runMonteCarloStress = async () => {
    if (!selectedRunId || selectedRun?.status !== 'completed') return;
    setMcSubmitting(true);
    setError(null);
    try {
      const response = await createMonteCarloAnalysis({
        sourceType: 'studio_simulation',
        sourceRunId: selectedRunId,
        profile: 'execution_readiness',
        seed: 20260613,
        iterationCount: 1000,
        methods: ['execution_stress', 'risk_rule_stress', 'parameter_fragility'],
        stress: {
          slippageTicks: [0, 1, 2, 4],
          fillFailureRates: [0, 0.02, 0.05],
          latencySeconds: [0, 5, 30],
          commissionMultipliers: [1, 1.5, 2]
        }
      });
      setMcAnalyses((current) => [response.analysis, ...current.filter((item) => item.analysisId !== response.analysis.analysisId)]);
      setMcReport(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to start Monte Carlo stress analysis');
    } finally {
      setMcSubmitting(false);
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
        setError(patch.reason || 'No verified simulation recommendation can be applied to the workflow draft.');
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

  return (
    <div className={clsx(styles.page, embedded && styles.embeddedPage)}>
      <aside className={styles.sidebar}>
        <div className={styles.sidebarHeader}>
          <div className={styles.titleRow}>
            <div>
              <h1 className={styles.title}>Simulations</h1>
              <p className={styles.subtitle}>Strategy-level simulation runs backed by MariaDB.</p>
            </div>
            <button className={styles.primaryButton} type="button" onClick={() => setModalOpen(true)}>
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
            <span>Select all visible ({runs.length})</span>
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

      <main className={clsx(styles.content, detailExpanded && styles.simulationExpandedContent)}>
        {!selectedRun ? <div className={styles.empty}>Select a simulation run.</div> : null}
        {selectedRun ? (
          <>
            <section className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <h2 className={styles.cardTitle}>{selectedRun.strategyName}</h2>
                  <p className={styles.subtitle}>V{selectedRun.workflowVersion ?? '-'} · {selectedRun.runId} · {selectedRun.statusMessage ?? selectedRun.status}</p>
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
                  <button className={styles.secondaryButton} type="button" onClick={handleRerun}>Rerun</button>
                  {['queued', 'running'].includes(selectedRun.status) ? (
                    <button className={styles.dangerButton} type="button" onClick={handleCancel}>Cancel</button>
                  ) : null}
                </div>
              </div>
              <div className={styles.metricGrid}>
                <div><span className={styles.metricLabel}>Progress</span><strong>{formatPercent(selectedRun.progress)}</strong></div>
                <div><span className={styles.metricLabel}>Current Step</span><strong>{String(currentExperimentSummary.experimentId ?? selectedRun.status)}</strong></div>
                <div><span className={styles.metricLabel}>Experiment</span><strong>{currentExperimentSummary.experimentIndex && currentExperimentSummary.experimentTotal ? `${currentExperimentSummary.experimentIndex}/${currentExperimentSummary.experimentTotal}` : '-'}</strong></div>
                <div><span className={styles.metricLabel}>Step Elapsed</span><strong>{formatDuration(currentExperimentDiagnostics.elapsedSeconds)}</strong></div>
                <div><span className={styles.metricLabel}>Last Heartbeat</span><strong>{formatActivityTime(latestHeartbeatAt, isTerminalSimulationStatus(selectedRun.status))}</strong></div>
                <div><span className={styles.metricLabel}>Workflow Version</span><strong>V{selectedRun.workflowVersion ?? '-'}</strong></div>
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
              <h3 className={styles.cardTitle}>Stages</h3>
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
                    disabled={aiEvaluating || selectedRun.status !== 'completed'}
                    onClick={() => void runAiEvaluation()}
                  >
                    {aiEvaluating ? 'Analyzing...' : 'Analyze with LLM'}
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
                const storedConfidenceModel = asRecord(signalDiagnostics.confidenceModel);
                const targetPerDay = metrics.targetSignalsPerDay == null ? null : asNumber(metrics.targetSignalsPerDay);
                const avgSignalsPerDay = asNumber(metrics.avgSignalsPerDay);
                const signalPressure = targetPerDay && targetPerDay > 0 ? Math.max((avgSignalsPerDay / targetPerDay) - 1, 0) : 0;
                const directionPressure = String(metrics.directionSequencePolicy ?? '') === 'emits_on_direction_change_only'
                  ? 0
                  : asNumber(metrics.directionAlternationRate ?? metrics.trendFlipRate);
                const slippagePressure = Math.min(asNumber(orderDiagnostics.avgExpectedSlippage) / 10, 1);
                const fallbackPressure = signalPressure + directionPressure + slippagePressure;
                const confidenceModel = Object.keys(storedConfidenceModel).length ? storedConfidenceModel : {
                  meaning: 'confidence_in_verdict_not_deployment_probability',
                  formula: 'clamp(0.86 - readinessPressure * 0.16, 0.45, 0.92)',
                  readinessPressure: fallbackPressure,
                  rawConfidence: 0.86 - fallbackPressure * 0.16,
                  finalConfidence: report.confidenceScore,
                  components: [
                    {
                      key: 'signal_frequency_pressure',
                      value: signalPressure,
                      reason: targetPerDay && targetPerDay > 0 ? `avgSignalsPerDay ${formatDecimal(avgSignalsPerDay, 4)} versus reference ${formatDecimal(targetPerDay, 4)}` : 'no pacing reference configured'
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
                const aiInputSummary = asRecord(aiEvaluation?.inputSummary);
                const aiEventSample = asRecord(aiInputSummary.eventSample);
                const aiLocalAnalysis = asRecord(aiInputSummary.localAnalysis);
                const aiTradeAndExit = asRecord(aiLocalAnalysis.tradeAndExitPerformance);
                const aiTradeAvailability = asRecord(aiTradeAndExit.availability);
                const aiOrderExecutionExperiments = asArray(aiTradeAndExit.orderExecutionByExperiment);
                const aiExitEngineExperiments = asArray(aiTradeAndExit.exitEngineByExperiment);
                const aiExitEngineRules = asArray(aiTradeAndExit.exitEngineByRule);
                const aiPayload = asRecord(aiEvaluation?.evaluation);
                const aiSummary = String(aiPayload.summary ?? aiEvaluation?.summary ?? '');
                const aiStrengths = asArray(aiPayload.strengths ?? aiEvaluation?.strengths).map(String);
                const aiWeaknesses = asArray(aiPayload.weaknesses ?? aiEvaluation?.weaknesses).map(String);
                const aiRiskWarnings = asArray(aiPayload.riskWarnings ?? aiEvaluation?.riskWarnings).map(String);
                const aiNextActions = asArray(aiPayload.nextActions ?? aiEvaluation?.nextActions).map(String);
                const aiRecommendation = String(aiPayload.recommendation ?? aiPayload.paperTestRecommendation ?? aiEvaluation?.recommendation ?? 'n/a');
                const aiEvidenceText = [aiSummary, ...aiStrengths, ...aiWeaknesses, ...aiRiskWarnings, ...aiNextActions].join('\n');
                const hasOrderPnlEvidence = Boolean(aiTradeAvailability.orderLevelExpectedPnl) && aiOrderExecutionExperiments.length > 0;
                const hasExitSnapshotEvidence = Boolean(aiTradeAvailability.exitStateSnapshots) && (aiExitEngineExperiments.length > 0 || aiExitEngineRules.length > 0);
                const unsupportedOrderPnlClaim = !hasOrderPnlEvidence && containsAnyText(aiEvidenceText, [
                  /order-level expected PnL/i,
                  /expectedPnl/i,
                  /PnL is uniformly negative/i,
                  /negative order-level expected/i
                ]);
                const unsupportedExitSnapshotClaim = !hasExitSnapshotEvidence && containsAnyText(aiEvidenceText, [
                  /Exit Engine snapshots/i,
                  /favorable excursion/i,
                  /MFE/i,
                  /MAE/i,
                  /no_rule_triggered/i
                ]);
                const aiInputSignalMetrics = asRecord(aiLocalAnalysis.signalMetrics);
                const aiInputTarget = aiInputSignalMetrics.targetSignalsPerDay;
                const aiEvaluationStale = metrics.targetSignalsPerDay != null && aiInputTarget == null;
                const evidenceIssues = [
                  unsupportedOrderPnlClaim ? 'The saved LLM/manual evaluation claims order-level expected PnL behavior, but this AI attachment has no sampled orderExecutionByExperiment data.' : null,
                  unsupportedExitSnapshotClaim ? 'The saved LLM/manual evaluation claims Exit Engine snapshot behavior, but this AI attachment has no sampled exitEngineByExperiment or exitEngineByRule data.' : null,
                  aiEvaluationStale ? `The saved LLM/manual evaluation used a stale signal reference: its input target was n/a, while the current report target is ${formatDecimal(metrics.targetSignalsPerDay, 4)}.` : null
                ].filter(Boolean);
                const baselineRisk = asRecord(asRecord(signalDiagnostics.baseline).riskMetrics);
                const baselineOrders = asRecord(asRecord(signalDiagnostics.baseline).orderMetrics);
                const baselineAllowed = asNumber(baselineRisk.allowed);
                const avgPerDay = asNumber(metrics.avgSignalsPerDay);
                const signalExcessText = targetPerDay && targetPerDay > 0
                  ? `${formatDecimal(avgPerDay, 4)} signals/day vs ${formatDecimal(targetPerDay, 4)} reference/day (${formatRatio(Math.max(avgPerDay / targetPerDay - 1, 0))} above reference).`
                  : `${formatDecimal(avgPerDay, 4)} signals/day; no valid reference/day was available when this AI evaluation was created.`;
                const bestCandidate = candidateComparisons[0] ?? {};
                const bestCandidateOrderEvents = asNumber(bestCandidate.orderEvents);
                const deterministicConclusions = {
                  program: [
                    evidenceIssues.length
                      ? 'The saved LLM/manual evaluation has unsupported or stale evidence claims; treat those lines as invalid until regenerated.'
                      : 'No active program blocker is shown in the deterministic report.',
                    'DirectionAlternationRate/trendFlipRate = 1.0 is a replay metric semantics issue under emits_on_direction_change_only, not proof that the market trend labels are wrong.'
                  ],
                  simulation: [
                    'The deterministic simulation does not contain broker-realized trade-by-trade PnL, and this AI attachment has no sampled order-level expected PnL rows; it cannot prove uniformly negative PnL.',
                    `Order simulation evidence is execution-quality only here: ${formatDecimal(baselineOrders.orderEvents, 0)} order events, ${formatDecimal(baselineOrders.rejectedOrderEvents, 0)} rejects, avgExpectedSlippage ${formatDecimal(baselineOrders.avgExpectedSlippage, 2)}, avgFillProbability ${formatDecimal(baselineOrders.avgFillProbability, 2)}, avgPLoss ${formatDecimal(baselineOrders.avgPLoss, 2)}.`
                  ],
                  strategy: [
                    signalExcessText,
                    `ADX-only candidates did not reduce raw signal frequency: best candidate stayed at ${formatDecimal(bestCandidate.avgSignalsPerDay, 4)} signals/day and only reduced allowed/order events from ${formatDecimal(baselineAllowed, 0)} to ${formatDecimal(bestCandidateOrderEvents, 0)}.`
                  ],
                  actions: [
                    suggestedSweepAvailable
                      ? 'Run Suggested Sweep: yes. It tests structural signal-source changes such as trend persistence and stronger slope state, which directly target excessive signal frequency.'
                      : `Run Suggested Sweep: no further automatic candidates are available${suggestedSweepStopSummary ? ` (${suggestedSweepStopSummary})` : ''}.`,
                    recommendationPatch?.applicable
                      ? 'Workflow Patch: yes, because a verified candidate improved the configured/backtest reference and has concrete operations.'
                      : 'Workflow Patch: no. The current verified candidates did not improve the signal-frequency reference, so applying a patch would be arbitrary.'
                  ]
                };
                const baselineSignalCount = asNumber(metrics.signalCount);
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
                  'The automated objective is workflow-parameter quality: preserve a comparable activity sample while improving signal, Risk, Exit Engine, and Order diagnostics.',
                  'Extreme 0% or 100% values can occur when every replayed signal alternates direction, no repeated same-direction signals occur, or a candidate emits only one signal; those cases are statistical warnings, not proof that the simulation engine failed.'
                ];
                return (
                  <div className={styles.reportGrid}>
                    <div className={styles.reportMainColumn}>
                      <div>
                        <p className={styles.subtitle}>Workflow</p>
                        <strong>{String(report.workflow.name ?? selectedRun.strategyName)} · V{String(report.workflow.workflowVersion ?? selectedRun.workflowVersion ?? '-')}</strong>
                        <div className={styles.metricGrid}>
                          <div className={styles.metric}><span className={styles.metricLabel}>Verdict</span><div className={styles.metricValue}>{verdictLabel}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Verdict confidence</span><div className={styles.metricValue}>{formatRatio(report.confidenceScore)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Signals/day</span><div className={styles.metricValue}>{formatDecimal(metrics.avgSignalsPerDay)}</div></div>
                          <div className={styles.metric}><span className={styles.metricLabel}>Reference/day</span><div className={styles.metricValue}>{metrics.targetSignalsPerDay == null ? 'n/a' : formatDecimal(metrics.targetSignalsPerDay)}</div></div>
                        </div>
                        <p className={styles.fieldHint}>Target source: {String(metrics.targetSignalsSource ?? 'unspecified')}</p>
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
                        <p className={styles.fieldHint}>
                          Trend flips/repeat rate describe direction stability of replayed signal events. They do not measure whether the trend classifier was correct against an external label unless a candidate or evaluator explicitly defines that target.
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
                            <div className={styles.metric}><span className={styles.metricLabel}>Order samples</span><div className={styles.metricValue}>{formatDecimal(aiEventSample.orderEvents, 0)}</div></div>
                            <div className={styles.metric}><span className={styles.metricLabel}>Exit samples</span><div className={styles.metricValue}>{formatDecimal(aiEventSample.exitEvents, 0)}</div></div>
                            <div className={styles.aiConclusionPanel}>
                              <div className={styles.aiEvalSectionTitle}>Deterministic conclusion</div>
                              {evidenceIssues.length ? (
                                <div className={styles.aiEvidenceWarning}>
                                  {evidenceIssues.map((item, index) => <div key={index}>{item}</div>)}
                                </div>
                              ) : null}
                              <div className={styles.aiConclusionGrid}>
                                <div>
                                  <div className={styles.aiEvalSectionTitle}>Program</div>
                                  <ul className={styles.aiEvalList}>{deterministicConclusions.program.map((item, index) => <li key={index}>{item}</li>)}</ul>
                                </div>
                                <div>
                                  <div className={styles.aiEvalSectionTitle}>Simulation</div>
                                  <ul className={styles.aiEvalList}>{deterministicConclusions.simulation.map((item, index) => <li key={index}>{item}</li>)}</ul>
                                </div>
                                <div>
                                  <div className={styles.aiEvalSectionTitle}>Strategy</div>
                                  <ul className={styles.aiEvalList}>{deterministicConclusions.strategy.map((item, index) => <li key={index}>{item}</li>)}</ul>
                                </div>
                                <div>
                                  <div className={styles.aiEvalSectionTitle}>Actions</div>
                                  <ul className={styles.aiEvalList}>{deterministicConclusions.actions.map((item, index) => <li key={index}>{item}</li>)}</ul>
                                </div>
                              </div>
                            </div>
                            {aiSummary ? <p className={styles.aiEvalSummary}>{aiSummary}</p> : null}
                            {aiEvaluation.inputSummary ? (
                              <p className={clsx(styles.fieldHint, styles.aiEvidenceHint)}>
                                Evidence coverage: order-level expected PnL claims require sampled order events ({String(aiTradeAvailability.orderLevelExpectedPnl ?? false)});
                                Exit Engine snapshot claims require sampled exit events ({String(aiTradeAvailability.exitStateSnapshots ?? false)}).
                              </p>
                            ) : null}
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
                          <div className={styles.empty}>{aiEvaluating ? 'Loading AI evaluation...' : 'No AI evaluation generated yet.'}</div>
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
                            {suggestedSweepSubmitting ? 'Starting...' : 'Run Suggested Sweep'}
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
                          <button
                            className={styles.secondaryButton}
                            type="button"
                            disabled={mcSubmitting || selectedRun.status !== 'completed'}
                            onClick={() => void runMonteCarloStress()}
                          >
                            {mcSubmitting ? 'Starting...' : 'Run MC Stress'}
                          </button>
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
                        <p className={styles.subtitle}>Workflow Draft Patch</p>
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
                                  No workflow draft patch is available because the verified candidate did not improve the configured/backtest reference enough to be safely applied.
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
                              {applyingRecommendationPatch ? 'Applying...' : recommendationPatch.applicable ? 'Apply to Workflow Draft' : 'No verified patch to apply'}
                            </button>
                          </>
                        ) : (
                          <div className={styles.empty}>Workflow patch is not ready.</div>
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
                                <th>Signals</th>
                                <th>Risk allow/block</th>
                                <th>Orders</th>
                                <th>Signal Δ</th>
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
                                    <td>{formatDecimal(candidate.signalCount, 0)}</td>
                                    <td>{formatDecimal(candidate.riskAllowed, 0)} / {formatDecimal(candidate.riskBlocked, 0)}</td>
                                    <td>{formatDecimal(candidate.orderEvents, 0)}</td>
                                    <td>{formatDecimal(candidate.signalCountDelta, 0)}</td>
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
            <div className={styles.formGrid}>
              <label title="The workflow selected in Workflow Designer. Simulation runs against this workflow id, while the name is shown for review.">
                Workflow
                <input
                  value={initialWorkflowName ? `${workflowDisplayName} · ${workflowVersionLabel}` : form.workflowId}
                  onChange={(event) => setForm((current) => ({ ...current, workflowId: event.target.value }))}
                  disabled={Boolean(initialWorkflowName)}
                />
                {initialWorkflowName ? <span className={styles.fieldHint}>ID: {form.workflowId}</span> : null}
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
              <label title="Controls the Simulation Spec source. Workflow current settings uses the selected workflow's Simulation Spec; template defaults ignores workflow Simulation Spec and uses the selected template's default stage/runtime assumptions.">
                Simulation Spec
                <select value={form.simulationSpecMode} onChange={(event) => setForm((current) => ({ ...current, simulationSpecMode: event.target.value }))}>
                  <option value="workflow_current">Use workflow current Simulation Spec</option>
                  <option value="template_defaults">Use template defaults</option>
                </select>
                <span className={styles.fieldHint}>
                  {form.simulationSpecMode === 'workflow_current'
                    ? 'Uses the workflow current simulationSpec; template selects the automated stages.'
                    : 'Ignores workflow simulationSpec and runs with template defaults.'}
                </span>
              </label>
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
                    ? 'Sends the JSON candidates below. Each candidate can patch workflow node config or runtimeSpecs.'
                    : form.parameterSweepMode === 'guided'
                      ? 'Generates explicit Risk / EE / Order runtimeSpec candidates from the fields below.'
                    : form.parameterSweepMode === 'disabled'
                      ? 'Skips parameter_sweep and candidate comparison.'
                      : 'Backend generates conservative candidates for supported strategies and compares them against baseline.'}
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
              <h3>Simulation run plan</h3>
              <ul>
                {simulationPlanDescription.map((item, index) => (
                  <li key={index}>{item}</li>
                ))}
              </ul>
            </section>
            <div className={styles.headerActions}>
              <button className={styles.secondaryButton} type="button" onClick={() => setModalOpen(false)}>Cancel</button>
              <button className={styles.primaryButton} type="button" onClick={() => void submit()} disabled={submitting}>
                {submitting ? 'Creating...' : 'Run Simulation'}
              </button>
            </div>
          </div>
        </div>
      ) : null}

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
