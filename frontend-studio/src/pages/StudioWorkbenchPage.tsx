import { Fragment, lazy, startTransition, Suspense, useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent, type CSSProperties, type DragEvent, type ReactNode, type UIEvent } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import clsx from 'clsx';
import {
  Background,
  ConnectionLineType,
  Controls,
  MarkerType,
  Position,
  ReactFlow,
  type Connection,
  type Edge as ReactFlowEdge,
  type Node as ReactFlowNode,
  type NodeChange,
  type ReactFlowInstance
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import {
  appendAgentSessionMessage,
  cancelAgentRun,
  createStrategyStudioAgentSession,
  deleteAgentSession,
  fetchAgentRuns,
  fetchAgentSessions,
  fetchAgentSession,
  retryAgentRun,
  subscribeAgentRunEvents,
  subscribeAgentSessionEvents,
  triggerAgentSessionAction,
  type StudioAgentAction,
  type StudioAgentArtifact,
  type StudioAgentMessage,
  type StudioAgentRun,
  type StudioAgentSessionListResponse,
  type StudioAgentSession
} from '@services/agentsApi';
import { formatBrowserCompactTime, formatBrowserDateTime } from '../utils/time';
import { hasOpenModal, useTopModalDismiss } from '../utils/modalDismiss';
import { subscribeWebSocket } from '@services/websocketHub';
import { clearStoredAuthTokens } from '@services/authRedirect';
import { resolveCloudPlatformUrl } from '@services/config';
import {
  activateWorkflowVersion,
  applyWorkflowDesignerPatch,
  applyWorkflowNodeConfigPatch,
  applyRuntimeDefaults,
  applySpecTemplate,
  applyWorkflowSpecEditorDraft,
  archiveWorkflow,
  createWorkflowFromSource,
  deleteWorkflow,
  fetchBacktestRuns,
  fetchArtifactChart,
  fetchArtifactPage,
  fetchArtifactPreview,
  fetchCloudCreditLedger,
  fetchCloudMembershipPlans,
  fetchCloudPrincipalOverview,
  fetchCloudSubscriptionSummary,
  createCloudSubscriptionCheckout,
  changeCloudPassword,
  fetchStudioCloudConfig,
  fetchNodeRegistry,
  fetchStudioSystemInfo,
  fetchStudioRiskSpecSummary,
  fetchStudioSimulationTemplates,
  fetchSpecSummary,
  fetchSpecTemplates,
  fetchStageJob,
  fetchSignalRuleEngineOperators,
  fetchSignalRuleEngineSchema,
  fetchWorkflowDetail,
  fetchWorkflowNodeConfigs,
  fetchWorkflowSpecEditorDraft,
  fetchWorkflowVersionDetail,
  fetchWorkflowVersions,
  fetchWorkflowRun,
  fetchWorkflowRunNode,
  fetchWorkflowRunNodes,
  fetchWorkflowRuns,
  fetchWorkflows,
  fetchSimulationRuns,
  logoutCloudSession,
  previewEeCalculations,
  previewEffectiveRuntime,
  resolveWorkflowBindings,
  runWorkflowAsync,
  saveWorkflow,
  saveWorkflowMetadata,
  saveWorkflowSource,
  startStageJob,
  submitStudioIssueReport,
  updateCloudUserPreferences,
  validateRiskEeSpec,
  validateSignalRuleEngineConfig,
  validateWorkflow,
  StudioApiError,
  type StudioArtifactChartResponse,
  type StudioArtifactPageResponse,
  type StudioArtifactPreviewResponse,
  type StudioBacktestRunSummary,
  type StudioBacktestAiEvaluationPatch,
  type CloudCreditLedgerEntry,
  type CloudCreditSummary,
  type CloudMembershipPlan,
  type CloudPrincipalOverview,
  type CloudSubscriptionSummary,
  type StudioCloudConfigResponse,
  type StudioConfigSchemaNode,
  type StudioNodeRegistryResponse,
  type StudioSubscriptionTargetDefinition,
  type StudioRiskEEValidateResponse,
  type StudioEffectiveRuntimePreviewResponse,
  type StudioEECalculationPreviewResponse,
  type StudioResearchSource,
  type StudioRuntimeSpecsDefinition,
  type StudioSignalRuleEngineOperatorListResponse,
  type StudioSignalRuleEngineSchemaResponse,
  type StudioSignalRuleEngineValidateResponse,
  type StudioWorkflowValidationIssue,
  type StudioSimulationRecommendationPatch,
  type StudioSimulationRunSummary,
  type StudioSimulationTemplate,
  type StudioSystemInfo,
  type StudioSpecTemplateListResponse,
  type StudioSpecSummaryResponse,
  type StudioStageJobStatusResponse,
  type StudioWorkflowBindingResolutionResponse,
  type StudioWorkflowDefinition,
  type StudioWorkflowDetailResponse,
  type StudioWorkflowEdgeDefinition,
  type StudioWorkflowNodeConfigProjectionResponse,
  type StudioWorkflowNodeDefinition,
  type StudioWorkflowNodeRun,
  type StudioWorkflowRunState,
  type StudioWorkflowSummary,
  type StudioWorkflowVersionListResponse,
  type StudioWorkflowVersionSummary,
  type StudioWorkflowValidateResponse,
  type StudioRiskSpecSummaryResponse
} from '@services/studioApi';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { setActiveView, type StudioView } from '@store/studioShellSlice';
import { addToast } from '@store/toastSlice';
import styles from './StudioWorkbenchPage.module.css';
import type { StudioSimulationPrefill } from './StudioBacktestsPage';
import NotificationCenter from '../components/NotificationCenter';
import { ChangePasswordDialog, UpgradeDialog, type UpgradeContext } from '../components/StudioAccountDialogs';
import { StudioRuntimeAuthorizationDialog } from '../components/StudioRuntimeAuthorizationDialog';
import { CreditCostMark, CreditIntro, GuidedIntro, useOnceGuidance } from '../components/StudioGuidance';
import { readBrowserLanguage, translateText, useI18n } from '../i18n';

// These workspaces own independent data sources.  Loading their code only when
// the matching menu is selected also prevents their effects from issuing data
// requests for hidden tabs.
const StudioBacktestsPage = lazy(() => import('./StudioBacktestsPage'));
const StudioSimulationsPage = lazy(() => import('./StudioSimulationsPage'));
const StudioResearchInboxPage = lazy(() => import('./StudioResearchInboxPage'));

type WorkflowDetailTab = 'designer' | 'stage-jobs' | 'checks' | 'runs' | 'backtests' | 'simulations';
type WorkflowVersionView = 'list' | 'tree';
type StageId = 'screener' | 'technical' | 'options' | 'signal';
const ARTIFACT_CHART_WINDOW_SIZE = 500;
const WORKSPACE_WORKFLOW_PAGE_SIZE = 10;
const SEARCH_HISTORY_LIMIT = 8;
const WORKFLOW_SEARCH_HISTORY_STORAGE_KEY = 'strategy-studio.workflows.workflowSearchHistory';
const FEEDBACK_TOPIC_OPTIONS = [
  { value: 'system_error', label: '系统报错' },
  { value: 'usage_problem', label: '使用问题' },
  { value: 'membership_problem', label: '会员问题' }
] as const;
type FlowNodeData = {
  title: string;
  nodeType: string;
  statusLabel: string;
  summary: string[];
};
type NodePosition = { x: number; y: number };
type ArtifactChartBar = {
  timestamp?: string | number | null;
  time?: string | number | null;
  open?: number | null;
  high?: number | null;
  low?: number | null;
  close?: number | null;
};
type ArtifactChartMarker = {
  id?: string | null;
  timestamp?: string | number | null;
  side?: string | null;
  price?: number | null;
  positionEffect?: 'open' | 'close' | null;
  label?: string | null;
};
type SpecEditorKind = 'risk' | 'ee' | 'order' | 'simulation';
type AgentDialogMode = 'generate' | 'modify-workflow' | 'research-workflow';
type AgentAttachment = {
  id: string;
  name: string;
  mimeType: string;
  content: string;
  size: number;
};
type WorkflowEvaluationReport = {
  evaluation: Record<string, unknown>;
  diff: Record<string, unknown> | null;
  revision: Record<string, unknown> | null;
};
type TemplateHoverDetail = {
  summary: string;
  goal: string;
  usage: string;
  strategyTypes: string;
};

const UNIMPLEMENTED_STATUS = '未实现';
const HIDDEN_NODE_REGISTRY_STATUSES = new Set(['disabled', 'deprecated', UNIMPLEMENTED_STATUS]);

const isUnimplementedStatus = (status: unknown): boolean => (
  typeof status === 'string' && HIDDEN_NODE_REGISTRY_STATUSES.has(status.trim().toLowerCase())
);

const asPlainRecord = (value: unknown): Record<string, unknown> | null => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  return value as Record<string, unknown>;
};

const stringValue = (value: unknown): string => (typeof value === 'string' ? value.trim() : '');

const stringListValue = (value: unknown): string[] => (
  Array.isArray(value)
    ? value.map((item) => (typeof item === 'string' ? item.trim() : '')).filter(Boolean)
    : []
);

const researchSourceField = (source: StudioResearchSource | null, key: string): string => {
  const rawSource = asPlainRecord(source?.source);
  return stringValue(rawSource?.[key]);
};

const researchLinkedWorkflowId = (source: StudioResearchSource | null): string => {
  const rawSource = asPlainRecord(source?.source);
  const payloadLinkedWorkflowId = stringValue(rawSource?.linkedWorkflowId);
  if (payloadLinkedWorkflowId) {
    return payloadLinkedWorkflowId;
  }
  const latestAction = asPlainRecord(source?.latestAction);
  return stringValue(latestAction?.linkedWorkflowId);
};

const buildResearchWorkflowPrompt = (source: StudioResearchSource, linkedWorkflowId = researchLinkedWorkflowId(source)): string => {
  const description = researchSourceField(source, 'description') || source.title;
  const attachmentNames = [
    researchSourceField(source, 'pinescript') ? 'pinescript.pine' : '',
    researchSourceField(source, 'subtitleText') ? 'subtitle.txt' : ''
  ].filter(Boolean);
  const modeLine = linkedWorkflowId
    ? `目标：修改已有 workflow ${linkedWorkflowId}，基于 research idea 和已附加资料生成 workflow revision。`
    : '目标：基于 research idea 和已附加资料生成新的 workflow draft。';
  const lines = [
    modeLine,
    '',
    `Research source ID: ${source.sourceId}`,
    `Title: ${source.title}`,
    source.url ? `URL: ${source.url}` : '',
    attachmentNames.length ? `Attached files: ${attachmentNames.join(', ')}` : '',
    '',
    'Strategy description:',
    description || 'n/a'
  ].filter((line) => line !== '');
  return lines.join('\n');
};

const buildAgentAttachment = (name: string, content: string, mimeType = 'text/plain'): AgentAttachment => ({
  id: `attachment-${Date.now()}-${Math.random().toString(16).slice(2)}`,
  name,
  mimeType,
  content,
  size: new Blob([content]).size
});

const serializeAgentAttachments = (attachments: AgentAttachment[]) => (
  attachments.reduce<Array<{ name: string; content: string; mimeType: string; size: number }>>((items, item) => {
    if (items.some((existing) => existing.content === item.content)) {
      return items;
    }
    items.push({
      name: item.name,
      content: item.content,
      mimeType: item.mimeType,
      size: item.size
    });
    return items;
  }, [])
);

const getAgentSessionArtifacts = (session: StudioAgentSession | null): StudioAgentArtifact[] => (
  Array.isArray(session?.artifacts) ? session.artifacts : []
);

const isAgentMessageCollapsible = (content: string): boolean => (
  content.length > 180 || content.split(/\r?\n/).length > 3
);

const getWorkflowIdFromAgentSession = (session: StudioAgentSession | null): string | null => {
  const artifacts = [...getAgentSessionArtifacts(session)].reverse();
  for (const type of ['workflow_apply_result', 'workflow_revision', 'workflow_draft']) {
    const artifact = artifacts.find((item) => item.type === type);
    const metadataId = stringValue(artifact?.metadata?.workflowId);
    if (metadataId) {
      return metadataId;
    }
    const content = asPlainRecord(artifact?.content);
    const workflow = asPlainRecord(content?.workflow);
    const contentId = stringValue(workflow?.workflowId) || stringValue(content?.workflowId);
    if (contentId) {
      return contentId;
    }
  }
  return null;
};

const normalizeAgentSessionTitlePart = (value: string | null | undefined, fallback: string): string => {
  const normalized = (value ?? '').replace(/\s+/g, ' ').trim();
  return (normalized || fallback).slice(0, 96);
};

const titleFromAgentPrompt = (value: string, fallback: string): string => {
  const line = value
    .split(/\r?\n/)
    .map((item) => item.trim())
    .find((item) => item && !item.startsWith('/'));
  if (!line) {
    return fallback;
  }
  const withoutPrefix = line
    .replace(/^(new|create|generate|build|新增|新建|创建)\s+(workflow|strategy|spec|策略|工作流)[:：-]?\s*/i, '')
    .trim();
  return normalizeAgentSessionTitlePart(withoutPrefix, fallback);
};

const buildWorkflowEvaluationReport = (session: StudioAgentSession | null): WorkflowEvaluationReport | null => {
  if (!session) {
    return null;
  }
  const artifacts = getAgentSessionArtifacts(session);
  const evaluation = [...artifacts].reverse().find((artifact) => artifact.type === 'workflow_evaluation');
  const diff = [...artifacts].reverse().find((artifact) => artifact.type === 'workflow_revision_diff');
  const revision = [...artifacts].reverse().find((artifact) => artifact.type === 'workflow_revision');
  const evaluationContent = asPlainRecord(evaluation?.content);
  if (!evaluationContent) {
    return null;
  }
  return {
    evaluation: evaluationContent,
    diff: asPlainRecord(diff?.content),
    revision: asPlainRecord(revision?.content)
  };
};

const getAgentActionLabel = (session: StudioAgentSession | null, action: Pick<StudioAgentAction, 'command' | 'label'>): string => {
  if (
    action.command.trim() === '/artifacts'
    && (buildWorkflowEvaluationReport(session) || session?.state === 'workflow_evaluation_ready')
  ) {
    return '查看评估';
  }
  return action.label;
};

const getAgentMessageActions = (message: StudioAgentMessage): StudioAgentAction[] => {
  if (!message.content.includes('执行失败')) {
    return message.actions;
  }
  return message.actions.filter((action) => action.actionId === 'artifacts' || action.command.trim() === '/artifacts');
};

const getVisibleAgentRunsForSession = (runs: StudioAgentRun[], session: StudioAgentSession | null): StudioAgentRun[] => {
  if (!session) {
    return [];
  }
  const latestUserMessageAt = Math.max(
    0,
    ...session.messages
      .filter((message) => message.role === 'user')
      .map((message) => new Date(message.createdAt).getTime())
      .filter((time) => Number.isFinite(time))
  );
  const latestRelevantRuns = runs
    .filter((run) => run.sessionId === session.sessionId)
    .filter((run) => {
      if (!latestUserMessageAt) {
        return true;
      }
      const createdAt = new Date(run.createdAt).getTime();
      return Number.isFinite(createdAt) && createdAt + 1000 >= latestUserMessageAt;
    })
    .sort((left, right) => new Date(right.updatedAt).getTime() - new Date(left.updatedAt).getTime());
  return latestRelevantRuns.filter((run) => {
    if (run.status !== 'failed') {
      return true;
    }
    const createdAt = new Date(run.createdAt).getTime();
    if (!Number.isFinite(createdAt)) {
      return true;
    }
    return !latestRelevantRuns.some((candidate) => {
      if (candidate.runId === run.runId || candidate.actionId !== run.actionId || candidate.status === 'failed') {
        return false;
      }
      const candidateCreatedAt = new Date(candidate.createdAt).getTime();
      return Number.isFinite(candidateCreatedAt) && candidateCreatedAt > createdAt;
    });
  });
};

const shouldShowAgentRunProgress = (run: StudioAgentRun): boolean =>
  run.status === 'queued' || run.status === 'running' || run.status === 'failed';

const agentRunAnchorActionId = (message: StudioAgentMessage): string | null => {
  if (message.role !== 'assistant') {
    return null;
  }
  const content = message.content;
  if (
    content.includes('`generate_strategy_intent`')
    || content.includes('开始生成 `Strategy Intent`')
  ) {
    return 'generate_strategy_intent';
  }
  if (
    content.includes('`generate_workflow`')
    || content.includes('开始生成 Workflow draft')
    || content.includes('开始向 LLM 请求生成 Workflow draft')
  ) {
    return 'generate_workflow';
  }
  if (content.includes('`modify_workflow`') || content.includes('开始生成 `Workflow` 修订稿')) {
    return 'modify_workflow';
  }
  if (content.includes('`evaluate_workflow`') || content.includes('开始生成 `Workflow 评估`')) {
    return 'evaluate_workflow';
  }
  return null;
};

const buildAgentRunMessageGroups = (
  session: StudioAgentSession | null,
  runs: StudioAgentRun[]
): { byMessageId: Map<string, StudioAgentRun[]>; unanchored: StudioAgentRun[] } => {
  const byMessageId = new Map<string, StudioAgentRun[]>();
  const visibleRuns = runs.filter(shouldShowAgentRunProgress);
  if (!session || !visibleRuns.length) {
    return { byMessageId, unanchored: [] };
  }
  const assignedRunIds = new Set<string>();
  const messages = session.messages.filter((message) => !isDefaultAgentWelcomeMessage(message));
  const displayRuns = visibleRuns;
  for (const message of messages) {
    const actionId = agentRunAnchorActionId(message);
    if (!actionId) {
      continue;
    }
    const messageTime = new Date(message.createdAt).getTime();
    if (!Number.isFinite(messageTime)) {
      continue;
    }
    const candidate = displayRuns
      .filter((run) => run.actionId === actionId && !assignedRunIds.has(run.runId))
      .map((run) => ({ run, distance: Math.abs(new Date(run.createdAt).getTime() - messageTime) }))
      .filter((item) => Number.isFinite(item.distance) && item.distance <= 5 * 60 * 1000)
      .sort((left, right) => left.distance - right.distance)[0]?.run;
    if (!candidate) {
      continue;
    }
    assignedRunIds.add(candidate.runId);
    byMessageId.set(message.messageId, [...(byMessageId.get(message.messageId) ?? []), candidate]);
  }
  const unanchored = displayRuns.filter((run) => !assignedRunIds.has(run.runId));
  return { byMessageId, unanchored };
};

const NAV_ITEMS: Array<{ key: StudioView; label: string; short: string }> = [
  { key: 'workflows', label: 'Strategies', short: 'ST' },
  { key: 'research', label: 'Research', short: 'RS' },
  { key: 'agents', label: 'Agents', short: 'AG' },
  { key: 'backtests', label: 'Backtests', short: 'BT' },
  { key: 'simulations', label: 'Simulations', short: 'SIM' }
];

const NODE_REGISTRY_CATEGORY_ORDER: Record<string, number> = {
  source: 0,
  data_source: 0,
  feature: 1,
  decision: 2,
  output: 3,
  planning: 4,
  plan: 4,
  risk: 5,
  workflow: 6,
  not_recommended: 99
};

const STUDIO_VIEW_PATHS: Record<StudioView, string> = {
  workflows: '/workflows',
  'spec-market': '/workflows',
  research: '/research',
  agents: '/agents',
  backtests: '/backtests',
  simulations: '/simulations'
};

const WORKFLOW_TABS: Array<{ key: WorkflowDetailTab; label: string }> = [
  { key: 'designer', label: 'Designer' },
  { key: 'backtests', label: 'Backtests' },
  { key: 'simulations', label: 'Simulations' }
];

const STAGE_ITEMS: Array<{ id: StageId; label: string; hint: string }> = [
  { id: 'screener', label: 'Screener', hint: 'Prepare candidate list and market context.' },
  { id: 'technical', label: 'Technical', hint: 'Collect technical ranking context and indicators.' },
  { id: 'options', label: 'Options', hint: 'Collect option chain and pricing context.' },
  { id: 'signal', label: 'Signal', hint: 'Generate normalized trade signal payload.' }
];

const CANVAS_NODE_WIDTH = 240;
const CANVAS_NODE_HEIGHT = 110;
const DEFAULT_EDGE_PATH = '$';
const WORKFLOW_VERSION_TREE_PAGE_SIZE = 10000;

const formatTime = (value?: string | null): string => {
  return formatBrowserDateTime(value, '—');
};

type WorkflowVersionTreeNode = {
  item: StudioWorkflowVersionSummary;
  parentVersion: number | null;
  children: WorkflowVersionTreeNode[];
  depth: number;
  hasExplicitParent: boolean;
};

const coerceVersionNumber = (value: number | string | null | undefined): number | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string') {
    const normalized = Number(value.trim());
    return Number.isFinite(normalized) ? normalized : null;
  }
  return null;
};

const getExplicitWorkflowVersionParent = (item: StudioWorkflowVersionSummary): number | null => {
  return (
    coerceVersionNumber(item.parentVersion) ??
    coerceVersionNumber(item.baseVersion) ??
    coerceVersionNumber(item.derivedFromVersion) ??
    coerceVersionNumber(item.sourceVersion)
  );
};

const buildWorkflowVersionTree = (items: StudioWorkflowVersionSummary[]): WorkflowVersionTreeNode[] => {
  const sorted = [...items].sort((left, right) => left.version - right.version);
  const itemByVersion = new Map(sorted.map((item) => [item.version, item]));
  const nodeByVersion = new Map<number, WorkflowVersionTreeNode>();
  const parentByVersion = new Map<number, number | null>();

  sorted.forEach((item) => {
    const explicitParent = getExplicitWorkflowVersionParent(item);
    const parentVersion =
      explicitParent != null && explicitParent !== item.version && itemByVersion.has(explicitParent)
        ? explicitParent
        : null;
    parentByVersion.set(item.version, parentVersion);
    nodeByVersion.set(item.version, {
      item,
      parentVersion,
      children: [],
      depth: 0,
      hasExplicitParent: explicitParent != null && parentVersion === explicitParent
    });
  });

  const roots: WorkflowVersionTreeNode[] = [];
  sorted.forEach((item) => {
    const node = nodeByVersion.get(item.version);
    if (!node) {
      return;
    }
    const parentVersion = parentByVersion.get(item.version) ?? null;
    const parent = parentVersion == null ? null : nodeByVersion.get(parentVersion);
    if (parent) {
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  });

  const assignDepth = (node: WorkflowVersionTreeNode, depth: number) => {
    node.depth = depth;
    node.children.sort((left, right) => left.item.version - right.item.version);
    node.children.forEach((child) => assignDepth(child, depth + 1));
  };
  roots.forEach((root) => assignDepth(root, 0));
  return roots.sort((left, right) => left.item.version - right.item.version);
};

const formatAgentRunAction = (actionId: string): string => {
  const labels: Record<string, string> = {
    generate_strategy_intent: 'Generate Strategy Intent',
    generate_workflow: 'Generate Strategy',
    modify_workflow: 'Modify Strategy',
    evaluate_workflow: 'Evaluate Strategy',
    apply_workflow_revision: 'Apply Strategy Revision'
  };
  return labels[actionId] ?? actionId;
};

const formatCompactNumber = (value?: number | null, digits = 2): string => {
  if (value == null || !Number.isFinite(value)) {
    return '—';
  }
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: digits }).format(value);
};

const formatCompactPercent = (value?: number | null): string => {
  if (value == null || !Number.isFinite(value)) {
    return '—';
  }
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: 1, style: 'percent' }).format(value);
};

const compactHash = (value?: string | null): string => {
  if (!value) {
    return '—';
  }
  return value.length > 18 ? `${value.slice(0, 12)}...${value.slice(-4)}` : value;
};

const summarizeValue = (value: unknown): string => {
  if (value == null) {
    return '—';
  }
  if (typeof value === 'string') {
    return value.length > 88 ? `${value.slice(0, 88)}...` : value;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  if (Array.isArray(value)) {
    return `${value.length} items`;
  }
  if (typeof value === 'object') {
    const text = JSON.stringify(value);
    return text.length > 88 ? `${text.slice(0, 88)}...` : text;
  }
  return String(value);
};

const formatJson = (value: unknown): string => JSON.stringify(value ?? {}, null, 2);

type WorkflowRunRealtimeEvent = {
  runId: string;
  workflowId: string;
  kind: string;
  status?: StudioWorkflowRunState['status'] | StudioWorkflowNodeRun['status'];
  nodeId?: string;
  nodeType?: string;
  error?: string | null;
  metrics?: Record<string, unknown>;
  timestamp?: string;
};

const WORKFLOW_RUN_EVENT_TOPIC = 'strategy_studio.run';
const WORKFLOW_RUN_TERMINAL_EVENTS = new Set(['run_completed', 'run_failed', 'run_finalized']);
const isWorkflowRunStatus = (status: unknown): status is StudioWorkflowRunState['status'] => (
  status === 'queued' || status === 'running' || status === 'completed' || status === 'failed' || status === 'validated'
);
const isWorkflowNodeStatus = (status: unknown): status is StudioWorkflowNodeRun['status'] => (
  status === 'running' || status === 'completed' || status === 'failed' || status === 'skipped'
);

const parseWorkflowRunRealtimeEvent = (raw: string): WorkflowRunRealtimeEvent | null => {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return null;
  }
  const envelope = parsed as Record<string, unknown>;
  if (envelope.type !== 'event' || envelope.event !== WORKFLOW_RUN_EVENT_TOPIC) {
    return null;
  }
  const payload = envelope.payload;
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return null;
  }
  const item = payload as Record<string, unknown>;
  const runId = typeof item.runId === 'string' ? item.runId.trim() : '';
  const workflowId = typeof item.workflowId === 'string' ? item.workflowId.trim() : '';
  const kind = typeof item.kind === 'string' ? item.kind.trim() : '';
  if (!runId || !workflowId || !kind) {
    return null;
  }
  const status = typeof item.status === 'string' ? item.status : undefined;
  const metrics = item.metrics && typeof item.metrics === 'object' && !Array.isArray(item.metrics)
    ? item.metrics as Record<string, unknown>
    : undefined;
  return {
    runId,
    workflowId,
    kind,
    status: isWorkflowRunStatus(status) || isWorkflowNodeStatus(status) ? status : undefined,
    nodeId: typeof item.nodeId === 'string' ? item.nodeId : undefined,
    nodeType: typeof item.nodeType === 'string' ? item.nodeType : undefined,
    error: typeof item.error === 'string' ? item.error : null,
    metrics,
    timestamp: typeof item.timestamp === 'string' ? item.timestamp : undefined
  };
};

const isDefaultAgentWelcomeMessage = (message: StudioAgentSession['messages'][number]): boolean => {
  if (message.role !== 'assistant') {
    return false;
  }
  const content = message.content.trim();
  return (
    content.startsWith('已创建 Workflow 修改/评估会话。') ||
    content.startsWith('已创建 Agents 会话。')
  );
};
type ConfigPathSegment = string | number;
type ConfigEditorDraft = { path: ConfigPathSegment[]; value: string } | null;
type ConfigAddDraft = { parentPath: ConfigPathSegment[]; key: string; value: string } | null;
type ConfigUiField = NonNullable<NonNullable<RegistryNodeDefinition['configUiSchema']>['fields']>[number];
type ConfigOptionValue = string | number | boolean | null;

const TIMEFRAME_OPTIONS = ['1m', '2m', '3m', '5m', '10m', '15m', '30m', '1h', '2h', '4h', '1d'];
const TIMEZONE_OPTIONS = ['America/New_York', 'UTC', 'America/Chicago', 'America/Los_Angeles', 'Europe/London', 'Asia/Shanghai', 'Asia/Tokyo'];
const INSTRUMENT_OPTIONS = ['futures', 'equity', 'option', 'crypto', 'forex'];
const DATA_MODE_OPTIONS = ['historical', 'realtime', 'replay', 'inline'];
const ORDER_TYPE_OPTIONS = ['market', 'limit', 'stop', 'stop_limit', 'marketable_limit'];
const RUNTIME_MODE_OPTIONS = ['research', 'backtest', 'paper', 'replay'];
const DIRECTION_OPTIONS = ['long', 'short', 'long_short'];
const RULE_LAYER_OPTIONS = ['risk', 'profit', 'state'];
const RISK_SCOPE_OPTIONS = ['strategy', 'position', 'order', 'symbol', 'account'];
const ACTION_OPTIONS = ['pass_signal', 'reduce_size_or_require_limit', 'block_signal'];
const FEATURE_NAME_OPTIONS = [
  'hma',
  'rsi',
  'atr',
  'adx',
  'vwap',
  'volume',
  'trendBias',
  'trendStrength',
  'slope',
  'distanceToVwapAtr',
  'starRating'
];

const COMMON_CONFIG_KEY_OPTIONS: Record<string, string[]> = {
  'source.market_bars': ['symbol', 'symbols', 'timeframe', 'timezone', 'lookbackBars', 'historyLookback', 'instrument', 'dataMode', 'barCloseRequired'],
  'feature.indicator_pack': ['hmaLen', 'rsiLen', 'atrLen', 'adxLen', 'adxSmooth', 'volumeSmaLen', 'timeframe'],
  'decision.signal_rule_engine': ['version', 'direction', 'combine', 'entryRules', 'exitRules', 'cooldown', 'metadata'],
  'decision.signal_rule_engine.entryRules': ['id', 'enabled', 'required', 'side', 'left', 'operator', 'right', 'lookback', 'window', 'weight', 'reason'],
  'decision.signal_rule_engine.exitRules': ['id', 'enabled', 'required', 'side', 'left', 'operator', 'right', 'lookback', 'window', 'weight', 'reason'],
  'decision.signal_rule_engine.entryRules.left': ['type', 'ref', 'field', 'value'],
  'decision.signal_rule_engine.entryRules.right': ['type', 'ref', 'field', 'value'],
  'decision.signal_rule_engine.exitRules.left': ['type', 'ref', 'field', 'value'],
  'decision.signal_rule_engine.exitRules.right': ['type', 'ref', 'field', 'value'],
  'risk.trend_guardrails': [
    'mode',
    'direction',
    'requireMtfAlignment',
    'blockOnMissingHtf',
    'minAdx',
    'maxDistanceToVwapAtr',
    'maxSpreadTicks',
    'maxEstimatedSlippageTicks',
    'allowThreshold',
    'degradeThreshold',
    'degradePositionMultiplier',
    'degradeRequireLimitOrder',
    'degradeTtlSeconds',
    'timeframes',
    'actions'
  ],
  'risk.trend_guardrails.timeframes': ['primary', 'confirming'],
  'risk.trend_guardrails.actions': ['allow', 'degrade', 'block'],
  'execution.trade_signal_batch': ['mode', 'publish'],
  'exit.ee_rule': ['ruleId', 'layer', 'type', 'enabled', 'params', 'runtime'],
  'risk.runtime_rule': ['scope', 'type', 'ruleId', 'params']
};

const uniqueStrings = (values: string[]): string[] => Array.from(new Set(values.filter((value) => value.trim())));

const isConfigOptionValue = (value: unknown): value is ConfigOptionValue =>
  typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean' || value === null;

const normalizeOptionValues = (values: unknown[]): ConfigOptionValue[] =>
  values.filter(isConfigOptionValue);

const uniqueOptionValues = (values: ConfigOptionValue[]): ConfigOptionValue[] => {
  const seen = new Set<string>();
  return values.filter((value) => {
    const key = optionToInputValue(value);
    if (seen.has(key)) {
      return false;
    }
    seen.add(key);
    return true;
  });
};

const optionToInputValue = (value: ConfigOptionValue): string => (value === null ? 'null' : String(value));

const stringifyConfigScalar = (value: unknown): string => {
  if (value == null) {
    return '';
  }
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  return formatJson(value);
};

const getConfigValueAtPath = (source: Record<string, unknown>, path: ConfigPathSegment[]): unknown => {
  return path.reduce<unknown>(
    (current, segment) => (
      Array.isArray(current)
        ? current[Number(segment)]
        : current && typeof current === 'object'
          ? (current as Record<string, unknown>)[String(segment)]
          : undefined
    ),
    source
  );
};

const pathToDotName = (path: ConfigPathSegment[]): string =>
  path.filter((segment) => typeof segment === 'string').join('.');

const getSchemaForConfigPath = (
  schema: StudioConfigSchemaNode | undefined,
  path: ConfigPathSegment[]
): StudioConfigSchemaNode | undefined => {
  return path.reduce<StudioConfigSchemaNode | undefined>((current, segment) => {
    if (!current) {
      return undefined;
    }
    if (typeof segment === 'number') {
      return current.items;
    }
    return current.properties?.[segment];
  }, schema);
};

const getUiFieldForConfigPath = (
  fields: ConfigUiField[],
  path: ConfigPathSegment[]
): ConfigUiField | undefined => {
  const dotName = pathToDotName(path);
  return fields.find((field) => field.name === dotName);
};

const getSchemaOptions = (schema: StudioConfigSchemaNode | undefined): ConfigOptionValue[] => {
  if (!schema) {
    return [];
  }
  if (Array.isArray(schema.enum)) {
    return normalizeOptionValues(schema.enum);
  }
  if (isConfigOptionValue(schema.const)) {
    return [schema.const];
  }
  const unionOptions = [...(schema.oneOf ?? []), ...(schema.anyOf ?? [])]
    .map((item) => {
      if (isConfigOptionValue(item.const)) {
        return item.const;
      }
      return Array.isArray(item.enum) ? normalizeOptionValues(item.enum) : [];
    })
    .flat();
  return normalizeOptionValues(unionOptions);
};

const getCommonConfigValueOptions = (
  path: ConfigPathSegment[],
  value: unknown
): ConfigOptionValue[] => {
  const key = String(path[path.length - 1] ?? '');
  const parentKey = String(path[path.length - 2] ?? '');
  if (['timeframe', 'primary', 'monitorTimeframe', 'requiredTimeframe'].includes(key)) {
    return TIMEFRAME_OPTIONS;
  }
  if (key === 'confirming' && Array.isArray(value)) {
    return TIMEFRAME_OPTIONS;
  }
  if (key === 'timezone') {
    return TIMEZONE_OPTIONS;
  }
  if (key === 'instrument') {
    return INSTRUMENT_OPTIONS;
  }
  if (key === 'dataMode') {
    return DATA_MODE_OPTIONS;
  }
  if (key === 'orderType') {
    return ORDER_TYPE_OPTIONS;
  }
  if (key === 'mode') {
    return RUNTIME_MODE_OPTIONS;
  }
  if (key === 'direction') {
    return DIRECTION_OPTIONS;
  }
  if (key === 'layer') {
    return RULE_LAYER_OPTIONS;
  }
  if (key === 'scope') {
    return RISK_SCOPE_OPTIONS;
  }
  if (parentKey === 'actions') {
    return ACTION_OPTIONS;
  }
  if (typeof value === 'boolean' || key.startsWith('require') || key.startsWith('enabled') || key === 'publish' || key === 'blockOnMissingHtf') {
    return [true, false];
  }
  return [];
};

const getConfigKeyOptions = (
  definition: RegistryNodeDefinition | null | undefined,
  parentPath: ConfigPathSegment[],
  parentValue: unknown
): string[] => {
  if (Array.isArray(parentValue)) {
    return [];
  }
  const fields = definition?.configUiSchema?.fields ?? [];
  const parentDotName = pathToDotName(parentPath);
  const schema = getSchemaForConfigPath(definition?.configSchema, parentPath);
  const schemaKeys = Object.keys(schema?.properties ?? {});
  const uiKeys = fields
    .map((field) => field.name.split('.'))
    .filter((segments) => segments.length === parentPath.length + 1 && segments.slice(0, -1).join('.') === parentDotName)
    .map((segments) => segments[segments.length - 1]);
  const nodeType = definition?.nodeType ?? '';
  const genericKey = parentDotName ? `${nodeType}.${parentDotName}` : nodeType;
  const genericKeys = COMMON_CONFIG_KEY_OPTIONS[genericKey] ?? [];
  const featureKeys = parentDotName.endsWith('features') ? FEATURE_NAME_OPTIONS : [];
  return uniqueStrings([...schemaKeys, ...uiKeys, ...genericKeys, ...featureKeys]);
};

const getConfigValueOptions = (
  definition: RegistryNodeDefinition | null | undefined,
  path: ConfigPathSegment[],
  value: unknown
): ConfigOptionValue[] => {
  const fields = definition?.configUiSchema?.fields ?? [];
  const uiField = getUiFieldForConfigPath(fields, path);
  const uiOptions = Array.isArray(uiField?.options) ? normalizeOptionValues(uiField.options) : [];
  const schemaOptions = getSchemaOptions(getSchemaForConfigPath(definition?.configSchema, path));
  const commonOptions = getCommonConfigValueOptions(path, value);
  return uniqueOptionValues(normalizeOptionValues([...uiOptions, ...schemaOptions, ...commonOptions]));
};

const defaultConfigAddValueForKey = (
  definition: RegistryNodeDefinition | null | undefined,
  parentPath: ConfigPathSegment[],
  key: string,
  parentValue: unknown
): string => {
  const valuePath = Array.isArray(parentValue) ? [...parentPath, 0] : [...parentPath, key.trim()];
  const options = getConfigValueOptions(definition, valuePath, '');
  return options.length === 1 ? optionToInputValue(options[0]) : '';
};
const readSearchHistory = (storageKey: string): string[] => {
  if (typeof window === 'undefined') {
    return [];
  }
  try {
    const parsed = JSON.parse(window.localStorage.getItem(storageKey) ?? '[]');
    if (!Array.isArray(parsed)) {
      return [];
    }
    return parsed.filter((item): item is string => typeof item === 'string' && item.trim().length > 0).slice(0, SEARCH_HISTORY_LIMIT);
  } catch {
    return [];
  }
};
const writeSearchHistory = (storageKey: string, history: string[]) => {
  if (typeof window === 'undefined') {
    return;
  }
  window.localStorage.setItem(storageKey, JSON.stringify(history.slice(0, SEARCH_HISTORY_LIMIT)));
};
const addSearchHistoryItem = (history: string[], value: string): string[] => {
  const normalized = value.trim();
  if (!normalized) {
    return history;
  }
  return [normalized, ...history.filter((item) => item !== normalized)].slice(0, SEARCH_HISTORY_LIMIT);
};
const cloneJson = <T,>(value: T): T => JSON.parse(JSON.stringify(value ?? null)) as T;

const workflowDesignerSignature = (
  workflow: StudioWorkflowDefinition,
  derivedSubscriptions: StudioSubscriptionTargetDefinition[]
): string =>
  JSON.stringify({
    nodes: workflow.nodes,
    edges: workflow.edges,
    outputNodeId: workflow.outputNodeId ?? null,
    layout: workflow.layout ?? {},
    uiLayout: workflow.uiLayout ?? {},
    settings: workflow.settings ?? {},
    runtimeSpecs: workflow.runtimeSpecs ?? {},
    simulationSpec: workflow.simulationSpec ?? {},
    dataSubscriptionSpec: {
      subscriptions: derivedSubscriptions
    }
  });

const asRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};

const asArray = (value: unknown): Array<Record<string, unknown>> =>
  Array.isArray(value) ? value.filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object' && !Array.isArray(item))) : [];

const firstRecord = (...values: unknown[]): Record<string, unknown> => {
  for (const value of values) {
    const record = asRecord(value);
    if (record === value) {
      return record;
    }
  }
  return {};
};

const runtimeSpecsForWorkflow = (workflow?: StudioWorkflowDefinition | null): StudioRuntimeSpecsDefinition => {
  const rawWorkflow = asRecord(workflow);
  const runtimeSpecs = firstRecord(workflow?.runtimeSpecs, rawWorkflow.runtime_specs);
  return {
    riskSpec: firstRecord(runtimeSpecs.riskSpec, runtimeSpecs.risk_spec, runtimeSpecs.riskManagementSpec, runtimeSpecs.risk_management_spec),
    eeSpec: firstRecord(runtimeSpecs.eeSpec, runtimeSpecs.ee_spec, runtimeSpecs.exitEngineSpec, runtimeSpecs.exit_engine_spec),
    orderSpec: firstRecord(runtimeSpecs.orderSpec, runtimeSpecs.order_spec),
  };
};

const simulationSpecForWorkflow = (workflow?: StudioWorkflowDefinition | null): Record<string, unknown> => {
  const rawWorkflow = asRecord(workflow);
  return firstRecord(workflow?.simulationSpec, rawWorkflow.simulation_spec);
};

const applyNodeConfigProjection = (
  workflow: StudioWorkflowDefinition,
  projection: StudioWorkflowNodeConfigProjectionResponse
): StudioWorkflowDefinition => {
  const configByNodeId = new Map(projection.nodes.map((node) => [node.nodeId, cloneJson(node.config)]));
  return {
    ...workflow,
    nodes: workflow.nodes.map((node) => (
      configByNodeId.has(node.nodeId)
        ? { ...node, config: configByNodeId.get(node.nodeId) as Record<string, unknown> }
        : node
    ))
  };
};

const fetchWorkflowDetailWithNodeConfigs = async (workflowId: string): Promise<StudioWorkflowDetailResponse> => {
  const [response, nodeConfigProjection] = await Promise.all([
    fetchWorkflowDetail(workflowId),
    fetchWorkflowNodeConfigs(workflowId)
  ]);
  return {
    ...response,
    workflow: applyNodeConfigProjection(response.workflow, nodeConfigProjection)
  };
};

const deepMergeRecord = (base: Record<string, unknown>, patch: Record<string, unknown>): Record<string, unknown> => {
  const merged: Record<string, unknown> = { ...base };
  Object.entries(patch).forEach(([key, value]) => {
    const current = merged[key];
    merged[key] = asRecord(current) === current && asRecord(value) === value
      ? deepMergeRecord(current as Record<string, unknown>, value as Record<string, unknown>)
      : cloneJson(value);
  });
  return merged;
};

const applySimulationRecommendationOperations = (
  workflow: StudioWorkflowDefinition,
  operations: Array<Record<string, unknown>>
): StudioWorkflowDefinition => {
  const next = cloneJson(workflow);
  next.nodes = next.nodes.map((node) => {
    const nodePatch = operations.find((operation) =>
      operation.type === 'merge_node_config' && operation.nodeId === node.nodeId && asRecord(operation.configPatch) === operation.configPatch
    );
    if (!nodePatch) {
      return node;
    }
    return {
      ...node,
      config: deepMergeRecord(asRecord(node.config), asRecord(nodePatch.configPatch))
    };
  });
  return next;
};

const asString = (value: unknown): string | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const normalized = value.trim();
  return normalized || null;
};

const DEFAULT_SIGNAL_RULE_FEATURES = [
  'symbol',
  'timestamp',
  'timeframe',
  'open',
  'high',
  'low',
  'close',
  'volume',
  'hma',
  'rsi',
  'atr',
  'adx',
  'plusDi',
  'minusDi'
];

const SUPPORTED_DECLARATIVE_INDICATORS = new Set([
  'atr',
  'bullish_bearish_candle_volume_ratio',
  'ema',
  'weighted_quadratic_regression'
]);

const deriveSignalRuleAvailableFeatures = (
  workflow: StudioWorkflowDefinition | null,
  nodeId: string | null
): string[] => {
  const features = new Set(DEFAULT_SIGNAL_RULE_FEATURES);
  if (!workflow || !nodeId) {
    return Array.from(features).sort();
  }
  const upstreamFeatureNodeIds = new Set(
    workflow.edges
      .filter((edge) => edge.toNodeId === nodeId && edge.toInputKey === 'features')
      .map((edge) => edge.fromNodeId)
  );
  const candidateNodes = workflow.nodes.filter((node) =>
    node.type === 'feature.indicator_pack' && upstreamFeatureNodeIds.has(node.nodeId)
  );
  const addFeatureValue = (value: unknown) => {
    const feature = asString(value);
    if (feature) {
      features.add(feature);
    }
  };
  const addFeatureValues = (value: unknown) => {
    if (typeof value === 'string') {
      addFeatureValue(value);
      return;
    }
    asArray(value).forEach((item) => {
      if (typeof item === 'string') {
        addFeatureValue(item);
        return;
      }
      const itemRecord = asRecord(item);
      ['outputs', 'featureOutputs', 'outputFeatures'].forEach((field) => addFeatureValues(itemRecord[field]));
    });
  };
  candidateNodes.forEach((node) => {
    const config = asRecord(node.config);
    asArray(config.indicators).forEach((item) => {
      const indicator = asRecord(item);
      const name = asString(indicator.name)?.toLowerCase();
      if (name && SUPPORTED_DECLARATIVE_INDICATORS.has(name)) {
        addFeatureValues(indicator.outputs);
      }
    });
    ['features', 'customFeatures', 'featureSpecs'].forEach((key) => addFeatureValues(config[key]));
    Object.keys(asRecord(config.derivedFeatures)).forEach((key) => {
      if (key.trim()) {
        features.add(key.trim());
      }
    });
  });
  return Array.from(features).sort();
};

const signalRuleIssueFixHint = (issue: StudioWorkflowValidationIssue): string => {
  switch (issue.code) {
    case 'signal_rule_dsl_missing_version':
      return 'Add config.version = "signal_rule_engine.dsl.v1".';
    case 'signal_rule_dsl_missing_entry_rules':
      return 'Add at least one enabled config.entryRules[] rule.';
    case 'signal_rule_dsl_missing_operator':
      return 'Add an operator to this rule, for example gt, lt, crosses_above, crosses_below, rising, or falling. The top-level config.version field does not need an operator.';
    case 'signal_rule_dsl_invalid_operator':
      return 'Replace the operator with a supported DSL operator such as gt, lt, crosses_above, crosses_below, rising, or falling.';
    case 'signal_rule_dsl_unknown_feature':
      return 'Use a feature emitted by the upstream indicator_pack, or add that feature to the indicator pack config.';
    case 'signal_rule_dsl_unknown_parameter':
      return 'Add the parameter under config.parameters, or update the parameter ref.';
    case 'signal_rule_dsl_invalid_operand':
      return 'Use a supported operand: feature, bar, constant, or parameter.';
    default:
      if (issue.path.includes('.version')) {
        return 'Set config.version to "signal_rule_engine.dsl.v1".';
      }
      if (issue.path.includes('.entryRules')) {
        return 'Review config.entryRules and make every enabled rule machine-readable.';
      }
      return 'Fix the field shown in path in the current workflow draft or create a new revision from this workflow.';
  }
};

const buildSignalRuleValidationToastMessage = (validation: StudioSignalRuleEngineValidateResponse): string => {
  if (validation.ok) {
    return `Signal rule DSL validation passed: ${validation.entryRuleCount} entry rule(s), ${validation.exitRuleCount} exit rule(s).`;
  }
  const issues = validation.issues.filter((issue) => issue.severity === 'error');
  const visibleIssues = issues.slice(0, 3);
  const details = visibleIssues.map((issue, index) => {
    const context = [issue.ruleId ? `rule=${issue.ruleId}` : null, issue.code ? `code=${issue.code}` : null]
      .filter(Boolean)
      .join(', ');
    return `${index + 1}. ${issue.path}${context ? ` (${context})` : ''}: ${issue.message} Fix: ${signalRuleIssueFixHint(issue)}`;
  });
  const remaining = issues.length > visibleIssues.length ? ` ${issues.length - visibleIssues.length} more issue(s) are listed in the node panel.` : '';
  return [
    `Signal rule DSL validation failed with ${issues.length} issue(s).${remaining}`,
    'Fix the current workflow draft/revision; rebuilding the whole workflow is only needed if this historical version is immutable.',
    ...details
  ].join('\n');
};

const humanizeTemplateKey = (value: string): string =>
  value
    .replace(/^ee_template\./, '')
    .replace(/^order_spec\./, '')
    .replace(/^risk_template\./, '')
    .replace(/[._-]+/g, ' ')
    .replace(/\brr\b/gi, 'RR')
    .replace(/\bee\b/gi, 'EE')
    .replace(/\b\w/g, (segment) => segment.toUpperCase());

const buildRuleTemplateDetail = (ruleId: string): TemplateHoverDetail => {
  const normalized = ruleId.replace(/\.(default|legacy)$/i, '');
  switch (normalized) {
    case 'time_window_gate':
      return {
        summary: 'Restricts entries to the intended trading session or allowed intraday windows.',
        goal: 'Keep the workflow active only during hours with expected liquidity and controllable volatility.',
        usage: 'Use when the strategy should skip lunch hours, overnight periods, or event-driven blackout windows.',
        strategyTypes: 'Intraday scalping, session breakout, futures day trading.'
      };
    case 'daily_trade_limit':
      return {
        summary: 'Caps the number of trades per day to prevent overtrading.',
        goal: 'Protect the strategy from churn, revenge trading behavior, and signal clustering.',
        usage: 'Use when entries can fire frequently and you want a hard daily activity budget.',
        strategyTypes: 'Scalping, mean reversion, high-frequency signal workflows.'
      };
    case 'market_close_protection':
      return {
        summary: 'Blocks new entries before the daily market break and flattens open positions closer to the break.',
        goal: 'Prevent holding positions into scheduled exchange downtime or low-liquidity maintenance windows.',
        usage: 'For MNQ-style futures, use New York 17:00 close, 60 minutes no-entry, and 30 minutes force-flatten.',
        strategyTypes: 'Intraday futures and stock workflows that should not carry exposure through market closures.'
      };
    case 'loss_streak_gate':
    case 'loss_streak_days':
      return {
        summary: 'Pauses or degrades trading after a sequence of losing outcomes.',
        goal: 'Reduce exposure during degraded market regimes or model drift periods.',
        usage: 'Use when the strategy needs a cooldown after repeated failed setups.',
        strategyTypes: 'Momentum, breakout, discretionary-assisted systematic strategies.'
      };
    case 'market_data_freshness_gate':
    case 'stale_quote_reject':
      return {
        summary: 'Blocks decisions when quotes or bars are too old for safe execution.',
        goal: 'Avoid sending orders from stale data snapshots or delayed feeds.',
        usage: 'Use for live and paper workflows that depend on tight timing and reliable market data.',
        strategyTypes: 'Scalping, news trading, fast intraday execution strategies.'
      };
    case 'trend_alignment_gate':
      return {
        summary: 'Requires lower timeframe entries to align with a higher timeframe trend filter.',
        goal: 'Reduce counter-trend trades and improve trade selection quality.',
        usage: 'Use when entries are tactical but must stay consistent with the broader market structure.',
        strategyTypes: 'Trend following, pullback continuation, breakout confirmation.'
      };
    case 'regime_filter_gate':
      return {
        summary: 'Only enables entries in market regimes the strategy is designed for.',
        goal: 'Keep the workflow out of volatility, trend, or liquidity states it does not handle well.',
        usage: 'Use when performance depends heavily on market state classification.',
        strategyTypes: 'Regime-aware momentum, vol-sensitive mean reversion, adaptive systems.'
      };
    case 'entry_location_gate':
      return {
        summary: 'Checks whether the entry appears at a preferred price location or structure zone.',
        goal: 'Improve entry quality by avoiding late or poorly positioned fills.',
        usage: 'Use when the setup must occur near VWAP, support/resistance, or breakout retest zones.',
        strategyTypes: 'Pullback entries, key-level retests, structured discretionary templates.'
      };
    case 'max_order_quantity':
      return {
        summary: 'Places a hard ceiling on single-order size.',
        goal: 'Prevent oversized tickets caused by config errors, leverage drift, or sudden sizing anomalies.',
        usage: 'Use as a universal execution guardrail even when position sizing is computed elsewhere.',
        strategyTypes: 'All live, paper, and simulated execution workflows.'
      };
    case 'max_notional':
    case 'max_risk_per_trade':
      return {
        summary: 'Limits exposure per trade by notional value or defined risk budget.',
        goal: 'Keep each trade inside the capital-at-risk policy for the workflow.',
        usage: 'Use when sizing is volatility-aware or multiple strategies share the same account.',
        strategyTypes: 'Portfolio-aware intraday, swing, and capital-constrained strategies.'
      };
    case 'slippage_guard':
    case 'limit_price_band':
    case 'duplicate_order_guard':
    case 'cooldown_after_order':
      return {
        summary: 'Adds execution safety checks before an order can be sent.',
        goal: 'Reduce avoidable execution mistakes, duplicate sends, and poor fills.',
        usage: 'Use when order quality matters as much as signal quality, especially in live mode.',
        strategyTypes: 'Live execution, fast intraday systems, automation with broker integration.'
      };
    case 'max_symbol_position':
    case 'max_strategy_exposure':
      return {
        summary: 'Constrains concurrent position count or exposure concentration.',
        goal: 'Prevent the workflow from accumulating more open risk than intended.',
        usage: 'Use when multiple signals can overlap or when symbol-level concentration must stay controlled.',
        strategyTypes: 'Multi-entry intraday, basket trading, portfolio workflows.'
      };
    case 'max_unrealized_loss':
    case 'max_position_age':
    case 'daily_max_loss':
    case 'max_drawdown':
    case 'max_margin_usage':
    case 'global_halt':
      return {
        summary: 'Applies an account, position, or session-level hard protection boundary.',
        goal: 'Force the workflow into a safe state before losses, duration, or leverage drift becomes unacceptable.',
        usage: 'Use as the last line of defense for runtime survival and operator trust.',
        strategyTypes: 'All production strategies; especially leveraged, multi-position, or long-running systems.'
      };
    default:
      return {
        summary: `${humanizeTemplateKey(normalized)} template.`,
        goal: 'Provide a reusable risk control building block for the workflow runtime.',
        usage: 'Use when you need a quick, standardized guardrail without hand-building every rule.',
        strategyTypes: 'General-purpose risk management across research, paper, and live strategies.'
      };
  }
};

const getRiskTemplateDetail = (templateId: string): TemplateHoverDetail => {
  if (templateId === 'risk_template.trend_guardrails') {
    return {
      summary: 'Combines freshness and multi-timeframe trend filters for cleaner entry selection.',
      goal: 'Block low-quality trades when market structure or feed quality is not supportive.',
      usage: 'Use as a starter policy for trend-following and momentum workflows that need better entry discipline.',
      strategyTypes: 'Trend following, breakout continuation, directional intraday futures.'
    };
  }
  if (templateId === 'risk_template.position_loss_controls') {
    return {
      summary: 'Adds unrealized loss and holding-time controls around open positions.',
      goal: 'Keep losing trades from expanding in size or lingering too long.',
      usage: 'Use when exits must be reinforced with protective runtime rules beyond signal logic.',
      strategyTypes: 'Mean reversion, pullback entries, discretionary-assisted systematic execution.'
    };
  }
  return buildRuleTemplateDetail(templateId);
};

const getEeTemplateDetail = (templateId: string): TemplateHoverDetail => {
  switch (templateId) {
    case 'hard_stop.fixed_points':
      return {
        summary: 'A protective hard stop measured as fixed points, percent of entry, or an ATR multiple.',
        goal: 'Define the initial 1R risk and force a full exit if price crosses that loss boundary.',
        usage: 'Use Fixed Points for a known invalidation distance, Percent for price-relative risk, or ATR Multiple for volatility-adjusted risk.',
        strategyTypes: 'Works for scalping, mean reversion, trend following, and breakout strategies when the mode matches the stop thesis.'
      };
    case 'hard_stop.atr_multiple':
      return {
        summary: 'A volatility-adjusted protective stop: initial stop distance = ATR * Value.',
        goal: 'Set the maximum tolerated adverse move and seed the trade’s 1R value used by RR, break-even, and trailing rules.',
        usage: 'Use when stop distance should adapt to current volatility. Wider ATR or larger Value gives trades more room but increases per-contract risk.',
        strategyTypes: 'Recommended for intraday futures, trend following, breakout, and pullback strategies with changing volatility.'
      };
    case 'time_stop.not_profitable':
      return {
        summary: 'A holding-time stop that exits only after the trade has failed to become profitable within the allowed bar count.',
        goal: 'Remove stale positions whose thesis did not work quickly enough, without interrupting trades already in profit.',
        usage: 'MaxHoldingBars is counted in the EE runtime timeframe. With an EE timeframe of 5m and value 8, the check starts after about 40 minutes.',
        strategyTypes: 'Useful for mean reversion, opening-range, and short-horizon intraday setups where time-in-trade is part of the edge.'
      };
    case 'max_unrealized_loss.points':
      return {
        summary: 'A hard cap on open-position loss measured from entry in points.',
        goal: 'Add a direct loss ceiling independent of ATR calculations or broker-side stop state.',
        usage: 'Use as a secondary guardrail when you want an absolute maximum loss even if other stop logic is unavailable or misconfigured.',
        strategyTypes: 'Useful for emergency containment, low-liquidity periods, or strategies with strict per-trade point loss limits.'
      };
    case 'stale_data.freeze_or_exit':
      return {
        summary: 'A market-data freshness guard that freezes or exits when the price feed is too old.',
        goal: 'Prevent exit decisions from relying on stale quotes or bars during feed delays.',
        usage: 'MaxDataAgeSeconds defines the allowed data age. Use freeze for conservative no-new-orders behavior, exit when stale data itself is dangerous.',
        strategyTypes: 'Recommended for fast intraday systems and live/paper deployments that depend on fresh market data.'
      };
    case 'take_profit.rr':
      return {
        summary: 'A full take-profit target expressed as reward-to-risk multiple.',
        goal: 'Exit when profit reaches RR * initial risk, where initial risk is seeded by the hard stop rule.',
        usage: 'If hard stop risk is 60 points and RR is 2, the target is 120 points from entry in the favorable direction.',
        strategyTypes: 'Use for strategies that prefer deterministic profit capture instead of letting every winner trail.'
      };
    case 'break_even.after_rr':
      return {
        summary: 'Moves the active stop toward entry after the trade reaches a configured RR threshold.',
        goal: 'Reduce or remove downside after the position has proven itself.',
        usage: 'ActivateAtRR depends on the hard stop’s initial 1R. Offset then places the stop just beyond entry by the chosen unit.',
        strategyTypes: 'Useful for trend and breakout systems that want to protect capital before trailing starts.'
      };
    case 'trailing_stop.atr':
      return {
        summary: 'A trailing stop that follows the favorable watermark by an ATR-based distance.',
        goal: 'Let winners run while continuously tightening risk after the trade reaches the activation RR.',
        usage: 'ActivateAtRR controls when trailing starts; AtrMultiple controls distance from high/low watermark; Monotonic prevents the stop from loosening.',
        strategyTypes: 'Best for trend continuation, breakout runners, and trades where profit should be protected without a fixed target.'
      };
    case 'profit_giveback.percent':
      return {
        summary: 'A profit-retention exit based on how much of maximum favorable excursion has been given back.',
        goal: 'Close the position when a winner gives back too much of its peak open profit.',
        usage: 'MinMfeAtrMultiple prevents activation before profit is meaningful; MaxGivebackPercent defines how much peak profit may be surrendered.',
        strategyTypes: 'Useful for runners, trend exhaustion, and strategies where reversals after peak profit should trigger exit.'
      };
    case 'reverse_signal.reduce_then_close':
      return {
        summary: 'A state rule for responding to a new signal in the opposite direction.',
        goal: 'Avoid holding against the strategy’s latest directional signal by reducing or closing the current position.',
        usage: 'Use when reverse signals should manage existing exposure before any new opposite-side entry is considered.',
        strategyTypes: 'Relevant for always-in-market, trend-following, and signal-flip workflows.'
      };
    case 'emergency_exit.engine_or_order_error':
      return {
        summary: 'An emergency rule for runtime, exit-engine, or order-routing failures.',
        goal: 'Provide a final defensive exit path when normal decision or execution flow becomes unreliable.',
        usage: 'Enable only when forced liquidation is preferable to staying exposed during engine or broker/order errors.',
        strategyTypes: 'Recommended for live/paper systems where unmanaged open exposure is the larger risk.'
      };
    case 'ee_template.scalping_fixed_rr':
      return {
        summary: 'Fixed stop / target profile with a short holding window for quick trades.',
        goal: 'Lock in disciplined risk-reward handling for fast intraday setups.',
        usage: 'Use when the strategy exits quickly and values deterministic stop and take-profit behavior.',
        strategyTypes: 'Scalping, fast momentum, short-duration futures strategies.'
      };
    case 'ee_template.intraday_trend_atr_trailing':
      return {
        summary: 'ATR-based stop logic with break-even and trailing management for runners.',
        goal: 'Let strong intraday trends extend while progressively reducing downside.',
        usage: 'Use when the strategy expects trend continuation and wants adaptive exit distance.',
        strategyTypes: 'Intraday trend following, breakout continuation, pullback continuation.'
      };
    case 'ee_template.breakout_partial_profit':
      return {
        summary: 'Stages partial profit-taking before handing the remainder to a trailing stop.',
        goal: 'Secure early gains without fully giving up larger breakout moves.',
        usage: 'Use when breakouts can trend but still benefit from scaling out in steps.',
        strategyTypes: 'Breakout, momentum ignition, opening range expansion.'
      };
    case 'ee_template.mean_reversion_time_stop':
      return {
        summary: 'Uses a compact reward target plus time-based decay control.',
        goal: 'Exit quickly if price does not mean-revert within the expected window.',
        usage: 'Use when edge comes from fast snapbacks rather than long trend persistence.',
        strategyTypes: 'Mean reversion, fade setups, short-horizon pullback trades.'
      };
    case 'ee_template.news_event_emergency':
      return {
        summary: 'Adds emergency protection for disorderly data, execution, or news-driven conditions.',
        goal: 'Force defensive exits when market behavior becomes abnormal or infrastructure becomes unreliable.',
        usage: 'Use in volatile sessions or strategies exposed to headline shocks and execution risk.',
        strategyTypes: 'News-sensitive strategies, fast futures trading, high-volatility event sessions.'
      };
    case 'ee_template.default_layered':
      return {
        summary: 'A balanced layered EE starting point with explicit risk, profit, and state sections.',
        goal: 'Provide a clear baseline structure before specializing exit behavior.',
        usage: 'Use when you want a neutral template that is easy to inspect and customize.',
        strategyTypes: 'General-purpose research, paper, and live strategy design.'
      };
    default:
      return {
        summary: `${humanizeTemplateKey(templateId)} exit template.`,
        goal: 'Package a reusable combination of risk and profit rules into one EE template.',
        usage: 'Use when you want to apply a tested exit structure instead of assembling rules manually.',
        strategyTypes: 'Reusable across most systematic strategy families.'
      };
  }
};

const getEeRuleParamDetail = (ruleId: string | undefined, paramKey: string): TemplateHoverDetail => {
  const key = `${ruleId ?? 'generic'}:${paramKey}`;
  const details: Record<string, TemplateHoverDetail> = {
    'hard_stop.fixed_points:mode': {
      summary: 'Calculation mode for the hard stop.',
      goal: 'Controls whether Value is interpreted as fixed points, percent of entry, or ATR multiple.',
      usage: 'Risk Reward is intentionally not offered for hard stops because RR derives profit targets from stop risk; it does not define stop distance.',
      strategyTypes: 'Use Fixed Points for structural stops, Percent for price-relative stops, and ATR Multiple for volatility-adjusted stops.'
    },
    'hard_stop.fixed_points:value': {
      summary: 'Stop distance or multiplier for the selected mode.',
      goal: 'Fixed Points uses points from entry; Percent uses entry price * Value; ATR Multiple uses ATR * Value.',
      usage: 'This value becomes initialRiskPoints, so RR targets and break-even activation are calculated from it.',
      strategyTypes: 'Set from the strategy’s invalidation distance, volatility, or percentage risk budget.'
    },
    'hard_stop.fixed_points:unit': {
      summary: 'Measurement unit for the selected hard-stop mode.',
      goal: 'Defines how Value should be interpreted by the exit engine.',
      usage: 'Fixed Points supports points or percent. ATR Multiple locks Unit to ATR. Ticks and Currency are not offered because the current runners do not resolve tick size or contract value in this hard-stop rule.',
      strategyTypes: 'Keep aligned with Mode so local runtime, cloud runner, and summaries agree.'
    },
    'hard_stop.fixed_points:atrPeriod': {
      summary: 'Number of bars used to calculate ATR for the hard stop.',
      goal: 'Controls how quickly ATR stop distance adapts to volatility changes.',
      usage: 'Only used when Mode is ATR Multiple. The period is measured on the configured ATR timeframe.',
      strategyTypes: 'Default 14. Shorter periods react faster; longer periods are smoother.'
    },
    'hard_stop.fixed_points:timeframe': {
      summary: 'Timeframe used to calculate ATR for the hard stop.',
      goal: 'Binds the ATR period to a concrete bar interval.',
      usage: 'Only used when Mode is ATR Multiple. Defaults to the workflow/EE runtime primary timeframe.',
      strategyTypes: 'Keep aligned with the workflow primary timeframe unless the stop intentionally uses another subscribed bar interval.'
    },
    'hard_stop.fixed_points:orderType': {
      summary: 'Order instruction requested when the hard stop needs to close the position.',
      goal: 'Controls whether the risk exit prioritizes immediacy or price control.',
      usage: 'Stop Market is appropriate for protective exits because crossing the threshold means risk has already been breached.',
      strategyTypes: 'Use stricter order types only after reviewing broker support and slippage behavior.'
    },
    'hard_stop.atr_multiple:mode': {
      summary: 'Calculation mode for the hard stop.',
      goal: 'Tells the engine to derive stop distance from ATR rather than fixed points.',
      usage: 'Atr Multiple means stop distance = ATR * Value. Changing mode without matching parameters can make the stop ineffective.',
      strategyTypes: 'Use atr_multiple when volatility-adjusted stops are required.'
    },
    'hard_stop.atr_multiple:value': {
      summary: 'ATR multiplier used to calculate the initial hard stop distance.',
      goal: 'Defines initial 1R: risk points = current ATR * Value.',
      usage: 'With ATR 60.75 and Value 1.5, 1R is 91.125 points. Profit RR, break-even, and trailing activation all reference that 1R.',
      strategyTypes: 'Lower values exit faster; higher values reduce noise exits but increase per-trade risk.'
    },
    'hard_stop.atr_multiple:atrPeriod': {
      summary: 'Number of bars used to calculate ATR for the hard stop.',
      goal: 'Controls how quickly stop distance adapts to volatility changes.',
      usage: 'The period is measured on the EE runtime timeframe. On 5m EE, period 14 uses roughly the last 70 minutes of bars.',
      strategyTypes: 'Shorter periods react faster; longer periods are smoother and less jumpy.'
    },
    'hard_stop.atr_multiple:unit': {
      summary: 'Unit used for the hard stop value.',
      goal: 'Confirms that Value is interpreted as an ATR multiple.',
      usage: 'Keep Unit as ATR for this rule. Fixed point stops should use Hard stop points.',
      strategyTypes: 'Use ATR when instrument volatility changes materially across sessions.'
    },
    'hard_stop.atr_multiple:orderType': {
      summary: 'Order instruction requested for a hard-stop breach.',
      goal: 'Defines the closing order style once price crosses the protective threshold.',
      usage: 'Stop Market prioritizes getting flat after the risk boundary is crossed. It may slip during fast moves.',
      strategyTypes: 'Prefer protective immediacy unless the strategy explicitly requires bounded limit exits.'
    },
    'time_stop.not_profitable:maxHoldingBars': {
      summary: 'Maximum number of EE timeframe bars to hold a non-profitable position.',
      goal: 'Starts the time-stop check after this many bars have elapsed.',
      usage: 'The clock uses runtime timeframe. For 5m EE, 8 bars is about 40 minutes. It exits only if the trade is not profitable when checked.',
      strategyTypes: 'Use lower values for quick mean-reversion setups; higher values for slower trend setups.'
    },
    'time_stop.not_profitable:onlyWhenNotProfitable': {
      summary: 'Limits the time stop to trades that are flat or losing.',
      goal: 'Avoid closing trades that are already working simply because the time limit was reached.',
      usage: 'Keep enabled when time is only a failure signal. Disable only if every position must be closed by age regardless of PnL.',
      strategyTypes: 'Usually enabled for trend and breakout systems.'
    },
    'time_stop.not_profitable:action': {
      summary: 'Action taken when the time-stop condition is met.',
      goal: 'Defines whether the rule closes the current position or takes a softer action.',
      usage: 'Exit Position closes the full open position after MaxHoldingBars when the trade is not profitable.',
      strategyTypes: 'Use full exit when stale losing trades should not remain exposed.'
    },
    'max_unrealized_loss.points:value': {
      summary: 'Maximum open loss allowed in points before forcing an exit.',
      goal: 'Caps loss directly from current unrealized PnL, independent of ATR stop placement.',
      usage: 'Use as a secondary absolute safety limit. It should usually be wider than the intended normal stop to avoid duplicate triggers.',
      strategyTypes: 'Useful for emergency containment and strategies with hard point-loss budgets.'
    },
    'max_unrealized_loss.points:unit': {
      summary: 'Measurement unit for the open-loss cap.',
      goal: 'Defines how the Value threshold is interpreted.',
      usage: 'Use points for this rule. Currency-based caps should be implemented in risk policy rather than this EE rule.',
      strategyTypes: 'Keep consistent with the instrument’s point value and tick size.'
    },
    'max_unrealized_loss.points:action': {
      summary: 'Action taken when unrealized loss breaches the cap.',
      goal: 'Determines the consequence of exceeding the maximum open loss.',
      usage: 'Exit Position closes the full position. Use only when a breach should always flatten exposure.',
      strategyTypes: 'Recommended for strict per-trade loss containment.'
    },
    'stale_data.freeze_or_exit:maxDataAgeSeconds': {
      summary: 'Maximum allowed age of the market data used for EE decisions.',
      goal: 'Prevents the engine from acting on old prices or bars.',
      usage: 'Short values are safer for fast strategies but may freeze/exit more often during feed delays.',
      strategyTypes: 'Use tighter thresholds for intraday futures; looser thresholds for slower workflows.'
    },
    'stale_data.freeze_or_exit:action': {
      summary: 'Response when market data is stale.',
      goal: 'Chooses between stopping new EE actions and closing exposure.',
      usage: 'Freeze is conservative when stale data makes exits unreliable; exit is defensive when being exposed without fresh data is worse.',
      strategyTypes: 'Choose based on whether stale data or open exposure is the larger risk.'
    },
    'take_profit.rr:mode': {
      summary: 'Take-profit calculation mode.',
      goal: 'Risk Reward means the target is derived from the initial hard-stop risk.',
      usage: 'Keep this aligned with RR. The rule needs initialRiskPoints from a hard stop or explicit initial risk.',
      strategyTypes: 'Use risk_reward for payoff-ratio based exits.'
    },
    'take_profit.rr:rr': {
      summary: 'Reward-to-risk multiple for the profit target.',
      goal: 'Defines target profit distance as RR * initialRiskPoints.',
      usage: 'If hard stop risk is 91.125 points and RR is 2, the target is 182.25 favorable points from entry.',
      strategyTypes: 'Higher RR lowers hit rate but increases payoff per winner.'
    },
    'take_profit.rr:action': {
      summary: 'Action when the RR target is reached.',
      goal: 'Determines whether the rule fully exits or performs another profit action.',
      usage: 'Exit Position closes the whole position at the RR threshold. For staged exits, use partial take-profit rules instead.',
      strategyTypes: 'Use full exit for deterministic target-taking strategies.'
    },
    'take_profit.rr:orderType': {
      summary: 'Order type requested for the take-profit exit.',
      goal: 'Balances fill urgency and price control at the profit target.',
      usage: 'Limit preserves target price discipline; Market exits faster but may give up some target price.',
      strategyTypes: 'Use Limit for planned targets, Market when fast exit is more important.'
    },
    'break_even.after_rr:activateAtRR': {
      summary: 'RR threshold that activates break-even protection.',
      goal: 'Waits until the trade has moved far enough in favor before moving the stop near entry.',
      usage: 'At 1.0, activation occurs once open profit equals the initial hard-stop risk. This depends on hard stop 1R.',
      strategyTypes: 'Use around 1.0-1.5 for many intraday systems.'
    },
    'break_even.after_rr:offset': {
      summary: 'Distance from entry used for the break-even stop.',
      goal: 'Places the new stop slightly beyond entry instead of exactly at entry.',
      usage: 'For longs, stop = entry + Offset; for shorts, stop = entry - Offset. Unit controls whether Offset means points or another unit.',
      strategyTypes: 'Use small positive offsets to cover fees/slippage without stopping too tightly.'
    },
    'break_even.after_rr:unit': {
      summary: 'Unit used for the break-even Offset.',
      goal: 'Defines how far beyond entry the protected stop should move.',
      usage: 'Use points for direct price distance. ATR units make the offset volatility-based if supported by runtime logic.',
      strategyTypes: 'Points are easier to reason about for futures tick-size based strategies.'
    },
    'break_even.after_rr:onceOnly': {
      summary: 'Whether break-even should move the stop only once.',
      goal: 'Prevents repeated break-even updates from competing with trailing-stop updates.',
      usage: 'Keep enabled when break-even is just a handoff step before trailing. Disable only when repeated recalculation is intentional.',
      strategyTypes: 'Usually enabled when Trailing ATR is also active.'
    },
    'trailing_stop.atr:activateAtRR': {
      summary: 'RR threshold that starts ATR trailing.',
      goal: 'Prevents the trailing stop from activating before the trade has enough open profit.',
      usage: 'At 1.0, trailing starts once profit reaches 1R from the hard stop. It usually pairs with break-even at the same or lower RR.',
      strategyTypes: 'Set lower for aggressive protection, higher for trend systems that need more room.'
    },
    'trailing_stop.atr:atrMultiple': {
      summary: 'ATR distance between the favorable watermark and the trailing stop.',
      goal: 'Controls how tightly the stop follows the best price seen since entry.',
      usage: 'For shorts, stop = lowest price since entry + ATR * AtrMultiple. For longs, stop = highest price since entry - ATR * AtrMultiple.',
      strategyTypes: 'Lower values protect profit faster; higher values tolerate deeper pullbacks.'
    },
    'trailing_stop.atr:monotonic': {
      summary: 'Prevents the trailing stop from moving in a worse direction.',
      goal: 'Ensures profit-layer rules can only tighten risk, not loosen the current protective stop.',
      usage: 'Keep enabled. For longs the stop can only rise; for shorts it can only fall.',
      strategyTypes: 'Recommended for all live/paper trailing-stop configurations.'
    },
    'profit_giveback.percent:maxGivebackPercent': {
      summary: 'Maximum share of peak open profit that may be given back before exit.',
      goal: 'Turns maximum favorable excursion into a profit-retention threshold.',
      usage: 'With 100 points MFE and 35%, the position exits if current profit falls to 65 points or less, after MinMfeAtrMultiple is satisfied.',
      strategyTypes: 'Lower values exit winners sooner; higher values allow more pullback.'
    },
    'profit_giveback.percent:minMfeAtrMultiple': {
      summary: 'Minimum MFE required before giveback logic can activate.',
      goal: 'Prevents tiny early profits from triggering giveback exits.',
      usage: 'Value 1 means the trade must first reach at least 1 ATR of favorable movement before MaxGivebackPercent is considered.',
      strategyTypes: 'Increase for noisy instruments or strategies that need larger moves before protecting profit.'
    },
    'profit_giveback.percent:action': {
      summary: 'Action when the giveback threshold is breached.',
      goal: 'Defines the response after a winner gives back too much open profit.',
      usage: 'Exit Position closes the full position. Use with trailing ATR when you want both stop tightening and peak-profit protection.',
      strategyTypes: 'Useful for runners and trend exhaustion exits.'
    },
    'reverse_signal.reduce_then_close:policy': {
      summary: 'Policy for handling opposite-direction signals while a position is open.',
      goal: 'Determines whether the engine reduces exposure before allowing a direction flip.',
      usage: 'Reduce then close means existing exposure is handled before a new opposite-side position is considered.',
      strategyTypes: 'Use for workflows where signal reversal should not stack opposite exposure.'
    },
    'emergency_exit.engine_or_order_error:action': {
      summary: 'Action to take when emergency runtime or order errors occur.',
      goal: 'Defines the final defensive response when normal EE/order handling is unreliable.',
      usage: 'Exit Position flattens exposure. Enable only after reviewing the operational risk of forced exits.',
      strategyTypes: 'Use for live/paper workflows where unmanaged exposure is unacceptable.'
    }
  };
  return details[key] ?? {
    summary: `${humanizeTemplateKey(paramKey)} parameter.`,
    goal: 'Controls part of the selected runtime rule behavior.',
    usage: 'Set this together with the other parameters in the same rule; changing one field can change when the rule activates or how aggressively it exits.',
    strategyTypes: 'Review in the context of the selected rule and instrument volatility.'
  };
};

const getOrderTemplateDetail = (templateId: string): TemplateHoverDetail => {
  switch (templateId) {
    case 'order_spec.direct_limit':
      return {
        summary: 'Places direct limit orders with straightforward price logic and strict fallback behavior.',
        goal: 'Keep execution precise and transparent when you know the acceptable limit price behavior.',
        usage: 'Use when price control is more important than fill urgency.',
        strategyTypes: 'Swing entries, patient intraday execution, liquid instruments.'
      };
    case 'order_spec.marketable_limit':
      return {
        summary: 'Leans toward faster fills while still staying inside a bounded limit price.',
        goal: 'Improve fill probability without switching to fully unbounded market orders.',
        usage: 'Use when execution speed matters but slippage still needs a hard cap.',
        strategyTypes: 'Momentum, breakout, reactive intraday strategies.'
      };
    case 'order_spec.passive_maker':
      return {
        summary: 'Starts passively to seek better price improvement and lower fill aggressiveness.',
        goal: 'Reduce taker-style slippage and enter with more patience.',
        usage: 'Use when the workflow can tolerate missed fills in exchange for better average entry price.',
        strategyTypes: 'Mean reversion, liquidity-sensitive entries, maker-style execution.'
      };
    default:
      return {
        summary: `${humanizeTemplateKey(templateId)} order template.`,
        goal: 'Provide a reusable order routing and guard configuration.',
        usage: 'Use when you want consistent entry and exit execution behavior across workflows.',
        strategyTypes: 'General-purpose research, paper, and replay execution.'
      };
  }
};

const simulationTypeStrategyTypes = (simulationType: string | null): string => {
  switch (simulationType) {
    case 'HISTORICAL_REPLAY':
      return 'Research validation, deterministic backtest-like replay, parameter calibration.';
    case 'COUNTERFACTUAL_BATCH':
      return 'Scenario comparison, what-if analysis, strategy sensitivity studies.';
    default:
      return 'Reusable across research, paper, and simulation-oriented strategy workflows.';
  }
};

const getSimulationTemplateDetail = (
  templateId: string,
  label: string,
  config?: Record<string, unknown>
): TemplateHoverDetail => {
  const profiles = asArray(config?.profiles);
  const firstProfile = profiles[0] ?? {};
  const simulationType = asString(firstProfile.simulationType) ?? asString(config?.simulationType);
  if (templateId === 'simulation_template.historical_replay') {
    return {
      summary: 'Builds a historical replay profile tied to the workflow subscriptions.',
      goal: 'Validate the workflow on past market data with consistent execution assumptions.',
      usage: 'Use when you want a fast baseline replay profile without manually wiring data and execution models.',
      strategyTypes: simulationTypeStrategyTypes('HISTORICAL_REPLAY')
    };
  }
  if (templateId === 'simulation_template.counterfactual') {
    return {
      summary: 'Creates a counterfactual batch profile for parameter and outcome comparisons.',
      goal: 'Evaluate alternative assumptions and sensitivity across historical scenarios.',
      usage: 'Use when exploring slippage, exit template, or execution-model what-if outcomes.',
      strategyTypes: simulationTypeStrategyTypes('COUNTERFACTUAL_BATCH')
    };
  }
  const description =
    asString(config?.description) ??
    asString(config?.summary) ??
    `${label} backend template managed by the simulation service.`;
  return {
    summary: description,
    goal: 'Apply a reusable simulation setup maintained by the backend template library.',
    usage: simulationType
      ? `Use when you want to bootstrap a ${simulationType} profile and then fine-tune its parameters in the editor.`
      : 'Use when you want to start from a backend-provided simulation profile instead of configuring everything manually.',
    strategyTypes: simulationTypeStrategyTypes(simulationType)
  };
};

function TooltipInfoCard({
  label,
  detail,
  kind
}: {
  label: string;
  detail: TemplateHoverDetail;
  kind: 'template' | 'field';
}) {
  return (
    <>
      <strong className={styles.templateInfoTitle}>{label}</strong>
      <span className={styles.templateInfoSummary}>{detail.summary}</span>
      <span className={styles.templateInfoSection}>
        <span className={styles.templateInfoLabel}>{kind === 'template' ? 'Goal' : 'Meaning'}</span>
        <span>{detail.goal}</span>
      </span>
      <span className={styles.templateInfoSection}>
        <span className={styles.templateInfoLabel}>Use</span>
        <span>{detail.usage}</span>
      </span>
      <span className={styles.templateInfoSection}>
        <span className={styles.templateInfoLabel}>{kind === 'template' ? 'Best For' : 'Suggested'}</span>
        <span>{detail.strategyTypes}</span>
      </span>
    </>
  );
}

function TooltipPortal({
  anchorRef,
  visible,
  label,
  detail,
  kind,
  width
}: {
  anchorRef: React.RefObject<HTMLElement>;
  visible: boolean;
  label: string;
  detail: TemplateHoverDetail;
  kind: 'template' | 'field';
  width: number;
}) {
  const cardRef = useRef<HTMLSpanElement | null>(null);
  const [style, setStyle] = useState<CSSProperties | null>(null);

  const updatePosition = useCallback(() => {
    const anchor = anchorRef.current;
    if (!anchor || typeof window === 'undefined') {
      return;
    }
    const rect = anchor.getBoundingClientRect();
    const margin = 16;
    const gap = 10;
    const cardWidth = Math.min(width, Math.max(240, window.innerWidth - margin * 2));
    const measuredHeight = cardRef.current?.offsetHeight ?? 260;
    let left = rect.left;
    if (left + cardWidth > window.innerWidth - margin) {
      left = window.innerWidth - margin - cardWidth;
    }
    left = Math.max(margin, left);
    let top = rect.bottom + gap;
    let placement: 'top' | 'bottom' = 'bottom';
    if (top + measuredHeight > window.innerHeight - margin) {
      top = rect.top - measuredHeight - gap;
      placement = 'top';
    }
    if (top < margin) {
      top = margin;
    }
    setStyle({
      position: 'fixed',
      top,
      left,
      width: cardWidth,
      ['--tooltip-arrow-left' as string]: `${Math.min(Math.max(rect.left + 18 - left, 16), cardWidth - 16)}px`
    } as CSSProperties & Record<string, string | number>);
    if (cardRef.current) {
      cardRef.current.dataset.placement = placement;
    }
  }, [anchorRef, width]);

  useEffect(() => {
    if (!visible) {
      setStyle(null);
      return;
    }
    updatePosition();
    const raf = window.requestAnimationFrame(updatePosition);
    window.addEventListener('resize', updatePosition);
    window.addEventListener('scroll', updatePosition, true);
    return () => {
      window.cancelAnimationFrame(raf);
      window.removeEventListener('resize', updatePosition);
      window.removeEventListener('scroll', updatePosition, true);
    };
  }, [updatePosition, visible]);

  if (!visible || typeof document === 'undefined') {
    return null;
  }
  return createPortal(
    <span
      ref={cardRef}
      className={styles.templateInfoCard}
      role="tooltip"
      aria-label={`${label} ${kind} description`}
      style={style ?? { position: 'fixed', visibility: 'hidden', width }}
    >
      <TooltipInfoCard label={label} detail={detail} kind={kind} />
    </span>
    , document.body
  );
}

function TemplateInfoWrap({
  label,
  detail,
  children
}: {
  label: string;
  detail: TemplateHoverDetail;
  children: ReactNode;
}) {
  const anchorRef = useRef<HTMLSpanElement | null>(null);
  const [visible, setVisible] = useState(false);
  const show = () => setVisible(true);
  const hide = () => setVisible(false);
  return (
    <span
      ref={anchorRef}
      className={styles.templateInfoAnchor}
      onMouseEnter={show}
      onMouseLeave={hide}
      onFocus={show}
      onBlur={hide}
    >
      {children}
      <TooltipPortal anchorRef={anchorRef} visible={visible} label={label} detail={detail} kind="template" width={320} />
    </span>
  );
}

function FieldInfoWrap({
  label,
  detail,
  children
}: {
  label: string;
  detail: TemplateHoverDetail;
  children: ReactNode;
}) {
  const anchorRef = useRef<HTMLLabelElement | null>(null);
  const [visible, setVisible] = useState(false);
  const show = () => setVisible(true);
  const hide = () => setVisible(false);
  return (
    <label
      ref={anchorRef}
      className={styles.fieldInfoAnchor}
      onMouseEnter={show}
      onMouseLeave={hide}
      onFocus={show}
      onBlur={hide}
    >
      {children}
      <TooltipPortal anchorRef={anchorRef} visible={visible} label={label} detail={detail} kind="field" width={360} />
    </label>
  );
}

const getSpecFieldDetail = (fieldId: string): TemplateHoverDetail => {
  const details: Record<string, TemplateHoverDetail> = {
    'risk.id': {
      summary: 'Stable identifier for this risk policy block.',
      goal: 'Helps distinguish different risk configurations when publishing, importing, or reviewing versions.',
      usage: 'Use a short namespace-like value that describes the policy intent.',
      strategyTypes: 'Example: risk.minimal_guardrails, risk.trend_guardrails, risk.position_loss_controls.'
    },
    'risk.mode': {
      summary: 'Controls how strategy-level and legacy or asset-level risk rules are arbitrated.',
      goal: 'Defines which rule source should be evaluated first when multiple rule layers exist.',
      usage: 'Keep strategy_first for SPEC strategies so workflow-specific rules stay authoritative.',
      strategyTypes: 'Recommended: strategy_first for new SPEC workflows; legacy_first only for migration.'
    },
    'risk.dailyMaxLoss': {
      summary: 'Maximum realized or account-level daily loss allowed before trading should stop.',
      goal: 'Protects the account from continuing to trade after the daily loss budget is consumed.',
      usage: 'Set from account risk budget, instrument volatility, and expected daily trade count.',
      strategyTypes: 'Suggested: paper small accounts 200-500; larger accounts 0.5%-1.0% of daily risk capital.'
    },
    'risk.maxSymbolPosition': {
      summary: 'Maximum allowed position quantity for one symbol.',
      goal: 'Prevents repeated same-direction entries from increasing one instrument beyond the intended size.',
      usage: 'Template defaults set futures to 2 contracts and stocks to 100 shares.',
      strategyTypes: 'Suggested: 2 for futures workflows; 100 for stock workflows unless the strategy explicitly scales differently.'
    },
    'risk.maxRiskPerTrade': {
      summary: 'Maximum allowed risk budget for one trade.',
      goal: 'Caps the loss exposure of each individual entry before the order is accepted.',
      usage: 'Use when sizing comes from stop distance or account risk controls.',
      strategyTypes: 'Suggested: 0.25%-1.0% of account risk capital, or a fixed paper-trading amount.'
    },
    'risk.maxTradesPerDay': {
      summary: 'Maximum number of entries allowed during one trading day.',
      goal: 'Prevents overtrading when signals cluster or market conditions deteriorate.',
      usage: 'Set lower for high-conviction strategies and higher only for tested scalping systems.',
      strategyTypes: 'Suggested: 3-8 for discretionary-style intraday workflows; 10+ only after backtest support.'
    },
    'ee.id': {
      summary: 'Stable identifier for this Exit Engine configuration.',
      goal: 'Makes exit policy changes traceable across workflow versions and deployments.',
      usage: 'Use a short name that describes the exit pattern.',
      strategyTypes: 'Example: ee.scalping_fixed_rr, ee.atr_trailing, ee.breakout_partial.'
    },
    'ee.scope': {
      summary: 'Position scope used by the Exit Engine when evaluating exits.',
      goal: 'Determines whether rules apply to one strategy position, the whole strategy, or asset-level fallback.',
      usage: 'Use strategy_position for SPEC strategy runtime unless you intentionally manage broader exposure.',
      strategyTypes: 'Recommended: strategy_position for most workflows.'
    },
    'ee.timeframe': {
      summary: 'Bar timeframe used for Exit Engine evaluation.',
      goal: 'Controls how often stop, profit, and state rules update.',
      usage: 'Match the primary execution timeframe or the timeframe used by trailing logic.',
      strategyTypes: 'Suggested: 1m for scalping, 5m for intraday trend, 15m+ for slower systems.'
    },
    'ee.hardStop': {
      summary: 'Distance or multiple used by the hard stop rule.',
      goal: 'Defines the maximum adverse move tolerated before forcing an exit.',
      usage: 'For fixed points, use instrument tick/volatility knowledge; for ATR, use volatility-adjusted distance.',
      strategyTypes: 'Suggested: 8-20 points for MNQ-style fixed stops, or 1.5-2.5 ATR for adaptive stops.'
    },
    'ee.takeProfitRR': {
      summary: 'Reward-to-risk target for full take-profit exits.',
      goal: 'Defines where profit exits should trigger relative to initial risk.',
      usage: 'Set above 1.0 when the strategy relies on asymmetric payoff.',
      strategyTypes: 'Suggested: 1.2-2.0 for mean reversion; 1.5-3.0 for trend or breakout systems.'
    },
    'ee.breakEvenRR': {
      summary: 'Reward-to-risk threshold that moves stop logic to break-even.',
      goal: 'Reduces downside after the trade has moved far enough in favor.',
      usage: 'Avoid values too low, or normal noise may stop trades prematurely.',
      strategyTypes: 'Suggested: 1.0-1.5 RR for most intraday strategies.'
    },
    'order.id': {
      summary: 'Stable identifier for this order execution spec.',
      goal: 'Keeps entry, exit, and risk guard behavior traceable across versions.',
      usage: 'Use a descriptive namespace-like value for execution style.',
      strategyTypes: 'Example: order_spec.direct_limit, order_spec.marketable_limit.'
    },
    'order.type': {
      summary: 'Order spec family used by the runtime.',
      goal: 'Selects the schema and execution model for order generation.',
      usage: 'Keep NON_OPTION_ORDER_SPEC for futures/equity-style non-option orders.',
      strategyTypes: 'Recommended: NON_OPTION_ORDER_SPEC unless options-specific execution is added.'
    },
    'order.entryMode': {
      summary: 'Execution style for entry orders.',
      goal: 'Balances fill probability against price control when entering a trade.',
      usage: 'Use marketable limit for urgency, passive limit for patience, direct limit for strict control.',
      strategyTypes: 'Suggested: MARKETABLE_LIMIT for breakouts; DIRECT_LIMIT/PASSIVE_LIMIT for patient entries.'
    },
    'order.exitMode': {
      summary: 'Execution style for exit orders.',
      goal: 'Controls how the runtime sends protective and profit-taking orders.',
      usage: 'Use stricter exits when price control matters and marketable exits when risk reduction is urgent.',
      strategyTypes: 'Suggested: DIRECT_LIMIT for normal exits; MARKETABLE_LIMIT for urgent risk exits.'
    },
    'order.maxSlippageTicks': {
      summary: 'Maximum tolerated slippage in ticks before rejecting or repricing.',
      goal: 'Prevents fills that are too far from the intended execution price.',
      usage: 'Decimals are allowed. Actual price tolerance is MaxSlippageTicks * Tick size, so keep Tick size aligned with the symbol.',
      strategyTypes: 'Suggested tick size: futures contract increment; equities/ETFs usually 0.01; crypto/FX often 0.001 or smaller based on price.'
    },
    'order.tickSize': {
      summary: 'Minimum price increment represented by one tick for this symbol.',
      goal: 'Converts tick-based execution settings into actual price offsets.',
      usage: 'Use the contract or venue tick size. MNQ/NQ/ES commonly use 0.25; many equities use 0.01; low-priced or FX/crypto symbols may use 0.001 or smaller.',
      strategyTypes: 'Review when changing symbols, asset class, exchange, or when paper account quotes show a finer price grid.'
    },
    'order.rejectStaleQuoteSeconds': {
      summary: 'Maximum quote age allowed before rejecting an order.',
      goal: 'Avoids sending orders using stale market data.',
      usage: 'Set tighter values for fast strategies and looser values for slow historical replay.',
      strategyTypes: 'Suggested: 3-10 seconds for paper intraday execution.'
    },
    'order.limitFormula': {
      summary: 'Price reference used when generating limit prices.',
      goal: 'Controls whether orders reference last price, bid/ask midpoint, or best bid/offer.',
      usage: 'Use mid-price for marketable limits and best bid/offer for passive maker behavior.',
      strategyTypes: 'Suggested: bid_ask_mid for urgent entries; best_bid_or_offer for passive execution.'
    },
    'order.fallback': {
      summary: 'Fallback behavior when the preferred order cannot be priced or filled.',
      goal: 'Defines whether the runtime rejects, reprices once, or stops trying.',
      usage: 'Use reject for strict price control and reprice once when fill probability matters.',
      strategyTypes: 'Suggested: REJECT_IF_NO_PRICE for research; REPRICE_ONCE for controlled paper execution.'
    },
    'order.orderType': {
      summary: 'Default order type for generated orders.',
      goal: 'Controls the base execution instruction sent by the runtime.',
      usage: 'Keep market only for simulation or paper-safe flows after manual review.',
      strategyTypes: 'Suggested: limit for price-sensitive flows; market for replay-only assumptions.'
    },
    'order.timeInForce': {
      summary: 'Default time-in-force applied to generated orders.',
      goal: 'Limits how long submitted orders remain active.',
      usage: 'DAY is suitable for most intraday workflows; shorter policies require broker/runtime support.',
      strategyTypes: 'Recommended: DAY for current futures and equity research workflows.'
    },
    'order.allowLiveOrders': {
      summary: 'Legacy compatibility flag; local workflows should keep it disabled.',
      goal: 'Keeps Strategy Studio focused on research, backtests, simulations, and paper account review.',
      usage: 'Leave disabled for local Strategy Studio workflows.',
      strategyTypes: 'Recommended: disabled for Strategy Studio draft workflows.'
    },
    'order.requiresHumanReview': {
      summary: 'Requires manual approval before runtime order submission.',
      goal: 'Adds a safety gate for workflows that are not fully automated.',
      usage: 'Enable while researching or when changing risk, exit, or sizing behavior.',
      strategyTypes: 'Recommended: enabled for new or recently modified workflows.'
    },
    'order.exitProtectionEnabled': {
      summary: 'Enables the common Order Runner exit-protection flow.',
      goal: 'Lets research, backtest, paper, and simulation runtimes interpret the same stop-exit execution contract.',
      usage: 'Enable when EE stop exits should be converted into managed MKT/LMT execution plans.',
      strategyTypes: 'Recommended for paper futures workflows that cannot use broker-side stop orders.'
    },
    'order.preExitTicks': {
      summary: 'Number of ticks before the target stop where the runner starts exit execution.',
      goal: 'Compensates for service and order-submission latency before the stop threshold is crossed.',
      usage: 'Decimals are allowed for assets with fine price grids. Price offset = Pre-exit ticks * Tick size.',
      strategyTypes: 'Suggested: 2-6 for MNQ-style futures; smaller decimal values can be appropriate for tight equity, FX, or crypto price grids.'
    },
    'order.maxInitialSlippageTicks': {
      summary: 'Maximum initial stop-exit slippage allowed for the first marketable limit attempt.',
      goal: 'Prevents the first LMT from being priced far beyond the intended stop.',
      usage: 'Decimals are allowed. Price tolerance = Initial slippage ticks * Tick size.',
      strategyTypes: 'Suggested: 4-12 for volatile futures exits; use price-grid-aware decimals for equities, FX, and crypto.'
    },
    'order.retryTimeoutMs': {
      summary: 'How long the runner waits before replacing an unfilled limit exit attempt.',
      goal: 'Keeps stale limit exits from sitting while price moves away.',
      usage: 'Use shorter timeouts for fast exits and longer timeouts for slower replay/backtest flows.',
      strategyTypes: 'Suggested: 300-800 ms for urgent paper exits.'
    },
    'order.retryMaxAttempts': {
      summary: 'Maximum number of limit attempts before the runner stops or requests fallback.',
      goal: 'Bounds repeated cancel/replace behavior.',
      usage: 'Keep low unless the strategy explicitly tolerates chasing price.',
      strategyTypes: 'Suggested: 2-4 attempts.'
    },
    'order.widenTicksPerAttempt': {
      summary: 'Ticks added to the allowed limit price on each retry attempt.',
      goal: 'Improves fill probability gradually while preserving an auditable slippage path.',
      usage: 'Decimals are allowed. Each retry widens by Widen ticks * Tick size.',
      strategyTypes: 'Suggested: 2-6 for MNQ-style urgent exits; use smaller decimal increments for tighter price grids.'
    },
    'order.marketFallbackEnabled': {
      summary: 'Allows the runner to use a final MKT order after limit attempts are exhausted.',
      goal: 'Provides an explicit last-resort exit path for hard risk scenarios.',
      usage: 'Enable only after review; every use must be audited by the runtime.',
      strategyTypes: 'Recommended: disabled by default.'
    },
    'simulation.enabled': {
      summary: 'Enables or disables simulation behavior for this workflow.',
      goal: 'Controls whether the runtime should use simulation profiles for replay or counterfactual evaluation.',
      usage: 'Enable for research and validation; disable for plain config-only workflows.',
      strategyTypes: 'Suggested: enabled during research validation.'
    },
    'simulation.defaultProfileId': {
      summary: 'Profile id selected by default when running simulations.',
      goal: 'Determines which simulation profile is used when no explicit profile is chosen.',
      usage: 'Point this to the profile that best matches the current validation workflow.',
      strategyTypes: 'Example: default_historical_replay, counterfactual_batch.'
    },
    'simulation.mode': {
      summary: 'Runtime enforcement mode for order-impact simulation.',
      goal: 'Controls whether simulation only records impact or may block/degrade an order before submission.',
      usage: 'Use shadow to record notes and traces without changing orders; use block or degrade only after review.',
      strategyTypes: 'Default: shadow. Options: advisory, block, degrade.'
    },
    'simulation.profileName': {
      summary: 'Human-readable name for the first simulation profile.',
      goal: 'Makes simulation runs easier to identify in reports and review screens.',
      usage: 'Use a concise name that describes the run mode or scenario.',
      strategyTypes: 'Example: Default Historical Replay, Counterfactual Batch.'
    },
    'simulation.type': {
      summary: 'Simulation engine mode for the selected profile.',
      goal: 'Controls whether the profile replays history or runs counterfactual sweeps.',
      usage: 'Choose the mode that matches the validation question being answered.',
      strategyTypes: 'Suggested: HISTORICAL_REPLAY for backtest-like review, COUNTERFACTUAL_BATCH for scenario comparison.'
    },
    'simulation.templateId': {
      summary: 'Template identifier used to seed or track this simulation configuration.',
      goal: 'Makes it clear which reusable simulation profile family produced the current settings.',
      usage: 'Keep it aligned with the template button used, or set a descriptive custom id.',
      strategyTypes: 'Example: simulation_template.historical_replay, simulation_template.counterfactual.'
    },
    'simulation.profileId': {
      summary: 'Stable id for the editable simulation profile.',
      goal: 'Allows runtime requests and reports to reference the exact profile.',
      usage: 'Use a short id and set Default profile id to this value when it is the primary profile.',
      strategyTypes: 'Example: default_historical_replay, counterfactual_batch.'
    },
    'simulation.dataSourceType': {
      summary: 'Market data source used by the simulation profile.',
      goal: 'Determines whether the simulation reads historical bars or another implemented source.',
      usage: 'Use historical bars for replay-oriented validation.',
      strategyTypes: 'Suggested: HISTORICAL_BARS for research.'
    },
    'simulation.subscriptionRefs': {
      summary: 'Comma-separated subscription ids used by the profile.',
      goal: 'Binds the simulation profile to concrete data subscriptions from the workflow.',
      usage: 'Use the subscription ids produced by the workflow source nodes.',
      strategyTypes: 'Example: mnq_5m_bars, mnq_1h_bars.'
    },
    'simulation.lookbackDays': {
      summary: 'Historical lookback window used by replay profiles.',
      goal: 'Controls how much market history is loaded for simulation.',
      usage: 'Use enough history to cover the expected market regime without making runs unnecessarily slow.',
      strategyTypes: 'Suggested: 30-90 days for intraday research.'
    },
    'simulation.fillModel': {
      summary: 'Fill assumption used by the simulator.',
      goal: 'Defines how generated orders are considered filled during replay or shadow runs.',
      usage: 'Use conservative fill models when validating live-like behavior.',
      strategyTypes: 'Suggested: NEXT_BAR_OPEN for replay; LIVE_BOOK_ESTIMATE for shadow live.'
    },
    'simulation.slippageModel': {
      summary: 'Slippage assumption used by simulated fills.',
      goal: 'Applies expected execution friction to simulation results.',
      usage: 'Use fixed ticks for deterministic replay and book depth for live shadow estimates.',
      strategyTypes: 'Suggested: FIXED_TICKS for historical replay.'
    },
    'simulation.fixedSlippageTicks': {
      summary: 'Fixed slippage in ticks applied by the execution model.',
      goal: 'Makes replay fills more realistic than frictionless execution.',
      usage: 'Decimals are allowed. Keep this aligned with Order Spec tick size so replay economics match the symbol price grid.',
      strategyTypes: 'Suggested: futures contract tick units; equities usually 0.01 price tick size; crypto/FX often 0.001 or smaller.'
    },
    'simulation.commissionModel': {
      summary: 'Commission model used in simulated PnL.',
      goal: 'Keeps replay economics closer to broker costs.',
      usage: 'Use the broker-like default unless a strategy-specific fee model is available.',
      strategyTypes: 'Suggested: IBKR_DEFAULT for current IBKR-oriented workflows.'
    },
    'simulation.useRiskSpec': {
      summary: 'Whether simulation should apply the workflow Risk Policy.',
      goal: 'Ensures simulation results reflect the same guardrails as runtime deployment.',
      usage: 'Disable only when intentionally isolating signal behavior.',
      strategyTypes: 'Recommended: enabled for deployment readiness checks.'
    },
    'simulation.useEESpec': {
      summary: 'Whether simulation should apply the workflow Exit Engine.',
      goal: 'Ensures stops, take profits, and state exits are reflected in simulation.',
      usage: 'Disable only for entry-signal-only diagnostics.',
      strategyTypes: 'Recommended: enabled for end-to-end strategy validation.'
    },
    'simulation.useOrderSpec': {
      summary: 'Whether simulation should apply the workflow Order Spec.',
      goal: 'Includes execution and slippage assumptions in simulation output.',
      usage: 'Disable only when testing theoretical signal quality without execution constraints.',
      strategyTypes: 'Recommended: enabled for deployment readiness checks.'
    }
  };
  return details[fieldId] ?? {
    summary: 'Configurable SPEC field.',
    goal: 'Controls one part of the workflow runtime configuration.',
    usage: 'Change only when the intended runtime behavior is clear.',
    strategyTypes: 'Use the template defaults unless a backtest or paper result supports a different value.'
  };
};

const HARD_STOP_RULE_IDS = new Set(['hard_stop.fixed_points', 'hard_stop.percent', 'hard_stop.atr_multiple']);

const isHardStopRuleId = (ruleId?: string): boolean => Boolean(ruleId && HARD_STOP_RULE_IDS.has(ruleId));

const findRuntimeRule = (spec: Record<string, unknown>, layer: 'risk' | 'profit' | 'state', ruleId: string): Record<string, unknown> | null => {
  const strategySpec = firstRecord(spec.strategyEESpec, spec.strategy_ee_spec);
  const layers = asRecord(strategySpec.layers);
  const rules = asArray(layers[layer]);
  if (ruleId === 'hard_stop.fixed_points') {
    return rules.find((rule) => HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? ''))) ?? null;
  }
  return rules.find((rule) => rule.ruleId === ruleId) ?? null;
};

const visibleRuntimeLayerCount = (spec: Record<string, unknown>, layer: 'risk' | 'profit' | 'state'): number => {
  const rules = asArray(asRecord(asRecord(spec.strategyEESpec).layers)[layer]).filter((rule) => rule.enabled !== false);
  if (layer !== 'risk') {
    return rules.length;
  }
  const hardStopCount = rules.some((rule) => HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? ''))) ? 1 : 0;
  return hardStopCount + rules.filter((rule) => !HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? ''))).length;
};

const updateRuntimeRuleParams = (
  spec: Record<string, unknown>,
  layer: 'risk' | 'profit' | 'state',
  ruleId: string,
  nextParams: Record<string, unknown>
): Record<string, unknown> => {
  const strategySpec = asRecord(spec.strategyEESpec);
  const layers = asRecord(strategySpec.layers);
  const currentRules = asArray(layers[layer]);
  if (ruleId === 'hard_stop.fixed_points') {
    const firstHardStopIndex = currentRules.findIndex((rule) => HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? '')));
    const existing = firstHardStopIndex >= 0 ? currentRules[firstHardStopIndex] : null;
    const mergedRule = {
      ...(existing ?? { layer, type: 'hardStop', enabled: true }),
      ruleId: 'hard_stop.fixed_points',
      layer,
      type: 'hardStop',
      params: { ...asRecord(existing?.params), ...nextParams }
    };
    const nextRules =
      firstHardStopIndex >= 0
        ? currentRules.flatMap((rule, index) => {
            if (!HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? ''))) {
              return [rule];
            }
            return index === firstHardStopIndex ? [mergedRule] : [];
          })
        : [...currentRules, mergedRule];
    return {
      ...spec,
      strategyEESpec: {
        ...strategySpec,
        layers: {
          ...layers,
          [layer]: nextRules
        }
      }
    };
  }
  const nextRules = currentRules.map((rule) =>
    rule.ruleId === ruleId
      ? { ...rule, params: { ...asRecord(rule.params), ...nextParams } }
      : rule
  );
  return {
    ...spec,
    strategyEESpec: {
      ...strategySpec,
      layers: {
        ...layers,
        [layer]: nextRules
      }
    }
  };
};

const EE_RULE_CATALOG: Record<'risk' | 'profit' | 'state', Array<{ ruleId: string; label: string; type: string; defaultParams: Record<string, unknown> }>> = {
  risk: [
    { ruleId: 'hard_stop.fixed_points', label: 'Hard stop points', type: 'hardStop', defaultParams: { mode: 'fixed_points', value: 10, unit: 'points', orderType: 'stop_market', triggerMode: 'realtime_price', orderLink: 'broker_side_oco_preferred' } },
    { ruleId: 'time_stop.not_profitable', label: 'Time stop', type: 'timeStop', defaultParams: { maxHoldingBars: 8, onlyWhenNotProfitable: true, action: 'exit_position', triggerMode: 'bar_count', monitorTimeframe: '5m' } },
    { ruleId: 'max_unrealized_loss.points', label: 'Max unrealized loss', type: 'maxUnrealizedLoss', defaultParams: { value: 30, unit: 'points', action: 'exit_position' } },
    { ruleId: 'stale_data.freeze_or_exit', label: 'Stale data exit', type: 'staleDataExit', defaultParams: { maxDataAgeSeconds: 10, action: 'freeze_or_exit' } }
  ],
  profit: [
    { ruleId: 'take_profit.rr', label: 'Take profit RR', type: 'takeProfit', defaultParams: { mode: 'risk_reward', rr: 2, action: 'exit_position', orderType: 'limit', triggerMode: 'realtime_price', orderLink: 'broker_side_oco_preferred' } },
    { ruleId: 'break_even.after_rr', label: 'Break-even', type: 'breakEven', defaultParams: { activateAtRR: 1, offset: 0, unit: 'points', onceOnly: true, triggerMode: 'bar_close_confirmed', monitorTimeframe: '5m' } },
    { ruleId: 'trailing_stop.atr', label: 'Trailing ATR', type: 'trailingStop', defaultParams: { activateAtRR: 1.5, atrMultiple: 2, monotonic: true, triggerMode: 'bar_close_confirmed', monitorTimeframe: '5m' } },
    { ruleId: 'profit_giveback.percent', label: 'Profit giveback', type: 'profitGiveback', defaultParams: { maxGivebackPercent: 45, minMfeAtrMultiple: 1, action: 'exit_position' } }
  ],
  state: [
    { ruleId: 'reverse_signal.reduce_then_close', label: 'Reverse signal', type: 'reverseSignal', defaultParams: { policy: 'reduce_then_close', triggerMode: 'bar_close_confirmed', monitorTimeframe: '5m' } },
    { ruleId: 'trend_invalidation.close_confirmed', label: 'Trend invalidation', type: 'trendInvalidation', defaultParams: { triggerMode: 'bar_close_confirmed', monitorTimeframe: '5m', trendValid: true } },
    { ruleId: 'emergency_exit.engine_or_order_error', label: 'Emergency exit', type: 'emergencyExit', defaultParams: { action: 'exit_position' } }
  ]
};
const EE_LAYER_EXECUTION_ORDER = ['state', 'risk', 'profit'] as const;
const EE_LAYER_LABELS: Record<(typeof EE_LAYER_EXECUTION_ORDER)[number], string> = {
  state: 'State',
  risk: 'Risk',
  profit: 'Profit'
};

const setEeRuleEnabled = (
  spec: Record<string, unknown>,
  layer: 'risk' | 'profit' | 'state',
  ruleConfig: { ruleId: string; type: string; defaultParams: Record<string, unknown> },
  enabled: boolean
): Record<string, unknown> => {
  const strategySpec = asRecord(spec.strategyEESpec);
  const layers = asRecord(strategySpec.layers);
  const currentRules = asArray(layers[layer]);
  const isUnifiedHardStop = ruleConfig.ruleId === 'hard_stop.fixed_points';
  const existing = currentRules.find((rule) =>
    isUnifiedHardStop ? HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? '')) : rule.ruleId === ruleConfig.ruleId
  );
  if (isUnifiedHardStop && existing) {
    const firstHardStopIndex = currentRules.findIndex((rule) => HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? '')));
    const collapsedRule = {
      ...existing,
      ruleId: 'hard_stop.fixed_points',
      layer,
      type: ruleConfig.type,
      enabled,
      params: { ...ruleConfig.defaultParams, ...asRecord(existing.params) }
    };
    const nextRules = currentRules.flatMap((rule, index) => {
      if (!HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? ''))) {
        return [rule];
      }
      return index === firstHardStopIndex ? [collapsedRule] : [];
    });
    return {
      ...spec,
      strategyEESpec: {
        ...strategySpec,
        layers: {
          ...layers,
          [layer]: nextRules
        }
      }
    };
  }
  const nextRules = existing
    ? currentRules.map((rule) =>
        (isUnifiedHardStop ? HARD_STOP_RULE_IDS.has(String(rule.ruleId ?? '')) : rule.ruleId === ruleConfig.ruleId) ? { ...rule, enabled } : rule
      )
    : [
        ...currentRules,
        {
          ruleId: ruleConfig.ruleId,
          layer,
          type: ruleConfig.type,
          enabled,
          params: ruleConfig.defaultParams
        }
      ];
  return {
    ...spec,
    strategyEESpec: {
      ...strategySpec,
      layers: {
        ...layers,
        [layer]: nextRules
      }
    }
  };
};

const countRuntimeRules = (spec: Record<string, unknown>, group: string): number => asArray(asRecord(spec.rules)[group]).length;

const findRiskRuleParams = (spec: Record<string, unknown>, group: string, type: string): Record<string, unknown> => {
  const rule = asArray(asRecord(spec.rules)[group]).find(
    (item) => item.enabled !== false && (item.type === type || String(item.ruleId ?? '').startsWith(type))
  );
  return asRecord(rule?.params);
};

const normalizeRiskRuleId = (ruleId: string): string => ruleId.replace(/\.(default|legacy)$/i, '');

const riskRuleGroupFor = (ruleId: string): 'preEntry' | 'order' | 'position' | 'account' => {
  const normalized = normalizeRiskRuleId(ruleId);
  if (
    [
      'max_order_quantity',
      'max_notional',
      'max_risk_per_trade',
      'slippage_guard',
      'stale_quote_reject',
      'limit_price_band',
      'duplicate_order_guard',
      'cooldown_after_order'
    ].includes(normalized)
  ) {
    return 'order';
  }
  if (
    [
      'max_symbol_position',
      'max_strategy_exposure',
      'max_unrealized_loss',
      'max_position_age',
      'reduce_on_risk_score'
    ].includes(normalized)
  ) {
    return 'position';
  }
  if (['daily_max_loss', 'max_drawdown', 'max_margin_usage', 'global_halt', 'loss_streak_days'].includes(normalized)) {
    return 'account';
  }
  return 'preEntry';
};

const defaultRiskRuleParams = (ruleId: string): Record<string, unknown> => {
  switch (normalizeRiskRuleId(ruleId)) {
    case 'daily_trade_limit':
      return { maxTradesPerDay: 5 };
    case 'market_close_protection':
      return {
        sessions: [],
        timezone: '',
        marketCloseTime: '',
        marketReopenTime: '',
        noEntryBeforeCloseMinutes: 60,
        forceCloseBeforeCloseMinutes: 30,
        forceClosePosition: true
      };
    case 'max_order_quantity':
      return { maxQuantity: 1 };
    case 'max_symbol_position':
      return { maxSymbolPosition: 100 };
    case 'daily_max_loss':
      return { maxDailyLoss: 500 };
    case 'market_data_freshness_gate':
    case 'stale_quote_reject':
      return { maxAgeSeconds: 10 };
    case 'max_risk_per_trade':
      return { maxRiskPerTrade: 100 };
    case 'max_unrealized_loss':
      return { maxUnrealizedLoss: 300, unit: 'currency' };
    case 'max_position_age':
      return { maxHoldingMinutes: 240 };
    case 'cooldown_after_order':
      return { cooldownSeconds: 60 };
    default:
      return {};
  }
};

const findRiskRule = (spec: Record<string, unknown>, ruleId: string): Record<string, unknown> | null => {
  const normalized = normalizeRiskRuleId(ruleId);
  const rules = asRecord(spec.rules);
  for (const group of ['preEntry', 'order', 'position', 'account']) {
    const match = asArray(rules[group]).find((rule) => normalizeRiskRuleId(String(rule.ruleId ?? rule.type ?? '')) === normalized || rule.type === normalized);
    if (match) {
      return match;
    }
  }
  return null;
};

type RiskRuleEditorItem = {
  key: string;
  group: 'preEntry' | 'order' | 'position' | 'account';
  ruleId: string;
  normalized: string;
  rule: Record<string, unknown>;
};

const riskRuleEditorItems = (spec: Record<string, unknown>): RiskRuleEditorItem[] => {
  const rules = asRecord(spec.rules);
  const items: RiskRuleEditorItem[] = [];
  (['preEntry', 'order', 'position', 'account'] as const).forEach((group) => {
    asArray(rules[group]).forEach((rule, index) => {
      const ruleId = String(rule.ruleId ?? rule.type ?? `${group}.${index}`).trim() || `${group}.${index}`;
      const normalized = normalizeRiskRuleId(String(rule.type ?? ruleId));
      items.push({
        key: `${group}:${ruleId}:${index}`,
        group,
        ruleId,
        normalized,
        rule
      });
    });
  });
  return items;
};

const setRiskRuleEnabled = (spec: Record<string, unknown>, ruleId: string, enabled: boolean): Record<string, unknown> => {
  const normalized = normalizeRiskRuleId(ruleId);
  const group = riskRuleGroupFor(normalized);
  const rules = asRecord(spec.rules);
  const currentGroupRules = asArray(rules[group]);
  const existing = currentGroupRules.find((rule) => normalizeRiskRuleId(String(rule.ruleId ?? rule.type ?? '')) === normalized || rule.type === normalized);
  const nextGroupRules = existing
    ? currentGroupRules.map((rule) =>
        rule === existing ? { ...rule, enabled } : rule
      )
    : [
        ...currentGroupRules,
        {
          ruleId: `${normalized}.default`,
          type: normalized,
          enabled,
          params: defaultRiskRuleParams(normalized)
        }
      ];
  return {
    ...spec,
    rules: {
      ...rules,
      [group]: nextGroupRules
    }
  };
};

const formatRuleValue = (value: unknown, suffix = ''): string => {
  if (value == null || value === '') {
    return '—';
  }
  return `${String(value)}${suffix}`;
};

const firstValue = (source: Record<string, unknown>, ...keys: string[]): unknown => {
  for (const key of keys) {
    if (source[key] !== undefined && source[key] !== null && source[key] !== '') {
      return source[key];
    }
  }
  return undefined;
};

const formatEeTrigger = (params: Record<string, unknown>, fallbackTimeframe?: unknown): string => {
  const mode = String(params.triggerMode ?? params.trigger_mode ?? 'realtime_price');
  if (mode === 'realtime_price' || mode === 'realtime' || mode === 'real_time_price') {
    return 'real-time';
  }
  const timeframe = String(params.monitorTimeframe ?? params.monitor_timeframe ?? params.timeframe ?? fallbackTimeframe ?? '—');
  return timeframe && timeframe !== '—' ? `${mode} @ ${timeframe}` : mode;
};

const findEeRuleParams = (spec: Record<string, unknown>, layer: 'risk' | 'profit' | 'state', ruleId: string): Record<string, unknown> =>
  asRecord(findRuntimeRule(spec, layer, ruleId)?.params);

const formatHardStopSummary = (...candidates: Record<string, unknown>[]): { value: string; params: Record<string, unknown> } => {
  const params = candidates.find((candidate) => candidate.value != null || candidate.atrMultiplier != null || candidate.atrMultiple != null || candidate.atr_multiple != null) ?? {};
  const mode = String(params.mode ?? '').trim();
  const unit = String(params.unit ?? '').trim();
  if (mode === 'atr_multiple' || unit === 'atr') {
    return { value: `${formatRuleValue(params.value ?? params.atrMultiplier ?? params.atrMultiple ?? params.atr_multiple)} ATR`, params };
  }
  if (mode === 'percent' || unit === 'percent' || unit === 'pct') {
    return { value: `${formatRuleValue(params.value ?? params.percent ?? params.pct)} percent`, params };
  }
  return { value: params.value != null ? `${formatRuleValue(params.value)} ${String(params.unit ?? 'points')}` : '—', params };
};

const summarizeRiskPolicy = (spec: Record<string, unknown>, templateCount: number): string[] => {
  const dailyTradeParams = findRiskRuleParams(spec, 'preEntry', 'daily_trade_limit');
  const marketCloseParams = findRiskRuleParams(spec, 'preEntry', 'market_close_protection');
  const marketCloseRule = findRiskRule(spec, 'market_close_protection');
  const orderQuantityParams = findRiskRuleParams(spec, 'order', 'max_order_quantity');
  const symbolPositionParams = findRiskRuleParams(spec, 'position', 'max_symbol_position');
  const riskPerTradeParams = findRiskRuleParams(spec, 'order', 'max_risk_per_trade');
  const dailyLossParams = findRiskRuleParams(spec, 'account', 'daily_max_loss');
  return [
    `Schema: ${summarizeValue(firstValue(spec, 'schemaVersion', 'schema_version'))}`,
    `Mode: ${summarizeValue(spec.mode)}`,
    `Max order qty: ${formatRuleValue(orderQuantityParams.maxQuantity ?? orderQuantityParams.max_quantity)}`,
    `Max symbol position: ${formatRuleValue(symbolPositionParams.maxSymbolPosition ?? symbolPositionParams.max_symbol_position)}`,
    `Max trades/day: ${formatRuleValue(dailyTradeParams.maxTradesPerDay ?? dailyTradeParams.max_trades_per_day)}`,
    `Close protection: ${marketCloseRule?.enabled === false ? 'disabled' : marketCloseRule ? `${formatRuleValue(marketCloseParams.noEntryBeforeCloseMinutes)}m no-entry / ${formatRuleValue(marketCloseParams.forceCloseBeforeCloseMinutes)}m flatten` : 'disabled'}`,
    `Max risk/trade: ${formatRuleValue(riskPerTradeParams.maxRiskPerTrade ?? riskPerTradeParams.max_risk_per_trade)}`,
    `Daily max loss: ${formatRuleValue(dailyLossParams.maxDailyLoss ?? dailyLossParams.dailyMaxLoss ?? dailyLossParams.max_daily_loss ?? dailyLossParams.daily_max_loss)}`,
    `Available templates: ${templateCount}`,
    `Template: ${summarizeValue(firstValue(spec, 'riskSpecId', 'risk_spec_id', 'templateId', 'template_id'))}`
  ];
};

const summarizeExitEngine = (spec: Record<string, unknown>, templateCount: number): string[] => {
  const strategy = firstRecord(spec.strategyEESpec, spec.strategy_ee_spec);
  const runtime = asRecord(strategy.runtime);
  const fixedStopParams = findEeRuleParams(spec, 'risk', 'hard_stop.fixed_points');
  const percentStopParams = findEeRuleParams(spec, 'risk', 'hard_stop.percent');
  const atrStopParams = findEeRuleParams(spec, 'risk', 'hard_stop.atr_multiple');
  const timeStopParams = findEeRuleParams(spec, 'risk', 'time_stop.not_profitable');
  const takeProfitParams = findEeRuleParams(spec, 'profit', 'take_profit.rr');
  const breakEvenParams = findEeRuleParams(spec, 'profit', 'break_even.after_rr');
  const trailingParams = findEeRuleParams(spec, 'profit', 'trailing_stop.atr');
  const hardStop = formatHardStopSummary(fixedStopParams, percentStopParams, atrStopParams);
  return [
    `Schema: ${summarizeValue(firstValue(spec, 'schemaVersion', 'schema_version'))}`,
    `Mode: ${summarizeValue(spec.mode)}`,
    `Hard stop: ${hardStop.value} · ${formatEeTrigger(hardStop.params, runtime.timeframe)}`,
    `Take profit RR: ${formatRuleValue(takeProfitParams.rr)} · ${formatEeTrigger(takeProfitParams, runtime.timeframe)}`,
    `Break-even RR: ${formatRuleValue(breakEvenParams.activateAtRR ?? breakEvenParams.activate_at_rr)} · ${formatEeTrigger(breakEvenParams, runtime.timeframe)}`,
    `Trailing ATR: ${formatRuleValue(trailingParams.atrMultiple ?? trailingParams.atr_multiple)} · update ${formatEeTrigger(trailingParams, runtime.timeframe)}; stop real-time`,
    `Time stop bars: ${formatRuleValue(timeStopParams.maxHoldingBars ?? timeStopParams.max_holding_bars)} · ${formatEeTrigger(timeStopParams, runtime.timeframe)}`,
    `Available templates: ${templateCount}`,
    `Template: ${summarizeValue(firstValue(strategy, 'templateId', 'template_id'))}`
  ];
};

const summarizeOrderSpec = (spec: Record<string, unknown>): string[] => {
  const entry = asRecord(spec.entry);
  const exit = asRecord(spec.exit);
  const riskGuards = asRecord(spec.riskGuards);
  return [
    `Spec id: ${summarizeValue(spec.id)}`,
    `Entry mode: ${summarizeValue(entry.mode)}`,
    `Exit mode: ${summarizeValue(exit.mode)}`,
    `Exit protection: ${summarizeValue(asRecord(spec.exitProtection).enabled ?? false)}`,
    `Pre-exit ticks: ${formatRuleValue(asRecord(asRecord(spec.exitProtection).trigger).preExitTicks)}`,
    `Initial slippage ticks: ${formatRuleValue(asRecord(asRecord(spec.exitProtection).execution).maxInitialSlippageTicks)}`,
    `Max slippage ticks: ${formatRuleValue(riskGuards.maxSlippageTicks)}`,
    `Reject stale quote: ${formatRuleValue(riskGuards.rejectIfStaleQuoteSeconds, 's')}`,
    `Template: ${summarizeValue(spec.id)}`
  ];
};

const summarizeSimulationSpec = (spec: Record<string, unknown>, templateCount: number): string[] => {
  const profiles = Array.isArray(spec.profiles) ? spec.profiles.filter((item) => item && typeof item === 'object') : [];
  const visibleProfiles = profiles
    .map((profile) => asRecord(profile))
    .filter((profile) => !isUnimplementedSimulationProfile(profile));
  const firstProfile = visibleProfiles[0];
  const templateId = String(spec.templateId ?? '');
  const defaultProfileId = String(spec.defaultProfileId ?? '');
  const lines = [
    `Enabled: ${summarizeValue(spec.enabled ?? false)}`,
    `Backend templates: ${templateCount}`
  ];
  if (defaultProfileId && defaultProfileId !== 'shadow_live') {
    lines.splice(1, 0, `Default profile: ${summarizeValue(defaultProfileId)}`);
  }
  if (firstProfile) {
    lines.splice(-1, 0, `Profile name: ${summarizeValue(firstProfile.name)}`);
    lines.splice(-1, 0, `Simulation type: ${summarizeValue(firstProfile.simulationType)}`);
  }
  if (templateId && !isUnimplementedSimulationTemplateId(templateId)) {
    lines.push(`Template: ${summarizeValue(templateId)}`);
  }
  return lines;
};

const updateOrderSectionField = (
  spec: Record<string, unknown>,
  section: 'entry' | 'exit',
  key: string,
  value: unknown
): Record<string, unknown> => ({
  ...spec,
  [section]: {
    ...asRecord(spec[section]),
    [key]: value
  }
});

const updateOrderNestedField = (
  spec: Record<string, unknown>,
  section: 'defaults' | 'riskGuards' | 'capabilities' | 'exitProtection',
  key: string,
  value: unknown
): Record<string, unknown> => ({
  ...spec,
  [section]: {
    ...asRecord(spec[section]),
    [key]: value
  }
});

const updateOrderExitProtectionField = (
  spec: Record<string, unknown>,
  section: 'trigger' | 'execution' | 'fastMarketGuard' | 'failurePolicy' | 'telemetry',
  key: string,
  value: unknown
): Record<string, unknown> => {
  const exitProtection = asRecord(spec.exitProtection);
  return {
    ...spec,
    exitProtection: {
      ...exitProtection,
      [section]: {
        ...asRecord(exitProtection[section]),
        [key]: value
      }
    }
  };
};

const updateOrderExitExecutionNestedField = (
  spec: Record<string, unknown>,
  section: 'retry' | 'marketFallback',
  key: string,
  value: unknown
): Record<string, unknown> => {
  const exitProtection = asRecord(spec.exitProtection);
  const execution = asRecord(exitProtection.execution);
  return {
    ...spec,
    exitProtection: {
      ...exitProtection,
      execution: {
        ...execution,
        [section]: {
          ...asRecord(execution[section]),
          [key]: value
        }
      }
    }
  };
};

const updateSimulationProfile = (
  spec: Record<string, unknown>,
  updater: (profile: Record<string, unknown>) => Record<string, unknown>
): Record<string, unknown> => {
  const profiles = Array.isArray(spec.profiles) ? (spec.profiles as Array<Record<string, unknown>>) : [];
  const currentProfile = asRecord(profiles[0]);
  const nextProfile = updater(currentProfile);
  return {
    ...spec,
    profiles: [nextProfile, ...profiles.slice(1)]
  };
};

const updateSimulationProfileField = (
  spec: Record<string, unknown>,
  key: string,
  value: unknown
): Record<string, unknown> => updateSimulationProfile(spec, (profile) => ({ ...profile, [key]: value }));

const updateSimulationProfileSectionField = (
  spec: Record<string, unknown>,
  section: 'dataSource' | 'executionModel' | 'riskModel' | 'exitModel' | 'orderModel',
  key: string,
  value: unknown
): Record<string, unknown> =>
  updateSimulationProfile(spec, (profile) => ({
    ...profile,
    [section]: {
      ...asRecord(profile[section]),
      [key]: value
    }
  }));

const parseCsvRefs = (value: string): string[] =>
  value
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean);

const parameterOptionsFor = (paramKey: string, ruleId?: string, params?: Record<string, unknown>): string[] | null => {
  switch (paramKey) {
    case 'mode':
      if (isHardStopRuleId(ruleId)) {
        return ['fixed_points', 'percent', 'atr_multiple'];
      }
      return ['fixed_points', 'atr_multiple', 'risk_reward'];
    case 'unit':
      if (isHardStopRuleId(ruleId)) {
        const mode = String(params?.mode ?? '').trim();
        if (mode === 'atr_multiple') {
          return ['atr'];
        }
        if (mode === 'percent') {
          return ['percent'];
        }
        return ['points', 'percent'];
      }
      return ['points', 'ticks', 'atr', 'currency', 'percent'];
    case 'orderType':
      return ['market', 'limit', 'stop_market'];
    case 'triggerMode':
      return ['realtime_price', 'bar_close_confirmed', 'bar_count', 'fixed_time'];
    case 'orderLink':
      return ['broker_side_oco_preferred', 'none'];
    case 'action':
      return ['exit_position', 'freeze_or_exit', 'reduce_position', 'reject_order'];
    case 'policy':
      return ['reduce_then_close', 'close_immediately', 'ignore'];
    case 'fillModel':
      return ['NEXT_BAR_OPEN', 'LIVE_BOOK_ESTIMATE'];
    case 'slippageModel':
      return ['FIXED_TICKS', 'BOOK_DEPTH'];
    case 'commissionModel':
      return ['IBKR_DEFAULT', 'NONE'];
    case 'type':
      return ['HISTORICAL_BARS'];
    case 'fallback':
      return ['REJECT_IF_NO_PRICE', 'REPRICE_ONCE', 'REJECT_IF_NO_FILL'];
    case 'limitFormula':
      return ['last', 'bid_ask_mid', 'best_bid_or_offer'];
    default:
      return null;
  }
};

const updateRiskRuleParams = (
  spec: Record<string, unknown>,
  group: string,
  type: string,
  nextParams: Record<string, unknown>
): Record<string, unknown> => {
  const rules = asRecord(spec.rules);
  const currentRules = asArray(rules[group]);
  return {
    ...spec,
    rules: {
      ...rules,
      [group]: currentRules.map((rule) =>
        rule.type === type || String(rule.ruleId ?? '').startsWith(type)
          ? { ...rule, params: { ...asRecord(rule.params), ...nextParams } }
          : rule
      )
    }
  };
};

const pickFirstNonEmpty = (...values: Array<string | null | undefined>): string | null => {
  for (const value of values) {
    if (typeof value === 'string' && value.trim()) {
      return value.trim();
    }
  }
  return null;
};

const getWorkflowNameFromJsonSource = (sourceText: string): string | null => {
  try {
    const parsed: unknown = JSON.parse(sourceText);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return null;
    }
    const name = (parsed as { name?: unknown }).name;
    return typeof name === 'string' && name.trim() ? name.trim() : null;
  } catch {
    return null;
  }
};

const unwrapWorkflowEditorInput = (value: Record<string, unknown>): Record<string, unknown> => {
  const nestedWorkflow = value.workflow;
  if (!nestedWorkflow) {
    return value;
  }
  if (typeof nestedWorkflow !== 'object' || Array.isArray(nestedWorkflow)) {
    throw new Error('workflow must be an object when provided.');
  }
  return nestedWorkflow as Record<string, unknown>;
};

const normalizeGeneratedWorkflowDraft = (
  value: Record<string, unknown>,
  workflowId: string
): StudioWorkflowDefinition => {
  const workflow: Record<string, unknown> = {
    ...unwrapWorkflowEditorInput(value),
    workflowId
  };
  if (typeof workflow.name !== 'string' || !workflow.name.trim()) {
    throw new Error('name is required.');
  }
  if (!workflow.executionProfile || typeof workflow.executionProfile !== 'object' || Array.isArray(workflow.executionProfile)) {
    throw new Error('executionProfile must be an object.');
  }
  if (!Array.isArray(workflow.nodes)) {
    throw new Error('nodes must be an array.');
  }
  if (!Array.isArray(workflow.edges)) {
    throw new Error('edges must be an array.');
  }
  return workflow as unknown as StudioWorkflowDefinition;
};

const generateWorkflowId = (): string => {
  const cryptoApi = typeof globalThis !== 'undefined' ? globalThis.crypto : undefined;
  if (cryptoApi?.randomUUID) {
    return `wf-${cryptoApi.randomUUID().replace(/-/g, '').slice(0, 10)}`;
  }
  return `wf-${Date.now().toString(36)}${Math.random().toString(16).slice(2, 8)}`;
};

const parseChartNumber = (value: unknown): number | null => {
  const next = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(next) ? next : null;
};

const firstFiniteNumber = (...values: unknown[]): number | null => {
  for (const value of values) {
    const parsed = parseChartNumber(value);
    if (parsed !== null && parsed > 0) {
      return parsed;
    }
  }
  return null;
};

const symbolRoot = (symbol?: string | null): string => String(symbol ?? '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '');

const FUTURE_RISK_SYMBOL_ROOTS = ['MNQ', 'MES', 'MYM', 'M2K', 'RTY', 'NQ', 'ES', 'YM'];

const defaultMaxSymbolPositionForWorkflow = (workflow?: StudioWorkflowDefinition | null): number => {
  const instrumentType = String(workflow?.universeSpec?.instrumentType ?? workflow?.workflowConfig?.assetFamily ?? '').trim().toUpperCase();
  const assetTokens = instrumentType.split(/[^A-Z0-9]+/).filter(Boolean);
  if (['FUT', 'FUTURE', 'FUTURES', 'FOP', 'FUTOPT'].includes(instrumentType) || assetTokens.some((token) => ['FUT', 'FUTURE', 'FUTURES'].includes(token))) {
    return 2;
  }
  if (['STK', 'STOCK', 'STOCKS', 'EQUITY', 'EQUITIES', 'ETF'].includes(instrumentType) || assetTokens.some((token) => ['STK', 'STOCK', 'EQUITY', 'ETF'].includes(token))) {
    return 100;
  }
  const symbols = workflow?.universeSpec?.symbols ?? [];
  if (symbols.some((symbol) => FUTURE_RISK_SYMBOL_ROOTS.some((root) => symbolRoot(symbol) === root || symbolRoot(symbol).startsWith(root)))) {
    return 2;
  }
  return 100;
};

const inferSuggestedPriceTickSize = (
  symbol?: string | null,
  instrumentType?: string | null,
  price?: unknown,
  configuredTickSize?: unknown
): { tickSize: number; source: string } => {
  const configured = parseChartNumber(configuredTickSize);
  if (configured !== null && configured > 0) {
    return { tickSize: configured, source: 'order spec tickSize' };
  }
  const root = symbolRoot(symbol);
  const futuresTicks: Record<string, number> = {
    MNQ: 0.25,
    NQ: 0.25,
    MES: 0.25,
    ES: 0.25,
    MYM: 1,
    YM: 1,
    M2K: 0.1,
    RTY: 0.1,
    CL: 0.01,
    MCL: 0.01,
    GC: 0.1,
    MGC: 0.1,
    SI: 0.005,
    HG: 0.0005,
    ZB: 0.03125,
    ZN: 0.015625,
    ZF: 0.0078125,
    ZT: 0.00390625,
    '6E': 0.00005,
    M6E: 0.0001,
    '6J': 0.0000005,
    '6B': 0.0001,
    '6A': 0.0001,
    '6C': 0.00005,
  };
  if (futuresTicks[root] != null) {
    return { tickSize: futuresTicks[root], source: `${root} contract default` };
  }
  const normalizedType = String(instrumentType ?? '').trim().toLowerCase();
  const currentPrice = parseChartNumber(price);
  if (normalizedType.includes('future')) {
    return { tickSize: 0.25, source: 'generic futures default' };
  }
  if (normalizedType.includes('forex') || normalizedType.includes('fx')) {
    return { tickSize: currentPrice !== null && currentPrice < 1 ? 0.00001 : 0.0001, source: 'FX price precision' };
  }
  if (normalizedType.includes('crypto')) {
    if (currentPrice !== null && currentPrice < 1) {
      return { tickSize: 0.0001, source: 'crypto price precision' };
    }
    return { tickSize: currentPrice !== null && currentPrice < 100 ? 0.001 : 0.01, source: 'crypto price precision' };
  }
  if (normalizedType.includes('stock') || normalizedType.includes('equity') || normalizedType.includes('etf')) {
    return { tickSize: currentPrice !== null && currentPrice < 1 ? 0.0001 : 0.01, source: 'equity price precision' };
  }
  if (currentPrice !== null) {
    if (currentPrice >= 100) {
      return { tickSize: 0.01, source: 'price-based estimate' };
    }
    if (currentPrice >= 1) {
      return { tickSize: 0.001, source: 'price-based estimate' };
    }
    return { tickSize: 0.0001, source: 'price-based estimate' };
  }
  return { tickSize: 0.01, source: 'generic decimal default' };
};

const formatDecimalNumber = (value: number): string => {
  if (!Number.isFinite(value)) {
    return '0.01';
  }
  return value.toFixed(8).replace(/0+$/, '').replace(/\.$/, '') || '0';
};

const formatCompactTimestamp = (value: string | number | null | undefined): string => {
  return formatBrowserCompactTime(value, '—');
};

const inferStageId = (node?: StudioWorkflowNodeDefinition | null): StageId | null => {
  if (!node) {
    return null;
  }
  const text = `${node.type} ${node.title}`.toLowerCase();
  if (text.includes('screener')) {
    return 'screener';
  }
  if (text.includes('technical')) {
    return 'technical';
  }
  if (text.includes('option')) {
    return 'options';
  }
  if (text.includes('signal')) {
    return 'signal';
  }
  return null;
};

const buildNodeId = (nodeType: string, existingIds: Set<string>): string => {
  const base = (nodeType.split('.').pop() || 'node').replace(/[^a-zA-Z0-9]+/g, '-').toLowerCase();
  let index = 1;
  let candidate = `${base}-${index}`;
  while (existingIds.has(candidate)) {
    index += 1;
    candidate = `${base}-${index}`;
  }
  return candidate;
};

type RegistryNodeDefinition = StudioNodeRegistryResponse['items'][number];

const resolveNodePrimaryFromPath = (definition?: RegistryNodeDefinition | null): string => {
  const primary = definition?.outputContract?.primaryFromPath;
  return typeof primary === 'string' && primary.trim() ? primary.trim() : DEFAULT_EDGE_PATH;
};

const inputContractAllowsMultiple = (definition: RegistryNodeDefinition | undefined, inputKey: string): boolean => {
  const contract = definition?.inputContracts?.[inputKey];
  if (!contract) {
    return false;
  }
  if (contract.allowMultiple === true) {
    return true;
  }
  const maxConnections = Number(contract.maxConnections);
  return Number.isFinite(maxConnections) && maxConnections > 1;
};

const resolveConnectInputKey = (
  definition: RegistryNodeDefinition | undefined,
  existingEdges: StudioWorkflowEdgeDefinition[],
  toNodeId: string
): string => {
  const occupied = new Set(existingEdges.filter((edge) => edge.toNodeId === toNodeId).map((edge) => edge.toInputKey));
  const candidates = Array.from(new Set([...(definition?.inputKeys ?? []), ...(definition?.optionalInputKeys ?? [])]));
  return (
    candidates.find((key) => !occupied.has(key) || inputContractAllowsMultiple(definition, key)) ??
    definition?.inputKeys[0] ??
    definition?.optionalInputKeys?.[0] ??
    'input'
  );
};

const buildSubscriptionId = (stream: string, symbol: string, timeframe?: string | null): string => {
  const normalizedStream = String(stream || '').trim().toLowerCase();
  const normalizedSymbol = String(symbol || '').trim().toUpperCase();
  const normalizedTimeframe = String(timeframe || '').trim().toLowerCase();
  if (normalizedStream === 'bars') {
    const timeframeToken = normalizedTimeframe.startsWith('bar_')
      ? normalizedTimeframe
      : `bar_${normalizedTimeframe || 'unknown'}`;
    return `${normalizedSymbol}|${timeframeToken}`;
  }
  return `${normalizedSymbol}|${normalizedStream}`;
};

const syncWorkflowPrimarySymbolFromMarketNode = (
  workflow: StudioWorkflowDefinition,
  node: StudioWorkflowNodeDefinition,
  config: Record<string, unknown>
): StudioWorkflowDefinition => {
  if (!['source.market_bars', 'input.market_bars'].includes(node.type)) {
    return workflow;
  }
  const symbol = String(config.symbol ?? '').trim().toUpperCase();
  if (!symbol) {
    return workflow;
  }
  const syncSubscription = (item: StudioSubscriptionTargetDefinition): StudioSubscriptionTargetDefinition => {
    if (String(item.stream || 'bars') !== 'bars') {
      return item;
    }
    const timeframe = item.timeframe ?? workflow.executionProfile.timeframe ?? null;
    return {
      ...item,
      symbol,
      subscriptionId: buildSubscriptionId('bars', symbol, timeframe)
    };
  };
  return {
    ...workflow,
    executionProfile: {
      ...workflow.executionProfile,
      symbol,
      subscriptionTargets: (workflow.executionProfile.subscriptionTargets ?? []).map(syncSubscription)
    },
    universeSpec: {
      ...(workflow.universeSpec ?? { symbols: [] }),
      symbols: [symbol]
    },
    dataSubscriptionSpec: workflow.dataSubscriptionSpec
      ? {
          ...workflow.dataSubscriptionSpec,
          subscriptions: (workflow.dataSubscriptionSpec.subscriptions ?? []).map(syncSubscription)
        }
      : workflow.dataSubscriptionSpec
  };
};

const deriveWorkflowSubscriptions = (workflow: StudioWorkflowDefinition | null): StudioSubscriptionTargetDefinition[] => {
  if (!workflow) {
    return [];
  }
  const subscriptions: StudioSubscriptionTargetDefinition[] = [];
  const seen = new Set<string>();
  const explicitTypes = new Set(['input.market_bars', 'source.market_bars', 'source.market_quote', 'content.news_fetch']);
  const strictExplicitMode = workflow.nodes.some((node) => node.enabled && explicitTypes.has(node.type));

  const appendSubscription = ({
    symbol,
    stream,
    timeframe,
    historyLookback,
    realtimeRequired,
    source
  }: {
    symbol?: string | null;
    stream?: string | null;
    timeframe?: string | null;
    historyLookback?: string | null;
    realtimeRequired?: boolean;
    source: string;
  }) => {
    const normalizedSymbol = String(symbol || '').trim().toUpperCase();
    const normalizedStream = String(stream || '').trim().toLowerCase() as StudioSubscriptionTargetDefinition['stream'];
    const normalizedTimeframe = String(timeframe || '').trim().toLowerCase() || null;
    if (!normalizedSymbol || !normalizedStream) {
      return;
    }
    if (normalizedStream === 'bars' && !normalizedTimeframe) {
      return;
    }
    const subscriptionId = buildSubscriptionId(normalizedStream, normalizedSymbol, normalizedTimeframe);
    if (seen.has(subscriptionId)) {
      return;
    }
    seen.add(subscriptionId);
    subscriptions.push({
      subscriptionId,
      symbol: normalizedSymbol,
      stream: normalizedStream,
      timeframe: normalizedStream === 'bars' ? normalizedTimeframe : null,
      historyLookback: historyLookback || workflow.executionProfile.duration || '10d',
      realtimeRequired: realtimeRequired ?? true,
      metadata: { source }
    });
  };

  if (strictExplicitMode) {
    workflow.nodes.forEach((node) => {
      if (!node.enabled) {
        return;
      }
      if (node.type === 'input.market_bars' || node.type === 'source.market_bars') {
        appendSubscription({
          symbol: String(node.config.symbol || workflow.executionProfile.symbol || ''),
          stream: 'bars',
          timeframe: String(node.config.timeframe || workflow.executionProfile.timeframe || ''),
          historyLookback: String(node.config.historyLookback || node.config.duration || workflow.executionProfile.duration || ''),
          realtimeRequired: node.config.realtimeRequired !== false,
          source: node.nodeId
        });
      } else if (node.type === 'source.market_quote') {
        appendSubscription({
          symbol: String(node.config.symbol || workflow.executionProfile.symbol || ''),
          stream: 'ticker',
          historyLookback: String(node.config.historyLookback || workflow.executionProfile.duration || ''),
          realtimeRequired: node.config.realtimeRequired !== false,
          source: node.nodeId
        });
      } else if (node.type === 'content.news_fetch') {
        appendSubscription({
          symbol: String(node.config.symbol || workflow.executionProfile.symbol || ''),
          stream: 'news',
          historyLookback: String(node.config.historyLookback || workflow.executionProfile.duration || ''),
          realtimeRequired: node.config.realtimeRequired !== false,
          source: node.nodeId
        });
      }
    });
    return subscriptions;
  }

  workflow.nodes.forEach((node) => {
    if (node.type === 'input.market_bars') {
      appendSubscription({
        symbol: String(node.config.symbol || workflow.executionProfile.symbol || ''),
        stream: 'bars',
        timeframe: String(node.config.timeframe || workflow.executionProfile.timeframe || ''),
        historyLookback: String(node.config.historyLookback || node.config.duration || workflow.executionProfile.duration || ''),
        realtimeRequired: node.config.realtimeRequired !== false,
        source: node.nodeId
      });
    }
  });

  appendSubscription({
    symbol: workflow.executionProfile.symbol,
    stream: 'bars',
    timeframe: workflow.executionProfile.timeframe,
    historyLookback: workflow.executionProfile.duration,
    realtimeRequired: true,
    source: 'execution_profile'
  });
  return subscriptions;
};

const subscriptionDisplayLabel = (subscription: StudioSubscriptionTargetDefinition): string =>
  subscription.stream === 'bars'
    ? `${subscription.symbol}:${subscription.stream}:${subscription.timeframe ?? 'unknown'}`
    : `${subscription.symbol}:${subscription.stream}`;

const buildDefaultRiskSpec = (workflow?: StudioWorkflowDefinition | null): Record<string, unknown> => ({
  schemaVersion: 'risk.v2',
  riskSpecId: 'risk.default.minimal_guardrails',
  enabled: true,
  mode: 'strategy_first',
  scope: 'strategy',
  target: {
    workflowId: workflow?.workflowId ?? null,
    strategyId: workflow?.metadata?.strategyId ?? workflow?.workflowId ?? null,
    symbols: workflow?.universeSpec?.symbols ?? [],
    assetClass: workflow?.universeSpec?.instrumentType ?? workflow?.workflowConfig?.assetFamily ?? null
  },
  rules: {
    preEntry: [
      { ruleId: 'daily_trade_limit.default', type: 'daily_trade_limit', enabled: true, params: { maxTradesPerDay: 5 } },
      {
        ruleId: 'market_close_protection.default',
        type: 'market_close_protection',
        enabled: false,
        params: {
          sessions: [],
          timezone: '',
          marketCloseTime: '',
          marketReopenTime: '',
          noEntryBeforeCloseMinutes: 60,
          forceCloseBeforeCloseMinutes: 30,
          forceClosePosition: true
        }
      }
    ],
    order: [
      { ruleId: 'max_order_quantity.default', type: 'max_order_quantity', enabled: true, params: { maxQuantity: 1 } },
      { ruleId: 'max_risk_per_trade.default', type: 'max_risk_per_trade', enabled: true, params: { maxRiskPerTrade: 100 } }
    ],
    position: [
      {
        ruleId: 'max_symbol_position.default',
        type: 'max_symbol_position',
        enabled: true,
        params: { maxSymbolPosition: defaultMaxSymbolPositionForWorkflow(workflow) }
      }
    ],
    account: [{ ruleId: 'daily_max_loss.default', type: 'daily_max_loss', enabled: true, params: { maxDailyLoss: 500 } }]
  },
  arbitration: { decisionPolicy: 'most_restrictive', blockOnCritical: true },
  telemetry: { emitDecisionTrace: true, emitRuleBreakdown: true }
});

const DEFAULT_EE_SPEC = {
  schemaVersion: 'ee.v2',
  eeSpecId: 'ee.default.layered_v2',
  enabled: true,
  mode: 'strategy_first',
  strategyEESpec: {
    scope: 'strategy_position',
    target: { workflowId: null, strategyId: null, symbols: [], positionScope: 'strategy_symbol_position' },
    runtime: {
      evaluationFrequency: 'on_bar_close',
      timeframe: '5m',
      priceSource: 'last',
      allowIntrabarRiskExit: true,
      allowIntrabarProfitUpdate: false
    },
    layers: {
      risk: [
        {
          ruleId: 'hard_stop.fixed_points',
          layer: 'risk',
          type: 'hardStop',
          enabled: true,
          params: { mode: 'fixed_points', value: 10, unit: 'points', orderType: 'stop_market', triggerMode: 'realtime_price', orderLink: 'broker_side_oco_preferred' }
        }
      ],
      profit: [
        {
          ruleId: 'take_profit.rr',
          layer: 'profit',
          type: 'takeProfit',
          enabled: true,
          params: { mode: 'risk_reward', rr: 2, action: 'exit_position', orderType: 'limit', triggerMode: 'realtime_price', orderLink: 'broker_side_oco_preferred' }
        },
        {
          ruleId: 'break_even.after_rr',
          layer: 'profit',
          type: 'breakEven',
          enabled: true,
          params: { activateAtRR: 1, offset: 0, unit: 'points', onceOnly: true, triggerMode: 'bar_close_confirmed', monitorTimeframe: '5m' }
        }
      ],
      state: []
    },
    arbitration: {
      decisionPolicy: 'highest_priority',
      profitLayerMayOnlyTightenRisk: true,
      oneCloseActionPerEvaluation: true
    },
    telemetry: { emitDecisionTrace: true, emitStateSnapshot: true }
  },
};

const DEFAULT_ORDER_SPEC = {
  schemaVersion: 'order.v2',
  id: 'order_spec.marketable_limit_exit_protection',
  type: 'NON_OPTION_ORDER_SPEC',
  enabled: true,
  mode: 'paper_or_research_only',
  defaults: { orderType: 'limit', timeInForce: 'DAY', allowLiveOrders: false, requiresHumanReview: true },
  capabilities: { allowedOrderTypes: ['MKT', 'LMT'], brokerSupportsStopOrders: false, brokerSupportsTakeProfitOrders: false },
  entry: { mode: 'MARKETABLE_LIMIT', limitFormula: 'bid_ask_mid', fallback: 'REPRICE_ONCE' },
  exit: { mode: 'MARKETABLE_LIMIT', limitFormula: 'bid_ask_mid', fallback: 'REPRICE_ONCE' },
  riskGuards: { maxSlippageTicks: 1, rejectIfStaleQuoteSeconds: 10 },
  exitProtection: {
    enabled: true,
    scope: 'strategy_symbol_position',
    tickSize: 0.25,
    trigger: { mode: 'pre_cross', priceSource: 'bid_ask', preExitTicks: 4, staleQuoteRejectMs: 1000 },
    execution: {
      primaryOrderType: 'LMT',
      limitPolicy: 'marketable_limit',
      maxInitialSlippageTicks: 8,
      retry: { enabled: true, timeoutMs: 400, maxAttempts: 3, widenTicksPerAttempt: 4, cancelBeforeReplace: true },
      marketFallback: { enabled: false, requiresHumanReview: false, afterAttempts: 3, afterElapsedMs: 1500 }
    },
    fastMarketGuard: { enabled: true, lookbackMs: 1000, maxAdverseTicks: 12, action: 'wide_limit', wideLimitSlippageTicks: 20 },
    failurePolicy: { freezeNewEntriesUntilFlat: true, emitAuditEvent: true, blockOnMissingQuote: true, blockOnUnsupportedOrderType: true },
    telemetry: { emitExecutionTrace: true, emitAttemptEvents: true }
  }
};

const DEFAULT_SIMULATION_SPEC = {
  schemaVersion: 'simulation.v2',
  enabled: true,
  mode: 'shadow',
  enforcementMode: 'shadow',
  defaultProfileId: 'default_historical_replay',
  profiles: [
    {
      profileId: 'default_historical_replay',
      name: 'Default Historical Replay',
      simulationType: 'HISTORICAL_REPLAY',
      dataSource: { type: 'HISTORICAL_BARS', subscriptionRefs: [], lookbackDays: 60 },
      executionModel: { fillModel: 'NEXT_BAR_OPEN', slippageModel: 'FIXED_TICKS', fixedSlippageTicks: 1, commissionModel: 'IBKR_DEFAULT' },
      riskModel: { useRiskSpec: true },
      exitModel: { useEESpec: true },
      orderModel: { useOrderSpec: true }
    }
  ]
};

const normalizeSimulationMode = (value: unknown): string => {
  const token = String(value ?? '').trim().toLowerCase().replace(/-/g, '_');
  if (['shadow', 'dry_run', 'dry_run_shadow'].includes(token)) {
    return 'shadow';
  }
  if (['advisory', 'advise', 'warn', 'warning'].includes(token)) {
    return 'advisory';
  }
  if (['block', 'blocking'].includes(token)) {
    return 'block';
  }
  if (['degrade', 'degraded'].includes(token)) {
    return 'degrade';
  }
  return 'shadow';
};

const isUnimplementedSimulationTemplateId = (templateId: unknown): boolean => {
  const value = String(templateId ?? '').trim();
  return value === 'simulation_template.shadow_live' || value === 'shadow_live';
};

const isUnimplementedSimulationProfile = (profile: Record<string, unknown>): boolean => {
  const dataSource = asRecord(profile.dataSource);
  return (
    String(profile.profileId ?? '').trim() === 'shadow_live'
    || String(profile.simulationType ?? '').trim() === 'DRY_RUN_SHADOW'
    || String(dataSource.type ?? '').trim() === 'LIVE_FEED'
  );
};

const stripUnimplementedSimulationSpecSettings = (spec: Record<string, unknown>): Record<string, unknown> => {
  const profiles = Array.isArray(spec.profiles)
    ? spec.profiles.map((profile) => asRecord(profile)).filter((profile) => !isUnimplementedSimulationProfile(profile))
    : [];
  const nextSpec: Record<string, unknown> = {
    ...spec,
    profiles
  };
  if (isUnimplementedSimulationTemplateId(nextSpec.templateId)) {
    delete nextSpec.templateId;
  }
  if (String(nextSpec.defaultProfileId ?? '').trim() === 'shadow_live') {
    const firstProfileId = String(profiles[0]?.profileId ?? '').trim();
    if (firstProfileId) {
      nextSpec.defaultProfileId = firstProfileId;
    } else {
      delete nextSpec.defaultProfileId;
    }
  }
  return nextSpec;
};

const normalizeSimulationSpec = (spec?: Record<string, unknown> | null): Record<string, unknown> => {
  const current = asRecord(spec);
  const mode = normalizeSimulationMode(current.mode ?? current.enforcementMode);
  const profiles = Array.isArray(current.profiles) && current.profiles.length
    ? current.profiles
    : cloneJson(DEFAULT_SIMULATION_SPEC.profiles);
  return stripUnimplementedSimulationSpecSettings({
    ...cloneJson(DEFAULT_SIMULATION_SPEC),
    ...current,
    schemaVersion: String(current.schemaVersion ?? DEFAULT_SIMULATION_SPEC.schemaVersion),
    enabled: current.enabled ?? DEFAULT_SIMULATION_SPEC.enabled,
    mode,
    enforcementMode: mode,
    defaultProfileId: current.defaultProfileId ?? DEFAULT_SIMULATION_SPEC.defaultProfileId,
    profiles
  });
};

const mergeOrderSpecDefaults = (spec?: Record<string, unknown> | null): Record<string, unknown> => {
  const current = asRecord(spec);
  const defaults = cloneJson(DEFAULT_ORDER_SPEC);
  const currentExitProtection = asRecord(current.exitProtection);
  const defaultExitProtection = asRecord(defaults.exitProtection);
  const currentExecution = asRecord(currentExitProtection.execution);
  const defaultExecution = asRecord(defaultExitProtection.execution);
  return {
    ...defaults,
    ...current,
    schemaVersion: 'order.v2',
    defaults: {
      ...asRecord(defaults.defaults),
      ...asRecord(current.defaults)
    },
    capabilities: {
      ...asRecord(defaults.capabilities),
      ...asRecord(current.capabilities),
      allowedOrderTypes: Array.isArray(asRecord(current.capabilities).allowedOrderTypes)
        ? asRecord(current.capabilities).allowedOrderTypes
        : asRecord(defaults.capabilities).allowedOrderTypes
    },
    riskGuards: {
      ...asRecord(defaults.riskGuards),
      ...asRecord(current.riskGuards)
    },
    entry: {
      ...asRecord(defaults.entry),
      ...asRecord(current.entry)
    },
    exit: {
      ...asRecord(defaults.exit),
      ...asRecord(current.exit)
    },
    exitProtection: {
      ...defaultExitProtection,
      ...currentExitProtection,
      enabled: currentExitProtection.enabled ?? defaultExitProtection.enabled,
      trigger: {
        ...asRecord(defaultExitProtection.trigger),
        ...asRecord(currentExitProtection.trigger)
      },
      execution: {
        ...defaultExecution,
        ...currentExecution,
        retry: {
          ...asRecord(defaultExecution.retry),
          ...asRecord(currentExecution.retry)
        },
        marketFallback: {
          ...asRecord(defaultExecution.marketFallback),
          ...asRecord(currentExecution.marketFallback)
        }
      },
      fastMarketGuard: {
        ...asRecord(defaultExitProtection.fastMarketGuard),
        ...asRecord(currentExitProtection.fastMarketGuard)
      },
      failurePolicy: {
        ...asRecord(defaultExitProtection.failurePolicy),
        ...asRecord(currentExitProtection.failurePolicy)
      },
      telemetry: {
        ...asRecord(defaultExitProtection.telemetry),
        ...asRecord(currentExitProtection.telemetry)
      }
    }
  };
};

type RuntimeRulesRiskChoice = 'minimal_guardrails';
type RuntimeRulesEeChoice = 'intraday_trend_atr_trailing' | 'layered_v2';

const DEFAULT_RUNTIME_RULES_RISK_CHOICE: RuntimeRulesRiskChoice = 'minimal_guardrails';
const DEFAULT_RUNTIME_RULES_EE_CHOICE: RuntimeRulesEeChoice = 'intraday_trend_atr_trailing';

const readNodePositions = (workflow: StudioWorkflowDefinition | null): Record<string, NodePosition> => {
  if (!workflow || !workflow.layout || typeof workflow.layout !== 'object') {
    return {};
  }
  const layout = workflow.layout as Record<string, unknown>;
  const candidate = (layout.nodePositions ?? layout.nodes) as Record<string, unknown> | undefined;
  if (!candidate || typeof candidate !== 'object') {
    return {};
  }
  const positions: Record<string, NodePosition> = {};
  Object.entries(candidate).forEach(([nodeId, value]) => {
    if (!value || typeof value !== 'object') {
      return;
    }
    const raw = value as Record<string, unknown>;
    const x = Number(raw.x);
    const y = Number(raw.y);
    positions[nodeId] = {
      x: Number.isFinite(x) ? x : 0,
      y: Number.isFinite(y) ? y : 0
    };
  });
  return positions;
};

const autoLayoutPositions = (nodes: StudioWorkflowNodeDefinition[]): Record<string, NodePosition> => {
  const positions: Record<string, NodePosition> = {};
  nodes.forEach((node, index) => {
    positions[node.nodeId] = {
      x: 32 + (index % 3) * 280,
      y: 32 + Math.floor(index / 3) * 160
    };
  });
  return positions;
};

const withNodePositions = (
  workflow: StudioWorkflowDefinition,
  positions: Record<string, NodePosition>
): StudioWorkflowDefinition => ({
  ...workflow,
  layout: {
    ...(workflow.layout ?? {}),
    nodePositions: positions,
    nodes: positions
  }
});

const buildFlowNodeStatus = (nodeId: string, runNodes: StudioWorkflowNodeRun[]): string => {
  const runState = runNodes.find((item) => item.nodeId === nodeId);
  if (!runState) {
    return 'Not run';
  }
  return runState.status;
};

const buildFlowNodes = (
  workflow: StudioWorkflowDefinition | null,
  positions: Record<string, NodePosition>,
  runNodes: StudioWorkflowNodeRun[]
): Array<ReactFlowNode<FlowNodeData>> => {
  if (!workflow) {
    return [];
  }
  return workflow.nodes.map((node, index) => {
    const position = positions[node.nodeId] ?? autoLayoutPositions(workflow.nodes)[node.nodeId] ?? { x: 32 + index * 40, y: 32 };
    const summary: string[] = [];
    const symbol = node.config?.symbol;
    const timeframe = node.config?.timeframe;
    if (typeof symbol === 'string' && symbol.trim()) {
      summary.push(`Symbol: ${symbol.trim()}`);
    }
    if (typeof timeframe === 'string' && timeframe.trim()) {
      summary.push(`Timeframe: ${timeframe.trim()}`);
    }
    if (!summary.length && node.description) {
      summary.push(node.description);
    }
    return {
      id: node.nodeId,
      position,
      draggable: true,
      sourcePosition: Position.Right,
      targetPosition: Position.Left,
      data: {
        title: node.title,
        nodeType: node.type,
        statusLabel: buildFlowNodeStatus(node.nodeId, runNodes),
        summary
      },
      style: {
        width: CANVAS_NODE_WIDTH,
        minHeight: CANVAS_NODE_HEIGHT
      }
    };
  });
};

const buildFlowEdges = (workflow: StudioWorkflowDefinition | null): ReactFlowEdge[] => {
  if (!workflow) {
    return [];
  }
  return workflow.edges.map((edge, index) => ({
    id: `${edge.fromNodeId}-${edge.toNodeId}-${edge.toInputKey}-${index}`,
    source: edge.fromNodeId,
    target: edge.toNodeId,
    label: edge.toInputKey,
    type: 'smoothstep',
    markerEnd: { type: MarkerType.ArrowClosed }
  }));
};

function ArtifactCandlesChart({
  bars,
  markers,
  onLoadEarlier,
  onLoadLater
}: {
  bars: ArtifactChartBar[];
  markers: ArtifactChartMarker[];
  onLoadEarlier?: () => void;
  onLoadLater?: () => void;
}) {
  const width = 760;
  const height = 260;
  const padding = { top: 16, right: 16, bottom: 30, left: 44 };
  const normalizedBars = bars
    .map((item) => ({
      timestamp: item.timestamp ?? item.time ?? null,
      open: parseChartNumber(item.open),
      high: parseChartNumber(item.high),
      low: parseChartNumber(item.low),
      close: parseChartNumber(item.close)
    }))
    .filter(
      (item): item is { timestamp: string | number | null; open: number; high: number; low: number; close: number } =>
        item.open !== null && item.high !== null && item.low !== null && item.close !== null
    );

  if (!normalizedBars.length) {
    return <div className={styles.empty}>No candle data available.</div>;
  }

  const priceValues = normalizedBars.flatMap((item) => [item.high, item.low]);
  const minPrice = Math.min(...priceValues);
  const maxPrice = Math.max(...priceValues);
  const priceSpan = Math.max(maxPrice - minPrice, Math.max(maxPrice * 0.01, 1));
  const plotWidth = width - padding.left - padding.right;
  const plotHeight = height - padding.top - padding.bottom;
  const candleGap = plotWidth / normalizedBars.length;
  const candleWidth = Math.max(4, Math.min(14, candleGap * 0.58));
  const mapY = (price: number) => padding.top + ((maxPrice - price) / priceSpan) * plotHeight;

  const markerDots = markers
    .map((marker, index) => {
      const markerTimestamp = marker.timestamp == null ? null : new Date(marker.timestamp).getTime();
      const targetIndex = normalizedBars.findIndex((bar) => {
        const barTimestamp = bar.timestamp == null ? null : new Date(bar.timestamp).getTime();
        return markerTimestamp !== null && Number.isFinite(markerTimestamp) && markerTimestamp === barTimestamp;
      });
      if (targetIndex < 0) {
        return null;
      }
      const targetBar = normalizedBars[targetIndex];
      const side = marker.side === 'sell' ? 'sell' : 'buy';
      const markerPrice = parseChartNumber(marker.price) ?? (side === 'buy' ? targetBar.low : targetBar.high);
      const x = padding.left + targetIndex * candleGap + candleGap / 2;
      const y = mapY(markerPrice);
      return {
        id: marker.id ?? String(index),
        x,
        y,
        side,
        label: marker.label ?? (marker.positionEffect === 'close' ? 'C' : 'O')
      };
    })
    .filter((item): item is { id: string; x: number; y: number; side: 'buy' | 'sell'; label: string } => item !== null);

  const yTicks = Array.from({ length: 5 }, (_, index) => minPrice + (priceSpan * index) / 4);
  const xTickIndexes = Array.from(new Set([0, Math.floor(normalizedBars.length / 3), Math.floor((normalizedBars.length * 2) / 3), normalizedBars.length - 1]))
    .filter((value) => value >= 0 && value < normalizedBars.length);

  return (
    <div
      className={styles.chartPanel}
      onWheel={(event) => {
        if (Math.abs(event.deltaX) < Math.abs(event.deltaY) || Math.abs(event.deltaX) < 24) {
          return;
        }
        if (event.deltaX < 0) {
          onLoadEarlier?.();
        } else {
          onLoadLater?.();
        }
      }}
    >
      <svg viewBox={`0 0 ${width} ${height}`} className={styles.chartSvg} role="img" aria-label="Artifact candle chart">
        <rect x="0" y="0" width={width} height={height} rx="16" fill="#ffffff" />
        {yTicks.map((tick) => {
          const y = mapY(tick);
          return (
            <g key={tick}>
              <line x1={padding.left} x2={width - padding.right} y1={y} y2={y} stroke="rgba(148, 163, 184, 0.25)" strokeDasharray="4 6" />
              <text x={padding.left - 8} y={y + 4} textAnchor="end" fontSize="11" fill="#64748b">
                {tick.toFixed(2)}
              </text>
            </g>
          );
        })}
        {normalizedBars.map((bar, index) => {
          const x = padding.left + index * candleGap + candleGap / 2;
          const wickTop = mapY(bar.high);
          const wickBottom = mapY(bar.low);
          const openY = mapY(bar.open);
          const closeY = mapY(bar.close);
          const bodyTop = Math.min(openY, closeY);
          const bodyHeight = Math.max(Math.abs(closeY - openY), 2);
          const color = bar.close >= bar.open ? '#14b8a6' : '#ef4444';
          return (
            <g key={`${bar.timestamp ?? index}`}>
              <line x1={x} x2={x} y1={wickTop} y2={wickBottom} stroke={color} strokeWidth="1.5" />
              <rect x={x - candleWidth / 2} y={bodyTop} width={candleWidth} height={bodyHeight} rx="2" fill={color} opacity="0.92" />
            </g>
          );
        })}
        {markerDots.map((marker) => (
          <g key={marker.id}>
            <polygon
              points={
                marker.side === 'buy'
                  ? `${marker.x},${marker.y} ${marker.x - 6},${marker.y + 10} ${marker.x + 6},${marker.y + 10}`
                  : `${marker.x},${marker.y} ${marker.x - 6},${marker.y - 10} ${marker.x + 6},${marker.y - 10}`
              }
              fill={marker.side === 'buy' ? '#16a34a' : '#dc2626'}
              stroke={marker.side === 'buy' ? '#064e3b' : '#7f1d1d'}
              strokeWidth="0.8"
            />
            <text
              x={marker.x}
              y={marker.side === 'buy' ? marker.y + 7 : marker.y - 3}
              textAnchor="middle"
              fontSize="8"
              fontWeight="800"
              fill="#ffffff"
              stroke="rgba(15, 23, 42, 0.32)"
              strokeWidth="0.6"
              paintOrder="stroke fill"
            >
              {marker.label}
            </text>
          </g>
        ))}
        {xTickIndexes.map((index) => {
          const x = padding.left + index * candleGap + candleGap / 2;
          const label = formatCompactTimestamp(normalizedBars[index]?.timestamp ?? null);
          return (
            <text key={`${label}-${index}`} x={x} y={height - 10} textAnchor="middle" fontSize="11" fill="#64748b">
              {label}
            </text>
          );
        })}
      </svg>
    </div>
  );
}

interface StudioWorkbenchPageProps {
  initialView?: StudioView;
}

function StudioWorkbenchPage({ initialView = 'workflows' }: StudioWorkbenchPageProps) {
  const dispatch = useAppDispatch();
  const { language, setLanguage } = useI18n();
  const activeView = useAppSelector((state) => state.studioShell.activeView);
  const navigate = useNavigate();
  // The Redux default is "workflows".  Do not let that transient default load
  // the workflow workspace when a deep link (for example /research) selected
  // another view.
  const [viewInitialized, setViewInitialized] = useState(false);

  useEffect(() => {
    dispatch(setActiveView(initialView));
    setViewInitialized(true);
  }, [dispatch, initialView]);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [agentDialogError, setAgentDialogError] = useState<string | null>(null);

  const [systemInfo, setSystemInfo] = useState<StudioSystemInfo | null>(null);
  const [cloudOverview, setCloudOverview] = useState<CloudPrincipalOverview | null>(null);
  // Agents is a Cloud Admin-only operational workspace. Membership plans never
  // grant access, regardless of their Studio or AI entitlements.
  const canAccessAgents = cloudOverview?.isAdmin === true;
  const [cloudSubscription, setCloudSubscription] = useState<CloudSubscriptionSummary | null>(null);
  const [cloudCredits, setCloudCredits] = useState<CloudCreditSummary | null>(null);
  const [creditLedger, setCreditLedger] = useState<CloudCreditLedgerEntry[]>([]);
  const [studioCloudConfig, setStudioCloudConfig] = useState<StudioCloudConfigResponse | null>(null);
  const [creditIntroOpen, setCreditIntroOpen] = useState(false);
  const [upgradeContext, setUpgradeContext] = useState<UpgradeContext | null>(null);
  const [membershipPlans, setMembershipPlans] = useState<CloudMembershipPlan[]>([]);
  const [checkoutOpening, setCheckoutOpening] = useState(false);
  const [changePasswordOpen, setChangePasswordOpen] = useState(false);
  const [changePasswordSubmitting, setChangePasswordSubmitting] = useState(false);
  const [runtimeAuthorizationOpen, setRuntimeAuthorizationOpen] = useState(false);
  const [runtimeBindToken, setRuntimeBindToken] = useState<string | null>(null);
  const [accountMenuOpen, setAccountMenuOpen] = useState(false);
  const [feedbackModalOpen, setFeedbackModalOpen] = useState(false);
  const [feedbackTopic, setFeedbackTopic] = useState<(typeof FEEDBACK_TOPIC_OPTIONS)[number]['value']>('usage_problem');
  const [feedbackMessage, setFeedbackMessage] = useState('');
  const [feedbackSubmitting, setFeedbackSubmitting] = useState(false);
  const accountMenuRef = useRef<HTMLDivElement | null>(null);
  const [workflows, setWorkflows] = useState<StudioWorkflowSummary[]>([]);
  const [workflowsWorkflowItems, setWorkflowsWorkflowItems] = useState<StudioWorkflowSummary[]>([]);
  const [workflowsWorkflowPage, setWorkflowsWorkflowPage] = useState(1);
  const [workflowsWorkflowTotal, setWorkflowsWorkflowTotal] = useState(0);
  const [loadingWorkflowsWorkflows, setLoadingWorkflowsWorkflows] = useState(false);
  const [loadingMoreWorkflowsWorkflows, setLoadingMoreWorkflowsWorkflows] = useState(false);
  const [workflowsWorkflowAvailability, setWorkflowsWorkflowAvailability] = useState<'available' | 'all'>('available');
  const [isWorkflowsWorkflowRailCollapsed, setIsWorkflowsWorkflowRailCollapsed] = useState(false);
  const [workflowsWorkflowSearchText, setWorkflowsWorkflowSearchText] = useState('');
  const [workflowsWorkflowQuery, setWorkflowsWorkflowQuery] = useState('');
  const [workflowsWorkflowSearchHistory, setWorkflowsWorkflowSearchHistory] = useState<string[]>(() =>
    readSearchHistory(WORKFLOW_SEARCH_HISTORY_STORAGE_KEY)
  );
  const [workflowDetail, setWorkflowDetail] = useState<StudioWorkflowDetailResponse | null>(null);
  const [workflowDraft, setWorkflowDraft] = useState<StudioWorkflowDefinition | null>(null);
  const [selectedWorkflowId, setSelectedWorkflowId] = useState<string | null>(null);
  const skipNextWorkflowDetailLoadRef = useRef<string | null>(null);

  useEffect(() => {
    if (cloudOverview && !canAccessAgents && activeView === 'agents') {
      navigate(STUDIO_VIEW_PATHS.workflows, { replace: true });
    }
  }, [activeView, canAccessAgents, cloudOverview, navigate]);

  useEffect(() => {
    if (!accountMenuOpen) {
      return undefined;
    }
    const handlePointerDown = (event: MouseEvent) => {
      if (!accountMenuRef.current?.contains(event.target as Node)) {
        setAccountMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', handlePointerDown);
    return () => document.removeEventListener('mousedown', handlePointerDown);
  }, [accountMenuOpen]);
  const feedbackModalDismiss = useTopModalDismiss(feedbackModalOpen, () => {
    if (!feedbackSubmitting) {
      setFeedbackModalOpen(false);
    }
  });
  const [loadingWorkflowDetail, setLoadingWorkflowDetail] = useState(false);
  const [selectedEditorNodeId, setSelectedEditorNodeId] = useState<string | null>(null);
  const [backtestWorkflowId, setBacktestWorkflowId] = useState<string | null>(null);
  const [backtestRunId, setBacktestRunId] = useState<string | null>(null);
  const [backtestCreateNonce, setBacktestCreateNonce] = useState(0);
  const [simulationWorkflowId, setSimulationWorkflowId] = useState<string | null>(null);
  const [simulationWorkflowVersion, setSimulationWorkflowVersion] = useState<number | null>(null);
  const [simulationPrefill, setSimulationPrefill] = useState<StudioSimulationPrefill | null>(null);
  const [simulationRunId, setSimulationRunId] = useState<string | null>(null);
  const [simulationCreateNonce, setSimulationCreateNonce] = useState(0);
  const [specSummary, setSpecSummary] = useState<StudioSpecSummaryResponse | null>(null);
  const [riskSpecSummary, setRiskSpecSummary] = useState<StudioRiskSpecSummaryResponse | null>(null);
  const [simulationTemplates, setSimulationTemplates] = useState<StudioSimulationTemplate[]>([]);
  const [workflowRun, setWorkflowRun] = useState<StudioWorkflowRunState | null>(null);
  const [workflowRuns, setWorkflowRuns] = useState<StudioWorkflowRunState[]>([]);
  const workflowRunIdRef = useRef<string | null>(null);
  const workflowRunPollTimerRef = useRef<number | null>(null);
  const notifiedWorkflowRunFailureIdsRef = useRef<Set<string>>(new Set());
  const runMenuRef = useRef<HTMLDetailsElement | null>(null);
  const [isRunMenuOpen, setIsRunMenuOpen] = useState(false);
  const [runNodes, setRunNodes] = useState<StudioWorkflowNodeRun[]>([]);
  const [selectedRunNodeId, setSelectedRunNodeId] = useState<string | null>(null);
  const [selectedRunNodeDetail, setSelectedRunNodeDetail] = useState<StudioWorkflowNodeRun | null>(null);
  const [artifactPreview, setArtifactPreview] = useState<StudioArtifactPreviewResponse | null>(null);
  const [artifactPage, setArtifactPage] = useState<StudioArtifactPageResponse | null>(null);
  const [artifactChart, setArtifactChart] = useState<StudioArtifactChartResponse | null>(null);
  const [artifactChartOffset, setArtifactChartOffset] = useState(0);
  const [designerSignalChart, setDesignerSignalChart] = useState<StudioArtifactChartResponse | null>(null);
  const [designerSignalChartLoading, setDesignerSignalChartLoading] = useState(false);

  useEffect(() => {
    setArtifactChartOffset(0);
  }, [selectedRunNodeId, workflowRun?.runId]);

  useEffect(() => {
    workflowRunIdRef.current = workflowRun?.runId ?? null;
  }, [workflowRun?.runId]);

  const clearWorkflowRunPolling = useCallback(() => {
    if (typeof window === 'undefined' || workflowRunPollTimerRef.current === null) {
      return;
    }
    window.clearTimeout(workflowRunPollTimerRef.current);
    workflowRunPollTimerRef.current = null;
  }, []);

  useEffect(() => clearWorkflowRunPolling, [clearWorkflowRunPolling]);

  const [validationResult, setValidationResult] = useState<StudioWorkflowValidateResponse | null>(null);
  const [signalRuleEngineSchema, setSignalRuleEngineSchema] = useState<StudioSignalRuleEngineSchemaResponse | null>(null);
  const [signalRuleEngineOperators, setSignalRuleEngineOperators] = useState<StudioSignalRuleEngineOperatorListResponse | null>(null);
  const [signalRuleEngineValidation, setSignalRuleEngineValidation] = useState<StudioSignalRuleEngineValidateResponse | null>(null);
  const [signalRuleEngineValidationError, setSignalRuleEngineValidationError] = useState<string | null>(null);
  const [validatingSignalRuleEngine, setValidatingSignalRuleEngine] = useState(false);
  const [bindingResolution, setBindingResolution] = useState<StudioWorkflowBindingResolutionResponse | null>(null);
  const [nodeDebugResult, setNodeDebugResult] = useState<StudioWorkflowNodeRun | null>(null);
  const [stageJobs, setStageJobs] = useState<Record<string, StudioStageJobStatusResponse>>({});

  const [detailTab, setDetailTab] = useState<WorkflowDetailTab>('designer');
  const [relatedBacktestRuns, setRelatedBacktestRuns] = useState<StudioBacktestRunSummary[]>([]);
  const [relatedBacktestTotal, setRelatedBacktestTotal] = useState(0);
  const [loadingRelatedBacktests, setLoadingRelatedBacktests] = useState(false);
  const [relatedSimulationRuns, setRelatedSimulationRuns] = useState<StudioSimulationRunSummary[]>([]);
  const [relatedSimulationTotal, setRelatedSimulationTotal] = useState(0);
  const [loadingRelatedSimulations, setLoadingRelatedSimulations] = useState(false);
  const [selectedStageId, setSelectedStageId] = useState<StageId>('screener');
  const [configEditorDraft, setConfigEditorDraft] = useState<ConfigEditorDraft>(null);
  const [configAddDraft, setConfigAddDraft] = useState<ConfigAddDraft>(null);
  const [specEditorKind, setSpecEditorKind] = useState<SpecEditorKind | null>(null);
  const [specEditorDraft, setSpecEditorDraft] = useState<Record<string, unknown>>({});
  const [riskTemplates, setRiskTemplates] = useState<StudioSpecTemplateListResponse['items']>([]);
  const [eeTemplates, setEeTemplates] = useState<StudioSpecTemplateListResponse['items']>([]);
  const [riskEeValidation, setRiskEeValidation] = useState<StudioRiskEEValidateResponse | null>(null);
  const [effectiveRuntimePreview, setEffectiveRuntimePreview] = useState<StudioEffectiveRuntimePreviewResponse | null>(null);
  const [eeCalculationPreview, setEeCalculationPreview] = useState<StudioEECalculationPreviewResponse | null>(null);
  const [recalculatingEePreview, setRecalculatingEePreview] = useState(false);
  const eeCalculationPreviewWorkflowRef = useRef<string | null>(null);
  const [validatingRuntimeRules, setValidatingRuntimeRules] = useState(false);
  const [agentDialogMode, setAgentDialogMode] = useState<AgentDialogMode | null>(null);
  const [agentResearchSource, setAgentResearchSource] = useState<StudioResearchSource | null>(null);
  const [missingAgentResearchWorkflowIds, setMissingAgentResearchWorkflowIds] = useState<Set<string>>(() => new Set());
  const [agentPrompt, setAgentPrompt] = useState('');
  const [agentAttachments, setAgentAttachments] = useState<AgentAttachment[]>([]);
  const [agentSession, setAgentSession] = useState<StudioAgentSession | null>(null);
  const [agentRuns, setAgentRuns] = useState<StudioAgentRun[]>([]);
  const [agentSessions, setAgentSessions] = useState<StudioAgentSessionListResponse['items']>([]);
  const [selectedAgentHistorySessionId, setSelectedAgentHistorySessionId] = useState<string | null>(null);
  const [agentHistoryPrompt, setAgentHistoryPrompt] = useState('');
  const [agentHistoryBusy, setAgentHistoryBusy] = useState(false);
  const [agentHistoryError, setAgentHistoryError] = useState<string | null>(null);
  const [isAgentHistoryArtifactsOpen, setIsAgentHistoryArtifactsOpen] = useState(false);
  const [visibleAgentHistoryCount, setVisibleAgentHistoryCount] = useState(10);
  const [workflowEvaluationReport, setWorkflowEvaluationReport] = useState<WorkflowEvaluationReport | null>(null);
  const [agentHistoryDeleteConfirm, setAgentHistoryDeleteConfirm] = useState<{ sessionId: string; title: string } | null>(null);
  const [deletingAgentHistorySessionId, setDeletingAgentHistorySessionId] = useState<string | null>(null);
  const loadedAgentSessionIdsRef = useRef<Set<string>>(new Set());
  const [newWorkflowName, setNewWorkflowName] = useState('');
  const [newWorkflowSourceText, setNewWorkflowSourceText] = useState('');
  const [newWorkflowSourceError, setNewWorkflowSourceError] = useState<string | null>(null);
  const [isWorkflowSourceModalOpen, setIsWorkflowSourceModalOpen] = useState(false);
  const [workflowSourceText, setWorkflowSourceText] = useState('');
  const [workflowSourceError, setWorkflowSourceError] = useState<string | null>(null);
  const [workflowSourceIssues, setWorkflowSourceIssues] = useState<StudioWorkflowValidateResponse['issues']>([]);
  const [isWorkflowVersionsModalOpen, setIsWorkflowVersionsModalOpen] = useState(false);
  const [workflowVersionPage, setWorkflowVersionPage] = useState(1);
  const [workflowVersionView, setWorkflowVersionView] = useState<WorkflowVersionView>('list');
  const [workflowVersions, setWorkflowVersions] = useState<StudioWorkflowVersionListResponse | null>(null);
  const [workflowVersionTreeVersions, setWorkflowVersionTreeVersions] = useState<StudioWorkflowVersionListResponse | null>(null);
  const [loadingWorkflowVersions, setLoadingWorkflowVersions] = useState(false);
  const [loadingWorkflowVersionTree, setLoadingWorkflowVersionTree] = useState(false);
  const [loadingWorkflowVersionNumber, setLoadingWorkflowVersionNumber] = useState<number | null>(null);
  const [workflowDesignerBaseline, setWorkflowDesignerBaseline] = useState<string | null>(null);
  const [workflowDesignerDirtyFromBackend, setWorkflowDesignerDirtyFromBackend] = useState(false);
  const [isPrimaryRailCollapsed, setIsPrimaryRailCollapsed] = useState(false);
  const [isCreateWorkflowOpen, setIsCreateWorkflowOpen] = useState(false);
  const [isWorkflowSaveNotesModalOpen, setIsWorkflowSaveNotesModalOpen] = useState(false);
  const [workflowSaveChangeNote, setWorkflowSaveChangeNote] = useState('');
  const [pendingWorkflowSaveChangeNote, setPendingWorkflowSaveChangeNote] = useState<string | null>(null);
  const [isWorkflowMetadataModalOpen, setIsWorkflowMetadataModalOpen] = useState(false);
  const [workflowMetadataDraft, setWorkflowMetadataDraft] = useState<StudioWorkflowDefinition | null>(null);
  const [isRegistryCollapsed, setIsRegistryCollapsed] = useState(false);
  const [isNodeDetailCollapsed, setIsNodeDetailCollapsed] = useState(false);
  const [isDesignerFullscreen, setIsDesignerFullscreen] = useState(false);
  const [isEdgeAddModalOpen, setIsEdgeAddModalOpen] = useState(false);
  const [isWorkflowSummaryExpanded, setIsWorkflowSummaryExpanded] = useState(false);
  const [isRuntimeConfigExpanded, setIsRuntimeConfigExpanded] = useState(false);
  const [runtimeRulesFixModal, setRuntimeRulesFixModal] = useState<{
    workflow: StudioWorkflowDefinition;
    validation: StudioRiskEEValidateResponse;
  } | null>(null);
  const [runtimeRulesRiskChoice, setRuntimeRulesRiskChoice] = useState<RuntimeRulesRiskChoice>(DEFAULT_RUNTIME_RULES_RISK_CHOICE);
  const [runtimeRulesEeChoice, setRuntimeRulesEeChoice] = useState<RuntimeRulesEeChoice>(DEFAULT_RUNTIME_RULES_EE_CHOICE);
  const [edgeDraft, setEdgeDraft] = useState({
    fromNodeId: '',
    toNodeId: '',
    toInputKey: '',
    fromPath: DEFAULT_EDGE_PATH
  });

  const [creatingWorkflow, setCreatingWorkflow] = useState(false);
  const [savingWorkflow, setSavingWorkflow] = useState(false);
  const [refreshingWorkflowSource, setRefreshingWorkflowSource] = useState(false);
  const [runningWorkflow, setRunningWorkflow] = useState(false);
  const [deletingWorkflowId, setDeletingWorkflowId] = useState<string | null>(null);
  const [archivingWorkflowId, setArchivingWorkflowId] = useState<string | null>(null);
  const [workflowDeleteConfirm, setWorkflowDeleteConfirm] = useState<{ workflowId: string; name: string } | null>(null);
  const [runningStageKey, setRunningStageKey] = useState<string | null>(null);
  const [agentBusy, setAgentBusy] = useState(false);
  const [expandedAgentMessageIds, setExpandedAgentMessageIds] = useState<Set<string>>(() => new Set());
  const [status, setStatus] = useState<string | null>(null);

  const nodeRegistryRef = useRef<StudioNodeRegistryResponse['items']>([]);
  const [nodeRegistry, setNodeRegistry] = useState<StudioNodeRegistryResponse['items']>([]);
  const flowInstanceRef = useRef<ReactFlowInstance | null>(null);
  const workflowsGuide = useOnceGuidance('workflows-layout-v1', !loading && activeView === 'workflows');
  const designerGuide = useOnceGuidance('designer-canvas-v1', !loading && activeView === 'workflows' && Boolean(selectedWorkflowId));

  useEffect(() => {
    fetchStudioCloudConfig()
      .then(setStudioCloudConfig)
      .catch(() => undefined);
  }, []);

  const noteCreditConsumption = useCallback(() => {
    if (typeof window === 'undefined') return;
    const key = 'strategy-studio.guidance.credit-consumption-v1';
    if (window.localStorage.getItem(key) === 'done') return;
    window.localStorage.setItem(key, 'done');
    setCreditIntroOpen(true);
  }, []);

  useEffect(() => {
    if (!isRunMenuOpen || typeof document === 'undefined') {
      return undefined;
    }
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Node && runMenuRef.current?.contains(target)) {
        return;
      }
      setIsRunMenuOpen(false);
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setIsRunMenuOpen(false);
      }
    };
    document.addEventListener('pointerdown', handlePointerDown, true);
    document.addEventListener('keydown', handleKeyDown, true);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown, true);
      document.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [isRunMenuOpen]);

  const flowWrapperRef = useRef<HTMLDivElement | null>(null);
  const agentMessagesRef = useRef<HTMLDivElement | null>(null);
  const agentComposerRef = useRef<HTMLDivElement | null>(null);
  const agentPromptRef = useRef<HTMLTextAreaElement | null>(null);
  const agentAttachmentInputRef = useRef<HTMLInputElement | null>(null);
  const agentHistoryArtifactsRef = useRef<HTMLDivElement | null>(null);
  const workflowDeleteConfirmButtonRef = useRef<HTMLButtonElement | null>(null);
  const agentHistoryDeleteConfirmButtonRef = useRef<HTMLButtonElement | null>(null);
  const refreshAgentRunsForSession = useCallback(async (sessionId: string) => {
    const result = await fetchAgentRuns();
    const nextRuns = (result.items ?? []).filter((run) => run.sessionId === sessionId);
    setAgentRuns((current) => [
      ...nextRuns,
      ...current.filter((run) => run.sessionId !== sessionId)
    ]);
  }, []);
  const reconcileAgentSessionRealtimeState = useCallback(async (sessionId: string) => {
    const [session] = await Promise.all([
      fetchAgentSession(sessionId),
      refreshAgentRunsForSession(sessionId)
    ]);
    setAgentSession((current) => (current?.sessionId === session.sessionId ? session : current));
    setAgentSessions((current) => {
      const index = current.findIndex((item) => item.sessionId === session.sessionId);
      if (index < 0) {
        return [session, ...current];
      }
      const next = current.slice();
      next[index] = session;
      return next;
    });
  }, [refreshAgentRunsForSession]);
  const visibleAgentRuns = useMemo(
    () => getVisibleAgentRunsForSession(agentRuns, agentSession),
    [agentRuns, agentSession]
  );
  const agentRunMessageGroups = useMemo(
    () => buildAgentRunMessageGroups(agentSession, visibleAgentRuns),
    [agentSession, visibleAgentRuns]
  );
  const visibleAgentRunScrollSignature = visibleAgentRuns
    .filter(shouldShowAgentRunProgress)
    .map((run) => `${run.runId}:${run.status}:${Math.round(run.progress)}`)
    .join('|');

  useEffect(() => {
    if (!status) {
      return;
    }
    dispatch(addToast({ message: status, variant: 'success', duration: 3000 }));
  }, [dispatch, status]);

  useEffect(() => {
    if (!error) {
      return;
    }
    dispatch(addToast({ message: error, variant: 'error', duration: 3000 }));
  }, [dispatch, error]);

  useEffect(() => {
    if (!isDesignerFullscreen) {
      return;
    }

    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !hasOpenModal()) {
        setIsDesignerFullscreen(false);
      }
    };

    window.addEventListener('keydown', handleKeyDown);
    window.setTimeout(() => {
      flowInstanceRef.current?.fitView({ padding: 0.12 });
    }, 80);

    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [isDesignerFullscreen]);

  const selectedAgentHistorySession = useMemo(
    () => agentSessions.find((item) => item.sessionId === selectedAgentHistorySessionId) ?? null,
    [agentSessions, selectedAgentHistorySessionId]
  );
  const visibleAgentHistoryRuns = useMemo(
    () => getVisibleAgentRunsForSession(agentRuns, selectedAgentHistorySession),
    [agentRuns, selectedAgentHistorySession]
  );
  const agentHistoryRunMessageGroups = useMemo(
    () => buildAgentRunMessageGroups(selectedAgentHistorySession, visibleAgentHistoryRuns),
    [selectedAgentHistorySession, visibleAgentHistoryRuns]
  );
  const visibleAgentHistorySessions = useMemo(
    () => agentSessions.slice(0, visibleAgentHistoryCount),
    [agentSessions, visibleAgentHistoryCount]
  );
  const knownWorkflowIds = useMemo(
    () => new Set(workflows.map((workflow) => workflow.workflowId).filter(Boolean)),
    [workflows]
  );
  const existingResearchLinkedWorkflowId = useCallback((source: StudioResearchSource | null): string => {
    const workflowId = researchLinkedWorkflowId(source);
    if (!workflowId || missingAgentResearchWorkflowIds.has(workflowId)) {
      return '';
    }
    if (knownWorkflowIds.size > 0 && !knownWorkflowIds.has(workflowId)) {
      return '';
    }
    return workflowId;
  }, [knownWorkflowIds, missingAgentResearchWorkflowIds]);
  const updateAgentSessionSnapshot = useCallback((session: StudioAgentSession) => {
    setAgentSession((current) => (
      current?.sessionId === session.sessionId || selectedAgentHistorySessionId === session.sessionId ? session : current
    ));
    setAgentSessions((current) => {
      const index = current.findIndex((item) => item.sessionId === session.sessionId);
      if (index < 0) {
        return [session, ...current];
      }
      const next = current.slice();
      next[index] = session;
      return next;
    });
  }, [selectedAgentHistorySessionId]);
  const buildAgentDialogContext = useCallback((verifiedResearchWorkflowId?: string): Record<string, unknown> => {
    const context: Record<string, unknown> = {};
    if (agentDialogMode) {
      context.agentMode = agentDialogMode;
    }
    if (agentDialogMode === 'modify-workflow' && workflowDraft) {
      context.workflowId = workflowDraft.workflowId;
      context.workflow = {
        workflowId: workflowDraft.workflowId
      };
    }
    if (agentDialogMode === 'research-workflow' && agentResearchSource) {
      const linkedWorkflowId = verifiedResearchWorkflowId ?? existingResearchLinkedWorkflowId(agentResearchSource);
      context.researchSource = agentResearchSource;
      context.researchIdea = {
        sourceId: agentResearchSource.sourceId,
        title: agentResearchSource.title,
        sourceType: agentResearchSource.sourceType,
        url: agentResearchSource.url ?? null,
        latestEvaluation: agentResearchSource.latestEvaluation ?? null,
        latestAction: agentResearchSource.latestAction ?? null,
        source: agentResearchSource.source
      };
      if (linkedWorkflowId) {
        context.workflow = {
          workflowId: linkedWorkflowId
        };
      }
      context.targetArtifact = 'workflow';
    }
    return context;
  }, [agentDialogMode, agentResearchSource, existingResearchLinkedWorkflowId, workflowDraft]);
  const agentDialogContext = useMemo<Record<string, unknown>>(
    () => buildAgentDialogContext(),
    [buildAgentDialogContext]
  );
  const agentDialogTitle = useMemo(() => {
    if (agentDialogMode === 'research-workflow') {
      return agentResearchSource ? `Idea Workflow Agent: ${agentResearchSource.title}` : 'Idea Workflow Agent';
    }
    if (agentDialogMode === 'modify-workflow') {
      return workflowDraft ? `Workflow Agent: ${workflowDraft.name}` : 'Workflow Agent';
    }
    return 'Strategy Studio V2 Agent';
  }, [agentDialogMode, agentResearchSource, workflowDraft]);
  const buildAgentSessionTitle = useCallback((mode: AgentDialogMode, prompt = ''): string => {
    if (mode === 'research-workflow') {
      return `Idea Workflow: ${normalizeAgentSessionTitlePart(agentResearchSource?.title, 'Research Idea')}`;
    }
    if (mode === 'modify-workflow') {
      return `Revision: ${normalizeAgentSessionTitlePart(workflowDraft?.name, 'Workflow')}`;
    }
    return `New Workflow: ${titleFromAgentPrompt(prompt, 'Untitled Workflow')}`;
  }, [agentResearchSource?.title, workflowDraft?.name]);
  const selectedEditorNode = useMemo(
    () => workflowDraft?.nodes.find((item) => item.nodeId === selectedEditorNodeId) ?? null,
    [selectedEditorNodeId, workflowDraft]
  );
  const runtimeConfigErrorPaths = useMemo(() => {
    const nodeRun = selectedRunNodeDetail ?? runNodes.find((item) => item.nodeId === selectedRunNodeId) ?? null;
    if (!selectedEditorNode || nodeRun?.nodeId !== selectedEditorNode.nodeId || !nodeRun.error) {
      return new Set<string>();
    }
    const paths = new Set<string>();
    for (const match of nodeRun.error.matchAll(/Invalid derived feature [`']([^`']+)[`']/g)) {
      if (match[1]?.trim()) {
        paths.add(`derivedFeatures.${match[1].trim()}`);
      }
    }
    return paths;
  }, [runNodes, selectedEditorNode, selectedRunNodeDetail, selectedRunNodeId]);
  const selectWorkflowNode = useCallback((nodeId: string | null) => {
    setSelectedEditorNodeId(nodeId);
    setSelectedRunNodeId(nodeId);
    setSelectedRunNodeDetail(null);
  }, []);
  const selectedEditorNodeDefinition = useMemo(
    () => nodeRegistry.find((item) => item.nodeType === selectedEditorNode?.type) ?? null,
    [nodeRegistry, selectedEditorNode]
  );
  const signalRuleAvailableFeatures = useMemo(
    () => deriveSignalRuleAvailableFeatures(workflowDraft, selectedEditorNode?.nodeId ?? null),
    [selectedEditorNode?.nodeId, workflowDraft]
  );

  useEffect(() => {
    setSignalRuleEngineValidation(null);
    setSignalRuleEngineValidationError(null);
    if (selectedEditorNode?.type !== 'decision.signal_rule_engine') {
      return undefined;
    }
    let active = true;
    Promise.all([fetchSignalRuleEngineSchema(), fetchSignalRuleEngineOperators()])
      .then(([schema, operators]) => {
        if (!active) {
          return;
        }
        setSignalRuleEngineSchema(schema);
        setSignalRuleEngineOperators(operators);
      })
      .catch((loadError) => {
        if (!active) {
          return;
        }
        setSignalRuleEngineValidationError(loadError instanceof Error ? loadError.message : 'Failed to load signal rule DSL contract.');
      });
    return () => {
      active = false;
    };
  }, [selectedEditorNode?.nodeId, selectedEditorNode?.type]);
  const selectedStageState = stageJobs[selectedStageId];
  const groupedNodeRegistry = useMemo(() => {
    const groups = new Map<string, StudioNodeRegistryResponse['items']>();
    nodeRegistry.forEach((item) => {
      if (isUnimplementedStatus(item.status)) {
        return;
      }
      const key = item.status === 'not_recommended'
        ? 'not_recommended'
        : item.category?.trim() || 'general';
      const current = groups.get(key) ?? [];
      current.push(item);
      groups.set(key, current);
    });
    return Array.from(groups.entries())
      .sort(([left], [right]) => {
        const leftKey = left.trim().toLowerCase();
        const rightKey = right.trim().toLowerCase();
        const leftOrder = NODE_REGISTRY_CATEGORY_ORDER[leftKey] ?? Number.MAX_SAFE_INTEGER;
        const rightOrder = NODE_REGISTRY_CATEGORY_ORDER[rightKey] ?? Number.MAX_SAFE_INTEGER;
        if (leftOrder !== rightOrder) {
          return leftOrder - rightOrder;
        }
        return translateText(left, language).localeCompare(translateText(right, language));
      })
      .map(([category, items]) => ({
        category,
        categoryLabel: category === 'not_recommended'
          ? (language === 'zh' ? '不推荐' : 'Not recommended')
          : translateText(category, language),
        items: [...items].sort((left, right) => (
          translateText(left.title, language).localeCompare(translateText(right.title, language))
        ))
      }));
  }, [language, nodeRegistry]);
  const nodePositions = useMemo(() => readNodePositions(workflowDraft), [workflowDraft]);
  const flowNodes = useMemo(
    () => buildFlowNodes(workflowDraft, nodePositions, runNodes),
    [nodePositions, runNodes, workflowDraft]
  );
  const flowEdges = useMemo(() => buildFlowEdges(workflowDraft), [workflowDraft]);
  const derivedSubscriptions = useMemo(() => deriveWorkflowSubscriptions(workflowDraft), [workflowDraft]);
  const visibleRiskTemplates = useMemo(
    () => riskTemplates.filter((template) => !isUnimplementedStatus(template.status)),
    [riskTemplates]
  );
  const currentRiskRuleEditorItems = useMemo(
    () => riskRuleEditorItems(specEditorKind === 'risk' ? specEditorDraft : {}),
    [specEditorDraft, specEditorKind]
  );
  const visibleEeTemplates = useMemo(
    () => eeTemplates.filter((template) => !isUnimplementedStatus(template.status)),
    [eeTemplates]
  );
  const visibleSimulationTemplates = useMemo(
    () => simulationTemplates.filter((template) => !isUnimplementedStatus(template.status)),
    [simulationTemplates]
  );
  const currentWorkflowDesignerSignature = useMemo(
    () => (workflowDraft ? workflowDesignerSignature(workflowDraft, derivedSubscriptions) : null),
    [derivedSubscriptions, workflowDraft]
  );
  const isWorkflowDesignerDirty =
    workflowDesignerDirtyFromBackend ||
    (
      !!workflowDraft &&
      workflowDesignerBaseline !== null &&
      currentWorkflowDesignerSignature !== null &&
      currentWorkflowDesignerSignature !== workflowDesignerBaseline
    );
  const acceptCurrentWorkflowDesignerDraftAsClean = useCallback(() => {
    setWorkflowDesignerDirtyFromBackend(false);
    if (currentWorkflowDesignerSignature !== null) {
      setWorkflowDesignerBaseline(currentWorkflowDesignerSignature);
      return;
    }
    if (workflowDraft) {
      setWorkflowDesignerBaseline(workflowDesignerSignature(workflowDraft, deriveWorkflowSubscriptions(workflowDraft)));
    }
  }, [currentWorkflowDesignerSignature, workflowDraft]);
  const currentRuntimeSpecs = runtimeSpecsForWorkflow(workflowDraft);
  // The workflow detail endpoint is intentionally redacted.  These values are
  // only a last-resort editor fallback; they must never be populated with a
  // client-side default because that would misrepresent persisted runtime rules.
  const currentRiskSpec = asRecord(currentRuntimeSpecs.riskSpec);
  const currentEeSpec = asRecord(currentRuntimeSpecs.eeSpec);
  const currentOrderSpec = asRecord(currentRuntimeSpecs.orderSpec);
  const currentSimulationSpec = asRecord(simulationSpecForWorkflow(workflowDraft));
  const openSpecEditor = useCallback(
    async (kind: SpecEditorKind) => {
      if (!selectedWorkflowId) {
        return;
      }
      setSpecEditorKind(kind);
      setSpecEditorDraft({});
      setEeCalculationPreview(null);
      eeCalculationPreviewWorkflowRef.current = null;
      setError(null);
      try {
        const response = await fetchWorkflowSpecEditorDraft(selectedWorkflowId, kind);
        const draft = cloneJson(response.draft);
        const fallbackDraft =
          kind === 'risk'
            ? currentRiskSpec
            : kind === 'ee'
              ? currentEeSpec
              : kind === 'order'
                ? currentOrderSpec
                : currentSimulationSpec;
        const nextDraft = Object.keys(asRecord(draft)).length ? draft : cloneJson(fallbackDraft);
        setSpecEditorDraft(kind === 'simulation' ? stripUnimplementedSimulationSpecSettings(nextDraft) : nextDraft);
      } catch (loadError) {
        setSpecEditorKind(null);
        setError(loadError instanceof Error ? loadError.message : 'Failed to load spec editor draft.');
      }
    },
    [currentEeSpec, currentOrderSpec, currentRiskSpec, currentSimulationSpec, selectedWorkflowId]
  );

  const closeSpecEditor = useCallback(() => {
    setSpecEditorKind(null);
    setSpecEditorDraft({});
    setEeCalculationPreview(null);
    eeCalculationPreviewWorkflowRef.current = null;
  }, []);

  const recalculateEePreview = useCallback(async () => {
    if (specEditorKind !== 'ee' || !workflowDraft || !Object.keys(specEditorDraft).length) {
      return;
    }
    setRecalculatingEePreview(true);
    try {
      setEeCalculationPreview(await previewEeCalculations({ workflowId: workflowDraft.workflowId, eeSpec: specEditorDraft }));
    } catch (error) {
      setEeCalculationPreview({
        available: false,
        runtime: {},
        issues: [error instanceof Error ? error.message : 'Unable to recalculate EE values.']
      });
    } finally {
      setRecalculatingEePreview(false);
    }
  }, [specEditorDraft, specEditorKind, workflowDraft]);

  useEffect(() => {
    if (specEditorKind !== 'ee' || !workflowDraft || !Object.keys(specEditorDraft).length) {
      return;
    }
    if (eeCalculationPreviewWorkflowRef.current === workflowDraft.workflowId) {
      return;
    }
    eeCalculationPreviewWorkflowRef.current = workflowDraft.workflowId;
    void recalculateEePreview();
  }, [recalculateEePreview, specEditorDraft, specEditorKind, workflowDraft]);

  const handleSelectWorkflow = useCallback(
    (workflowId: string) => {
      if (workflowId !== selectedWorkflowId && isWorkflowDesignerDirty) {
        if (!window.confirm('Workflow Designer has unsaved changes. Leave without saving the workflow?')) {
          return;
        }
        acceptCurrentWorkflowDesignerDraftAsClean();
      }
      setSelectedWorkflowId((current) => (current === workflowId ? current : workflowId));
    },
    [acceptCurrentWorkflowDesignerDraftAsClean, isWorkflowDesignerDirty, selectedWorkflowId]
  );

  const handleApplySimulationRecommendationPatch = useCallback(
    async (patch: StudioSimulationRecommendationPatch) => {
      if (!patch.applicable) {
        dispatch(addToast({ message: patch.reason || 'Simulation recommendation is not applicable.', variant: 'warning', duration: 5000 }));
        return;
      }
      const workflowId = patch.workflowId;
      if (!workflowId) {
        dispatch(addToast({ message: 'Simulation recommendation patch is missing workflowId.', variant: 'warning', duration: 5000 }));
        return;
      }
      if (workflowId !== selectedWorkflowId && isWorkflowDesignerDirty) {
        if (!window.confirm('Workflow Designer has unsaved changes. Leave without saving the workflow?')) {
          return;
        }
        acceptCurrentWorkflowDesignerDraftAsClean();
      }
      try {
        setError(null);
        setStatus(null);
        const response =
          patch.workflowVersion == null
            ? await fetchWorkflowDetail(workflowId)
            : await fetchWorkflowVersionDetail(workflowId, patch.workflowVersion);
        const validation = await validateWorkflow(workflowId);
        const patchedNodeId = patch.operations
          .map((operation) => asString(operation.nodeId))
          .find((nodeId) => Boolean(nodeId));
        setWorkflowDetail({ ...response, workflow: validation.normalizedWorkflow });
        setWorkflowDraft(validation.normalizedWorkflow);
        setWorkflowDesignerBaseline(workflowDesignerSignature(response.workflow, deriveWorkflowSubscriptions(response.workflow)));
        setSelectedEditorNodeId((previous) =>
          patchedNodeId && validation.normalizedWorkflow.nodes.some((item) => item.nodeId === patchedNodeId)
            ? patchedNodeId
            : validation.normalizedWorkflow.nodes.some((item) => item.nodeId === previous)
            ? previous
            : validation.normalizedWorkflow.nodes[0]?.nodeId ?? null
        );
        setValidationResult(validation);
        setBindingResolution(null);
        setNodeDebugResult(null);
        setWorkflowRun(null);
        setWorkflowRuns([]);
        setRunNodes([]);
        setSelectedRunNodeId(null);
        skipNextWorkflowDetailLoadRef.current = workflowId;
        setSelectedWorkflowId(workflowId);
        setDetailTab('designer');
        startTransition(() => {
          navigate(STUDIO_VIEW_PATHS.workflows);
        });
        const issueCount = validation.issues.length;
        setStatus(
          issueCount
            ? `Simulation recommendation applied to workflow draft with ${issueCount} validation issue(s). Review and Save Workflow manually.`
            : 'Simulation recommendation applied to workflow draft. Review and Save Workflow manually.'
        );
      } catch (applyError) {
        setError(applyError instanceof Error ? applyError.message : 'Failed to apply simulation recommendation to workflow draft');
      }
    },
    [acceptCurrentWorkflowDesignerDraftAsClean, dispatch, isWorkflowDesignerDirty, navigate, selectedWorkflowId]
  );

  const handleApplyBacktestAiAssessmentPatch = useCallback(
    async (patch: StudioBacktestAiEvaluationPatch) => {
      if (!patch.applicable || !patch.workflowId) {
        dispatch(addToast({ message: patch.reason || 'AI assessment patch is not applicable.', variant: 'warning', duration: 5000 }));
        return;
      }
      if (patch.workflowId !== selectedWorkflowId && isWorkflowDesignerDirty) {
        if (!window.confirm('Strategy Designer has unsaved changes. Leave without saving the strategy?')) return;
        acceptCurrentWorkflowDesignerDraftAsClean();
      }
      try {
        const beforePatch = await fetchWorkflowDetail(patch.workflowId);
        const invalidOperation = patch.operations.find((operation) => {
          const node = beforePatch.workflow.nodes.find((item) => item.nodeId === operation.nodeId);
          if (!node) return true;
          return Object.keys(operation.configPatch).some(
            (key) => !Object.prototype.hasOwnProperty.call(node.config ?? {}, key)
          );
        });
        if (invalidOperation) {
          throw new Error(
            `AI assessment patch cannot be applied because ${invalidOperation.nodeId} or one of its existing configuration keys no longer matches this Strategy draft.`
          );
        }
        for (const operation of patch.operations) {
          for (const [key, value] of Object.entries(operation.configPatch)) {
            await applyWorkflowNodeConfigPatch(patch.workflowId, operation.nodeId, {
              operation: 'set', path: [key], value
            });
          }
        }
        const detail = await fetchWorkflowDetail(patch.workflowId);
        const validation = await validateWorkflow(patch.workflowId);
        setWorkflowDetail({ ...detail, workflow: validation.normalizedWorkflow });
        setWorkflowDraft(validation.normalizedWorkflow);
        setWorkflowDesignerBaseline(workflowDesignerSignature(detail.workflow, deriveWorkflowSubscriptions(detail.workflow)));
        setSelectedWorkflowId(patch.workflowId);
        setDetailTab('designer');
        startTransition(() => navigate(STUDIO_VIEW_PATHS.workflows));
        setStatus('AI assessment patch applied to the Strategy draft. Review and Save Strategy manually.');
      } catch (patchError) {
        setError(patchError instanceof Error ? patchError.message : 'Failed to apply AI assessment patch to the Strategy draft.');
      }
    },
    [acceptCurrentWorkflowDesignerDraftAsClean, dispatch, isWorkflowDesignerDirty, navigate, selectedWorkflowId]
  );

  const loadWorkflowsWorkflowPage = useCallback(async (page = 1, append = false) => {
    if (append) {
      setLoadingMoreWorkflowsWorkflows(true);
    } else {
      setLoadingWorkflowsWorkflows(true);
    }
    try {
      const response = await fetchWorkflows({
        availability: workflowsWorkflowAvailability,
        query: workflowsWorkflowQuery || undefined,
        page,
        pageSize: WORKSPACE_WORKFLOW_PAGE_SIZE
      });
      setWorkflowsWorkflowItems((current) => append ? [...current, ...response.items] : response.items);
      setWorkflowsWorkflowPage(response.page ?? page);
      setWorkflowsWorkflowTotal(response.total);
      return response;
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Failed to load workflows.');
      throw loadError;
    } finally {
      if (append) {
        setLoadingMoreWorkflowsWorkflows(false);
      } else {
        setLoadingWorkflowsWorkflows(false);
      }
    }
  }, [workflowsWorkflowAvailability, workflowsWorkflowQuery]);

  const refreshBase = useCallback(async (preferredWorkflowId?: string | null) => {
    const workflowListResponse = await fetchWorkflows({
      availability: workflowsWorkflowAvailability,
      query: workflowsWorkflowQuery || undefined,
      page: 1,
      pageSize: WORKSPACE_WORKFLOW_PAGE_SIZE
    });

    const scopedWorkflowIds = new Set(workflowListResponse.items.map((item) => item.workflowId));
    const preferredExistingWorkflowId =
      preferredWorkflowId && scopedWorkflowIds.has(preferredWorkflowId) ? preferredWorkflowId : null;

    setWorkflows(workflowListResponse.items);
    setWorkflowsWorkflowItems(workflowListResponse.items);
    setWorkflowsWorkflowPage(workflowListResponse.page ?? 1);
    setWorkflowsWorkflowTotal(workflowListResponse.total);
    if (workflowsWorkflowQuery && workflowListResponse.total > 0) {
      setWorkflowsWorkflowSearchHistory((current) => {
        const nextHistory = addSearchHistoryItem(current, workflowsWorkflowQuery);
        writeSearchHistory(WORKFLOW_SEARCH_HISTORY_STORAGE_KEY, nextHistory);
        return nextHistory;
      });
    }
    setSelectedWorkflowId((previous) => {
      if (preferredExistingWorkflowId) {
        return preferredExistingWorkflowId;
      }
      if (previous && scopedWorkflowIds.has(previous)) {
        return previous;
      }
      return workflowListResponse.items[0]?.workflowId ?? null;
    });
    void (async () => {
      const registryResponse = await fetchNodeRegistry().catch(() => null);
      if (registryResponse) {
        setNodeRegistry(registryResponse.items);
        nodeRegistryRef.current = registryResponse.items;
      }
      setSystemInfo(await fetchStudioSystemInfo().catch(() => null));
    })();
  }, [workflowsWorkflowAvailability, workflowsWorkflowQuery]);

  // Account identity is useful to the shell, but it must never gate the page
  // selected by the user.  In particular a slow remote auth/cache lookup must
  // not hold the Research workspace behind the global loading screen.
  useEffect(() => {
    if (!viewInitialized) return;
    void fetchCloudPrincipalOverview().then((cloudOverviewResponse) => {
      setCloudOverview(cloudOverviewResponse);
      const serverLanguage = cloudOverviewResponse.user.language === 'zh' || cloudOverviewResponse.user.language === 'en'
        ? cloudOverviewResponse.user.language
        : null;
      if (serverLanguage) {
        setLanguage(serverLanguage);
        return;
      }
      const browserLanguage = readBrowserLanguage();
      setLanguage(browserLanguage);
      void updateCloudUserPreferences({ language: browserLanguage })
        .then((response) => {
          setCloudOverview((current) => current ? {
            ...current,
            user: { ...current.user, language: response.preferences.language }
          } : current);
        })
        .catch(() => undefined);
    }).catch(() => undefined);
  }, [setLanguage, viewInitialized]);

  // Subscription already contains the credit balance.  Fetch it only when the
  // account panel is opened instead of duplicating authorization/account calls
  // during every workspace load.
  useEffect(() => {
    if (!accountMenuOpen || cloudSubscription) return;
    void fetchCloudSubscriptionSummary().then((response) => {
      setCloudSubscription(response);
      setCloudCredits(response.credits ?? null);
    }).catch(() => undefined);
    void fetchCloudCreditLedger({ pageSize: 8 })
      .then((response) => setCreditLedger(response.items))
      .catch(() => undefined);
  }, [accountMenuOpen, cloudSubscription]);

  const handleWorkflowsWorkflowScroll = useCallback((event: UIEvent<HTMLDivElement>) => {
    const element = event.currentTarget;
    if (
      loadingWorkflowsWorkflows ||
      loadingMoreWorkflowsWorkflows ||
      workflowsWorkflowItems.length >= workflowsWorkflowTotal
    ) {
      return;
    }
    const remaining = element.scrollHeight - element.scrollTop - element.clientHeight;
    if (remaining < 80) {
      void loadWorkflowsWorkflowPage(workflowsWorkflowPage + 1, true).catch(() => undefined);
    }
  }, [
    loadWorkflowsWorkflowPage,
    loadingMoreWorkflowsWorkflows,
    loadingWorkflowsWorkflows,
    workflowsWorkflowItems.length,
    workflowsWorkflowPage,
    workflowsWorkflowTotal
  ]);

  const applyWorkflowsWorkflowSearch = useCallback((rawValue?: string) => {
    const nextQuery = (rawValue ?? workflowsWorkflowSearchText).trim();
    setWorkflowsWorkflowSearchText(nextQuery);
    setWorkflowsWorkflowQuery(nextQuery);
  }, [workflowsWorkflowSearchText]);

  const removeWorkflowsWorkflowSearchHistory = useCallback((value: string) => {
    setWorkflowsWorkflowSearchHistory((current) => {
      const nextHistory = current.filter((item) => item !== value);
      writeSearchHistory(WORKFLOW_SEARCH_HISTORY_STORAGE_KEY, nextHistory);
      return nextHistory;
    });
  }, []);

  useEffect(() => {
    if (!viewInitialized) return undefined;
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError(null);
      try {
        if (activeView === 'workflows') {
          await refreshBase();
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load studio workflows');
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [activeView, refreshBase, viewInitialized]);

  useEffect(() => {
    let cancelled = false;
    const loadRelatedBacktests = async () => {
      if (activeView !== 'workflows' || detailTab !== 'backtests' || !selectedWorkflowId) {
        return;
      }
      setLoadingRelatedBacktests(true);
      try {
        const response = await fetchBacktestRuns({
          workflowId: selectedWorkflowId,
          page: 1,
          pageSize: WORKSPACE_WORKFLOW_PAGE_SIZE
        });
        if (cancelled) {
          return;
        }
        setRelatedBacktestRuns(response.items);
        setRelatedBacktestTotal(response.total);
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load related backtests');
        }
      } finally {
        if (!cancelled) {
          setLoadingRelatedBacktests(false);
        }
      }
    };
    void loadRelatedBacktests();
    return () => {
      cancelled = true;
    };
  }, [activeView, detailTab, selectedWorkflowId]);

  useEffect(() => {
    let cancelled = false;
    const loadRelatedSimulations = async () => {
      if (activeView !== 'workflows' || detailTab !== 'simulations' || !selectedWorkflowId) {
        return;
      }
      setLoadingRelatedSimulations(true);
      try {
        const response = await fetchSimulationRuns({ workflowId: selectedWorkflowId });
        if (cancelled) {
          return;
        }
        setRelatedSimulationRuns(response.items.slice(0, WORKSPACE_WORKFLOW_PAGE_SIZE));
        setRelatedSimulationTotal(response.total);
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load related simulations');
        }
      } finally {
        if (!cancelled) {
          setLoadingRelatedSimulations(false);
        }
      }
    };
    void loadRelatedSimulations();
    return () => {
      cancelled = true;
    };
  }, [activeView, detailTab, selectedWorkflowId]);

  useEffect(() => {
    let cancelled = false;
    const loadAgentSessions = async () => {
      if (activeView !== 'agents') {
        return;
      }
      try {
        const response = await fetchAgentSessions();
        if (cancelled) {
          return;
        }
        loadedAgentSessionIdsRef.current.clear();
        setVisibleAgentHistoryCount(10);
        setAgentSessions(response.items ?? []);
        setSelectedAgentHistorySessionId((previous) =>
          (response.items ?? []).some((item) => item.sessionId === previous)
            ? previous
            : response.items[0]?.sessionId ?? null
        );
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load agent sessions');
        }
      }
    };
    void loadAgentSessions();
    return () => {
      cancelled = true;
    };
  }, [activeView]);

  useEffect(() => {
    let cancelled = false;
    const loadSelectedAgentSession = async () => {
      if (activeView !== 'agents' || !selectedAgentHistorySessionId) {
        return;
      }
      if (loadedAgentSessionIdsRef.current.has(selectedAgentHistorySessionId)) {
        return;
      }
      try {
        const session = await fetchAgentSession(selectedAgentHistorySessionId);
        if (cancelled) {
          return;
        }
        loadedAgentSessionIdsRef.current.add(session.sessionId);
        setAgentSession(session);
        setAgentSessions((current) => {
          const index = current.findIndex((item) => item.sessionId === session.sessionId);
          if (index < 0) {
            return [session, ...current];
          }
          const next = current.slice();
          next[index] = session;
          return next;
        });
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load agent session detail');
        }
      }
    };
    void loadSelectedAgentSession();
    return () => {
      cancelled = true;
    };
  }, [activeView, selectedAgentHistorySessionId]);

  useEffect(() => {
    if (activeView !== 'agents' || !selectedAgentHistorySessionId) {
      return;
    }
    void refreshAgentRunsForSession(selectedAgentHistorySessionId);
  }, [activeView, selectedAgentHistorySessionId, refreshAgentRunsForSession]);

  useEffect(() => {
    if (activeView !== 'agents' || !selectedAgentHistorySession) {
      return;
    }
    setAgentSession((current) => (current?.sessionId === selectedAgentHistorySession.sessionId ? current : selectedAgentHistorySession));
  }, [activeView, selectedAgentHistorySession]);

  useEffect(() => {
    let cancelled = false;
    const loadWorkflow = async () => {
      if (!selectedWorkflowId) {
        setWorkflowDetail(null);
        setWorkflowDraft(null);
        setWorkflowDesignerBaseline(null);
        setSelectedEditorNodeId(null);
        setWorkflowVersions(null);
        setWorkflowVersionTreeVersions(null);
        setSpecSummary(null);
        return;
      }
      if (skipNextWorkflowDetailLoadRef.current === selectedWorkflowId) {
        skipNextWorkflowDetailLoadRef.current = null;
        return;
      }
      setLoadingWorkflowDetail(true);
      setError(null);
      setWorkflowDetail(null);
      setWorkflowDraft(null);
      setSelectedEditorNodeId(null);
      setWorkflowVersions(null);
      setValidationResult(null);
      setBindingResolution(null);
      setNodeDebugResult(null);
      try {
        const [response, specResponse] = await Promise.all([
          fetchWorkflowDetailWithNodeConfigs(selectedWorkflowId),
          fetchSpecSummary({ workflowId: selectedWorkflowId })
        ]);
        if (cancelled) {
          return;
        }
        setWorkflowDetail(response);
        setWorkflowDraft(response.workflow);
        setWorkflowDesignerBaseline(workflowDesignerSignature(response.workflow, deriveWorkflowSubscriptions(response.workflow)));
        setSpecSummary(specResponse);
        setSelectedEditorNodeId((previous) =>
          response.workflow.nodes.some((item) => item.nodeId === previous)
            ? previous
            : response.workflow.nodes[0]?.nodeId ?? null
        );
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load workflow detail');
        }
      } finally {
        if (!cancelled) {
          setLoadingWorkflowDetail(false);
        }
      }
    };
    void loadWorkflow();
    return () => {
      cancelled = true;
    };
  }, [selectedWorkflowId]);

  useEffect(() => {
    if (!selectedWorkflowId) {
      setWorkflowVersionPage(1);
      setWorkflowVersionView('list');
      setWorkflowVersions(null);
      setWorkflowVersionTreeVersions(null);
      setIsWorkflowVersionsModalOpen(false);
    }
  }, [selectedWorkflowId]);

  useEffect(() => {
    let cancelled = false;
    const loadWorkflowVersions = async () => {
      if (!isWorkflowVersionsModalOpen || !selectedWorkflowId) {
        return;
      }
      setLoadingWorkflowVersions(true);
      try {
        const response = await fetchWorkflowVersions(selectedWorkflowId, {
          page: workflowVersionPage,
          pageSize: 10
        });
        if (!cancelled) {
          setWorkflowVersions(response);
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load workflow versions');
        }
      } finally {
        if (!cancelled) {
          setLoadingWorkflowVersions(false);
        }
      }
    };
    void loadWorkflowVersions();
    return () => {
      cancelled = true;
    };
  }, [isWorkflowVersionsModalOpen, selectedWorkflowId, workflowVersionPage]);

  useEffect(() => {
    let cancelled = false;
    const loadWorkflowVersionTree = async () => {
      if (!isWorkflowVersionsModalOpen || workflowVersionView !== 'tree' || !selectedWorkflowId || workflowVersionTreeVersions) {
        return;
      }
      setLoadingWorkflowVersionTree(true);
      try {
        const response = await fetchWorkflowVersions(selectedWorkflowId, {
          page: 1,
          pageSize: WORKFLOW_VERSION_TREE_PAGE_SIZE
        });
        if (!cancelled) {
          setWorkflowVersionTreeVersions(response);
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load workflow version tree');
        }
      } finally {
        if (!cancelled) {
          setLoadingWorkflowVersionTree(false);
        }
      }
    };
    void loadWorkflowVersionTree();
    return () => {
      cancelled = true;
    };
  }, [isWorkflowVersionsModalOpen, selectedWorkflowId, workflowVersionTreeVersions, workflowVersionView]);

  useEffect(() => {
    let cancelled = false;
    const loadSupportSpecs = async () => {
      const editorNeedsTemplates = specEditorKind === 'risk' || specEditorKind === 'ee';
      if (activeView !== 'spec-market' && !editorNeedsTemplates) {
        return;
      }
      if (!workflowDraft) {
        setRiskSpecSummary(null);
        setSimulationTemplates([]);
        setRiskTemplates([]);
        setEeTemplates([]);
        return;
      }
      const [riskResult, simulationResult, riskTemplateResult, eeTemplateResult] = await Promise.allSettled([
        fetchStudioRiskSpecSummary({ symbol: workflowDraft.executionProfile.symbol ?? null }),
        fetchStudioSimulationTemplates(),
        fetchSpecTemplates('risk'),
        fetchSpecTemplates('ee')
      ]);
      if (cancelled) {
        return;
      }
      setRiskSpecSummary(riskResult.status === 'fulfilled' ? riskResult.value : null);
      setSimulationTemplates(simulationResult.status === 'fulfilled' && Array.isArray(simulationResult.value) ? simulationResult.value : []);
      setRiskTemplates(riskTemplateResult.status === 'fulfilled' ? riskTemplateResult.value.items ?? [] : []);
      setEeTemplates(eeTemplateResult.status === 'fulfilled' ? eeTemplateResult.value.items ?? [] : []);
    };
    void loadSupportSpecs();
    return () => {
      cancelled = true;
    };
  }, [activeView, specEditorKind, workflowDraft?.workflowId, workflowDraft?.executionProfile.symbol]);

  useEffect(() => {
    setConfigEditorDraft(null);
    setConfigAddDraft(null);
  }, [selectedEditorNode]);

  useEffect(() => {
    if (!agentSession?.sessionId) {
      return;
    }
    const subscription = subscribeAgentSessionEvents({
      sessionId: agentSession.sessionId,
      onSubscribed: () => {
        setAgentDialogError(null);
        void reconcileAgentSessionRealtimeState(agentSession.sessionId);
      },
      onEvent: (event) => {
        setAgentSession(event.session);
        setAgentSessions((current) => {
          const index = current.findIndex((item) => item.sessionId === event.sessionId);
          if (index < 0) {
            return [event.session, ...current];
          }
          const next = current.slice();
          next[index] = event.session;
          return next;
        });
        void refreshAgentRunsForSession(event.sessionId);
      },
      onError: () => undefined
    });
    return () => {
      subscription.dispose();
    };
  }, [agentSession?.sessionId, reconcileAgentSessionRealtimeState, refreshAgentRunsForSession]);

  useEffect(() => {
    if (!agentSession?.sessionId) {
      setAgentRuns([]);
      return;
    }
    let cancelled = false;
    void refreshAgentRunsForSession(agentSession.sessionId)
      .then(() => {
        if (cancelled) {
          return;
        }
      })
      .catch(() => {
        if (!cancelled) {
          setAgentRuns((current) => current.filter((run) => run.sessionId !== agentSession.sessionId));
        }
      });
    const subscription = subscribeAgentRunEvents({
      sessionId: agentSession.sessionId,
      onSubscribed: () => {
        setAgentDialogError(null);
        void reconcileAgentSessionRealtimeState(agentSession.sessionId);
      },
      onEvent: (event) => {
        setAgentRuns((current) => {
          const index = current.findIndex((item) => item.runId === event.runId);
          if (index < 0) {
            return [event.run, ...current];
          }
          const next = current.slice();
          next[index] = event.run;
          return next;
        });
      },
      onError: () => undefined
    });
    return () => {
      cancelled = true;
      subscription.dispose();
    };
  }, [agentSession?.sessionId, reconcileAgentSessionRealtimeState, refreshAgentRunsForSession]);

  useEffect(() => {
    if (!agentMessagesRef.current) {
      return;
    }
    window.requestAnimationFrame(() => {
      if (!agentMessagesRef.current) {
        return;
      }
      agentMessagesRef.current.scrollTop = agentMessagesRef.current.scrollHeight;
    });
  }, [agentSession?.messages.length, agentSession?.artifacts.length, visibleAgentRunScrollSignature]);

  useEffect(() => {
    if (!agentHistoryDeleteConfirm) {
      return;
    }
    window.setTimeout(() => agentHistoryDeleteConfirmButtonRef.current?.focus(), 0);
  }, [agentHistoryDeleteConfirm]);

  useEffect(() => {
    if (!workflowDeleteConfirm) {
      return;
    }
    window.setTimeout(() => workflowDeleteConfirmButtonRef.current?.focus(), 0);
  }, [workflowDeleteConfirm]);

  useEffect(() => {
    if (!workflowDraft) {
      setEdgeDraft({
        fromNodeId: '',
        toNodeId: '',
        toInputKey: '',
        fromPath: DEFAULT_EDGE_PATH
      });
      return;
    }
    setEdgeDraft((current) => ({
      fromNodeId:
        workflowDraft.nodes.some((item) => item.nodeId === current.fromNodeId)
          ? current.fromNodeId
          : workflowDraft.nodes[0]?.nodeId ?? '',
      toNodeId:
        workflowDraft.nodes.some((item) => item.nodeId === current.toNodeId)
          ? current.toNodeId
          : workflowDraft.nodes[1]?.nodeId ?? workflowDraft.nodes[0]?.nodeId ?? '',
      toInputKey: current.toInputKey,
      fromPath: current.fromPath || DEFAULT_EDGE_PATH
    }));
  }, [workflowDraft]);

  useEffect(() => {
    let cancelled = false;
    const loadWorkflowRuns = async () => {
      if (activeView !== 'workflows' || detailTab !== 'runs') {
        return;
      }
      if (!selectedWorkflowId) {
        setWorkflowRuns([]);
        setWorkflowRun(null);
        return;
      }
      try {
        const response = await fetchWorkflowRuns({ workflowId: selectedWorkflowId });
        if (cancelled) {
          return;
        }
        setWorkflowRuns(response.items);
        setWorkflowRun((current) => {
          if (current) {
            const refreshed = response.items.find((item) => item.runId === current.runId);
            if (refreshed) {
              return refreshed;
            }
          }
          return response.items[0] ?? null;
        });
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load workflow runs');
        }
      }
    };
    void loadWorkflowRuns();
    return () => {
      cancelled = true;
    };
  }, [activeView, detailTab, selectedWorkflowId]);

  const notifyWorkflowRunBusinessFailure = useCallback((run: StudioWorkflowRunState) => {
    if (run.status !== 'failed') {
      return;
    }
    if (notifiedWorkflowRunFailureIdsRef.current.has(run.runId)) {
      return;
    }
    const blockingIssues = (run.validationIssues ?? []).filter((issue) => issue.severity === 'error');
    const firstIssue = blockingIssues[0];
    const message = firstIssue
      ? `Workflow validation failed: ${firstIssue.message}${blockingIssues.length > 1 ? ` (+${blockingIssues.length - 1} more)` : ''}`
      : run.error || 'Workflow run failed.';
    notifiedWorkflowRunFailureIdsRef.current.add(run.runId);
    dispatch(addToast({ title: 'Workflow validation', message, variant: 'warning', duration: 5000 }));
  }, [dispatch]);

  const refreshWorkflowRunFromEvent = useCallback(async (runId: string, includeNodes: boolean) => {
    try {
      const [refreshed, nodesResponse] = await Promise.all([
        fetchWorkflowRun(runId),
        includeNodes ? fetchWorkflowRunNodes(runId) : Promise.resolve(null)
      ]);
      setWorkflowRun((current) => (!current || current.runId === refreshed.runId ? refreshed : current));
      setWorkflowRuns((current) => {
        const index = current.findIndex((item) => item.runId === refreshed.runId);
        if (index < 0) {
          return [refreshed, ...current];
        }
        const next = current.slice();
        next[index] = refreshed;
        return next;
      });
      if (nodesResponse) {
        setRunNodes(nodesResponse.items);
        setSelectedRunNodeId((previous) => {
          if (selectedEditorNodeId && nodesResponse.items.some((item) => item.nodeId === selectedEditorNodeId)) {
            return selectedEditorNodeId;
          }
          if (nodesResponse.items.some((item) => item.nodeId === previous)) {
            return previous;
          }
          const failedNode = nodesResponse.items.find((item) => item.status === 'failed');
          return failedNode?.nodeId ?? nodesResponse.items[0]?.nodeId ?? previous;
        });
        setSelectedRunNodeDetail(null);
      }
      notifyWorkflowRunBusinessFailure(refreshed);
      return refreshed;
    } catch (refreshError) {
      setError(refreshError instanceof Error ? refreshError.message : 'Failed to refresh workflow run');
      return null;
    }
  }, [notifyWorkflowRunBusinessFailure, selectedEditorNodeId]);

  const pollWorkflowRunUntilSettled = useCallback((runId: string) => {
    if (typeof window === 'undefined') {
      return;
    }
    clearWorkflowRunPolling();
    let attempts = 0;
    const poll = async () => {
      attempts += 1;
      const refreshed = await refreshWorkflowRunFromEvent(runId, true);
      if (!refreshed || refreshed.status === 'completed' || refreshed.status === 'failed' || attempts >= 90) {
        workflowRunPollTimerRef.current = null;
        return;
      }
      workflowRunPollTimerRef.current = window.setTimeout(poll, attempts < 6 ? 500 : 1000);
    };
    workflowRunPollTimerRef.current = window.setTimeout(poll, 500);
  }, [clearWorkflowRunPolling, refreshWorkflowRunFromEvent]);

  useEffect(() => {
    if (activeView !== 'workflows') {
      return;
    }
    let subscribed = false;
    const sendSubscribe = (handle: ReturnType<typeof subscribeWebSocket>) => {
      if (!subscribed && handle.send({ action: 'subscribe', topics: [WORKFLOW_RUN_EVENT_TOPIC] })) {
        subscribed = true;
      }
    };
    const subscription = subscribeWebSocket({
      name: 'strategy-studio-workflow-run-events',
      path: '/strategy-studio/ws/events',
      onOpen: () => {
        subscribed = false;
        sendSubscribe(subscription);
      },
      onMessage: (raw) => {
        const event = parseWorkflowRunRealtimeEvent(raw);
        if (!event || event.workflowId !== selectedWorkflowId) {
          return;
        }
        const runStatus = event.kind.startsWith('run_') && isWorkflowRunStatus(event.status) ? event.status : undefined;
        const nodeStatus = event.nodeId && isWorkflowNodeStatus(event.status) ? event.status : undefined;
        setWorkflowRun((current) => {
          if (!current || current.runId !== event.runId) {
            return current;
          }
          return {
            ...current,
            status: runStatus ?? current.status,
            error: event.error ?? current.error
          };
        });
        setWorkflowRuns((current) => current.map((item) => (
          item.runId === event.runId
            ? { ...item, status: runStatus ?? item.status, error: event.error ?? item.error }
            : item
        )));
        if (event.nodeId && event.nodeType && nodeStatus) {
          setRunNodes((current) => {
            const nextNode: StudioWorkflowNodeRun = {
              nodeId: event.nodeId as string,
              nodeType: event.nodeType as string,
              status: nodeStatus,
              inputs: {},
              output: undefined,
              metrics: event.metrics,
              error: event.error,
              startedAt: event.timestamp,
              finishedAt: nodeStatus === 'running' ? null : event.timestamp
            };
            const index = current.findIndex((item) => item.nodeId === nextNode.nodeId);
            if (index < 0) {
              return [...current, nextNode];
            }
            const next = current.slice();
            next[index] = {
              ...next[index],
              ...nextNode,
              startedAt: next[index].startedAt ?? nextNode.startedAt
            };
            return next;
          });
        }
        if (event.kind === 'run_finalized') {
          void refreshWorkflowRunFromEvent(event.runId, true);
          return;
        }
        if (WORKFLOW_RUN_TERMINAL_EVENTS.has(event.kind)) {
          void refreshWorkflowRunFromEvent(event.runId, false);
        }
      }
    });
    sendSubscribe(subscription);
    return () => {
      subscription.dispose();
    };
  }, [activeView, refreshWorkflowRunFromEvent, selectedWorkflowId]);

  useEffect(() => {
    let cancelled = false;
    const loadRunDetail = async () => {
      if (activeView !== 'workflows' || (detailTab !== 'runs' && detailTab !== 'designer')) {
        return;
      }
      if (!workflowRun?.runId) {
        setRunNodes([]);
        setSelectedRunNodeId(null);
        return;
      }
      try {
        const nodesResponse = await fetchWorkflowRunNodes(workflowRun.runId);
        if (cancelled) {
          return;
        }
        setRunNodes(nodesResponse.items);
        setSelectedRunNodeId((previous) => {
          if (selectedEditorNodeId && nodesResponse.items.some((item) => item.nodeId === selectedEditorNodeId)) {
            return selectedEditorNodeId;
          }
          if (nodesResponse.items.some((item) => item.nodeId === previous)) {
            return previous;
          }
          const failedNode = nodesResponse.items.find((item) => item.status === 'failed');
          return failedNode?.nodeId ?? nodesResponse.items[0]?.nodeId ?? null;
        });
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load workflow run details');
        }
      }
    };
    void loadRunDetail();
    return () => {
      cancelled = true;
    };
  }, [activeView, detailTab, selectedEditorNodeId, workflowDraft?.nodes, workflowRun?.runId]);

  useEffect(() => {
    let cancelled = false;
    const loadSelectedRunNode = async () => {
      if (activeView !== 'workflows' || (detailTab !== 'runs' && detailTab !== 'designer')) {
        setSelectedRunNodeDetail(null);
        return;
      }
      if (!workflowRun?.runId || !selectedRunNodeId) {
        setSelectedRunNodeDetail(null);
        return;
      }
      const listNode = runNodes.find((item) => item.nodeId === selectedRunNodeId);
      if (!listNode) {
        setSelectedRunNodeDetail(null);
        return;
      }
      try {
        const nodeResponse = await fetchWorkflowRunNode(workflowRun.runId, selectedRunNodeId);
        if (!cancelled) {
          setSelectedRunNodeDetail(nodeResponse);
        }
      } catch {
        if (!cancelled) {
          setSelectedRunNodeDetail(listNode);
        }
      }
    };
    void loadSelectedRunNode();
    return () => {
      cancelled = true;
    };
  }, [activeView, detailTab, runNodes, selectedRunNodeId, workflowRun?.runId]);

  useEffect(() => {
    let cancelled = false;
    const loadArtifact = async () => {
      if (activeView !== 'workflows' || detailTab !== 'runs') {
        return;
      }
      if (!workflowRun?.runId || !selectedRunNodeId) {
        setArtifactPreview(null);
        setArtifactPage(null);
        setArtifactChart(null);
        return;
      }
      if (!runNodes.some((item) => item.nodeId === selectedRunNodeId)) {
        setArtifactPreview(null);
        setArtifactPage(null);
        setArtifactChart(null);
        return;
      }
      const artifactId = `${workflowRun.runId}:${selectedRunNodeId}:output`;
      try {
        const [previewResponse, pageResponse, chartResponse] = await Promise.all([
          fetchArtifactPreview(artifactId),
          fetchArtifactPage(artifactId),
          fetchArtifactChart(artifactId, { offset: artifactChartOffset, limit: ARTIFACT_CHART_WINDOW_SIZE })
        ]);
        if (cancelled) {
          return;
        }
        setArtifactPreview(previewResponse);
        setArtifactPage(pageResponse);
        setArtifactChart(chartResponse);
      } catch {
        if (!cancelled) {
          setArtifactPreview(null);
          setArtifactPage(null);
          setArtifactChart(null);
        }
      }
    };
    void loadArtifact();
    return () => {
      cancelled = true;
    };
  }, [activeView, artifactChartOffset, detailTab, runNodes, selectedRunNodeId, workflowRun?.runId]);

  useEffect(() => {
    let cancelled = false;
    const loadDesignerSignalChart = async () => {
      const hasNodeError = runNodes.some((node) => node.status === 'failed' || Boolean(node.error?.trim()));
      const signalNodeId = runNodes.find((node) => node.nodeType === 'execution.trade_signal_batch')?.nodeId
        ?? runNodes.find((node) => node.nodeType === 'signal.trade_plan')?.nodeId;
      if (
        activeView !== 'workflows' ||
        detailTab !== 'designer' ||
        workflowRun?.status !== 'completed' ||
        !runNodes.length ||
        hasNodeError ||
        !signalNodeId
      ) {
        setDesignerSignalChart(null);
        setDesignerSignalChartLoading(false);
        return;
      }

      setDesignerSignalChartLoading(true);
      try {
        const response = await fetchArtifactChart(`${workflowRun.runId}:${signalNodeId}:output`, {
          limit: ARTIFACT_CHART_WINDOW_SIZE
        });
        if (!cancelled) {
          setDesignerSignalChart(response);
        }
      } catch {
        if (!cancelled) {
          setDesignerSignalChart(null);
        }
      } finally {
        if (!cancelled) {
          setDesignerSignalChartLoading(false);
        }
      }
    };
    void loadDesignerSignalChart();
    return () => {
      cancelled = true;
    };
  }, [activeView, detailTab, runNodes, workflowRun?.runId, workflowRun?.status]);

  const updateWorkflowDraft = useCallback(
    (updater: (current: StudioWorkflowDefinition) => StudioWorkflowDefinition) => {
      setWorkflowDraft((current) => (current ? updater(current) : current));
    },
    []
  );

  useEffect(() => {
    if (!isWorkflowDesignerDirty) {
      return;
    }
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, [isWorkflowDesignerDirty]);

  const confirmDiscardWorkflowDesignerChanges = useCallback((): boolean => {
    if (!isWorkflowDesignerDirty) {
      return true;
    }
    const confirmed = window.confirm('Workflow Designer has unsaved changes. Leave without saving the workflow?');
    if (confirmed) {
      acceptCurrentWorkflowDesignerDraftAsClean();
    }
    return confirmed;
  }, [acceptCurrentWorkflowDesignerDraftAsClean, isWorkflowDesignerDirty]);

  const switchDetailTab = useCallback(
    (nextTab: WorkflowDetailTab) => {
      if (nextTab !== 'designer' && !confirmDiscardWorkflowDesignerChanges()) {
        return;
      }
      setDetailTab(nextTab);
    },
    [confirmDiscardWorkflowDesignerChanges]
  );

  const switchActiveView = useCallback(
    (nextView: StudioView) => {
      if (nextView === 'agents' && !canAccessAgents) {
        return;
      }
      if (nextView !== activeView && !confirmDiscardWorkflowDesignerChanges()) {
        return;
      }
      startTransition(() => {
        navigate(STUDIO_VIEW_PATHS[nextView]);
      });
    },
    [activeView, canAccessAgents, confirmDiscardWorkflowDesignerChanges, navigate]
  );

  const switchRailView = useCallback(
    (nextView: StudioView) => {
      if (nextView === 'agents' && !canAccessAgents) {
        return;
      }
      if (nextView !== activeView && !confirmDiscardWorkflowDesignerChanges()) {
        return;
      }
      if (nextView === 'backtests') {
        setBacktestWorkflowId(null);
        setBacktestRunId(null);
      }
      if (nextView === 'simulations') {
        setSimulationWorkflowId(null);
        setSimulationWorkflowVersion(null);
        setSimulationRunId(null);
      }
      startTransition(() => {
        navigate(STUDIO_VIEW_PATHS[nextView]);
      });
    },
    [activeView, canAccessAgents, confirmDiscardWorkflowDesignerChanges, navigate]
  );

  const selectWorkflow = useCallback(
    (workflowId: string) => {
      if (workflowId !== selectedWorkflowId && !confirmDiscardWorkflowDesignerChanges()) {
        return;
      }
      setSelectedWorkflowId(workflowId);
    },
    [confirmDiscardWorkflowDesignerChanges, selectedWorkflowId]
  );

  const openWorkflowFromRun = useCallback(
    (workflowId: string) => {
      if (!workflowId || (workflowId !== selectedWorkflowId && !confirmDiscardWorkflowDesignerChanges())) {
        return;
      }
      setSelectedWorkflowId(workflowId);
      setDetailTab('designer');
      startTransition(() => {
        navigate(STUDIO_VIEW_PATHS.workflows);
      });
    },
    [confirmDiscardWorkflowDesignerChanges, navigate, selectedWorkflowId]
  );

  const openWorkflowAfterCreate = useCallback(
    (workflowId: string) => {
      if (!workflowId) {
        return;
      }
      setSelectedWorkflowId(workflowId);
      setDetailTab('designer');
      startTransition(() => {
        navigate(STUDIO_VIEW_PATHS.workflows);
      });
    },
    [navigate]
  );

  const openBacktestRunDetail = useCallback(
    (run: StudioBacktestRunSummary) => {
      setBacktestWorkflowId(run.workflowId);
      setBacktestRunId(run.runId);
      switchActiveView('backtests');
    },
    [switchActiveView]
  );

  const openSimulationRunDetail = useCallback(
    (run: StudioSimulationRunSummary) => {
      setSimulationWorkflowId(run.workflowId);
      setSimulationWorkflowVersion(run.workflowVersion ?? null);
      setSimulationRunId(run.runId);
      switchActiveView('simulations');
    },
    [switchActiveView]
  );

  const applyDesignerPatch = useCallback(
    async (payload: Parameters<typeof applyWorkflowDesignerPatch>[1]): Promise<StudioWorkflowValidateResponse | null> => {
      if (!selectedWorkflowId) {
        return null;
      }
      try {
        const response = await applyWorkflowDesignerPatch(selectedWorkflowId, payload);
        setValidationResult(response);
        setWorkflowDraft(response.normalizedWorkflow);
        setWorkflowDesignerDirtyFromBackend(Boolean(response.isDirty));
        setError(null);
        return response;
      } catch (patchError) {
        setError(patchError instanceof Error ? patchError.message : 'Failed to update workflow designer.');
        return null;
      }
    },
    [selectedWorkflowId]
  );

  const persistNodePositions = useCallback(
    (positionUpdates: Array<{ nodeId: string; position: NodePosition }>) => {
      if (!positionUpdates.length) {
        return;
      }
      const positions = Object.fromEntries(positionUpdates.map((item) => [item.nodeId, item.position]));
      void applyDesignerPatch({
        operation: 'set_node_positions',
        positions
      });
    },
    [applyDesignerPatch]
  );

  const handleFlowNodesChange = useCallback(
    (changes: Array<NodeChange<ReactFlowNode<FlowNodeData>>>) => {
      const updates = changes
        .filter(
          (
            change
          ): change is NodeChange<ReactFlowNode<FlowNodeData>> & {
            type: 'position';
            position: { x: number; y: number };
            dragging?: boolean;
          } => change.type === 'position' && !!change.position && change.dragging === false
        )
        .filter((change) => {
          const currentPosition = nodePositions[change.id];
          if (!currentPosition) {
            return true;
          }
          return Math.abs(currentPosition.x - change.position.x) > 0.5 || Math.abs(currentPosition.y - change.position.y) > 0.5;
        })
        .map((change) => ({ nodeId: change.id, position: change.position }));
      persistNodePositions(updates);
    },
    [nodePositions, persistNodePositions]
  );

  const deleteWorkflowNode = useCallback(
    (nodeId: string) => {
      void applyDesignerPatch({
        operation: 'delete_node',
        nodeId
      });
      const nextSelectedNodeId = workflowDraft?.nodes.find((item) => item.nodeId !== nodeId)?.nodeId ?? null;
      setSelectedEditorNodeId((previous) => (previous === nodeId ? nextSelectedNodeId : previous));
      setSelectedRunNodeId((previous) => (previous === nodeId ? nextSelectedNodeId : previous));
      setSelectedRunNodeDetail((previous) => (previous?.nodeId === nodeId ? null : previous));
    },
    [applyDesignerPatch, workflowDraft?.nodes]
  );

  const createWorkflowEdge = useCallback(
    (fromNodeId: string, toNodeId: string) => {
      if (!workflowDraft || fromNodeId === toNodeId) {
        return;
      }
      const targetNode = workflowDraft.nodes.find((item) => item.nodeId === toNodeId);
      const sourceNode = workflowDraft.nodes.find((item) => item.nodeId === fromNodeId);
      if (!targetNode) {
        return;
      }
      const sourceDefinition = sourceNode ? nodeRegistryRef.current.find((item) => item.nodeType === sourceNode.type) : undefined;
      const definition = nodeRegistryRef.current.find((item) => item.nodeType === targetNode.type);
      const inputKey = resolveConnectInputKey(definition, workflowDraft.edges, toNodeId);
      const duplicate = workflowDraft.edges.some(
        (edge) => edge.fromNodeId === fromNodeId && edge.toNodeId === toNodeId && edge.toInputKey === inputKey
      );
      if (duplicate) {
        return;
      }
      void applyDesignerPatch({
        operation: 'add_edge',
        fromNodeId,
        toNodeId,
        toInputKey: inputKey,
        fromPath: resolveNodePrimaryFromPath(sourceDefinition)
      });
    },
    [applyDesignerPatch, workflowDraft]
  );

  const handleFlowConnect = useCallback(
    (connection: Connection) => {
      if (!connection.source || !connection.target) {
        return;
      }
      createWorkflowEdge(connection.source, connection.target);
    },
    [createWorkflowEdge]
  );

  const clampFlowPosition = useCallback((position: { x: number; y: number }) => {
    const flowInstance = flowInstanceRef.current;
    if (!flowInstance || !flowWrapperRef.current) {
      return {
        x: Math.max(16, position.x),
        y: Math.max(16, position.y)
      };
    }
    const viewport = flowInstance.getViewport();
    const rect = flowWrapperRef.current.getBoundingClientRect();
    const minX = (-viewport.x) / viewport.zoom + 16;
    const minY = (-viewport.y) / viewport.zoom + 16;
    const maxX = minX + rect.width / viewport.zoom - CANVAS_NODE_WIDTH - 16;
    const maxY = minY + rect.height / viewport.zoom - CANVAS_NODE_HEIGHT - 16;
    return {
      x: Math.min(Math.max(position.x, minX), Math.max(minX, maxX)),
      y: Math.min(Math.max(position.y, minY), Math.max(minY, maxY))
    };
  }, []);

  const insertRegistryNode = useCallback(
    (nodeType: string, nextPosition?: NodePosition) => {
      if (!workflowDraft) {
        return;
      }
      const viewport = flowInstanceRef.current?.getViewport();
      const wrapperRect = flowWrapperRef.current?.getBoundingClientRect();
      const fallbackPosition =
        viewport && wrapperRect
          ? {
              x: (-viewport.x) / viewport.zoom + 32 + (workflowDraft.nodes.length % 3) * 48,
              y: (-viewport.y) / viewport.zoom + 56 + Math.floor(workflowDraft.nodes.length / 3) * 36
            }
          : {
              x: 32 + (workflowDraft.nodes.length % 3) * 280,
              y: 32 + Math.floor(workflowDraft.nodes.length / 3) * 160
            };
      const resolvedPosition = clampFlowPosition(nextPosition ?? fallbackPosition);
      void applyDesignerPatch({
        operation: 'add_node',
        nodeType,
        position: resolvedPosition
      }).then((response) => {
        const addedNode = response?.normalizedWorkflow.nodes.find((node) => !workflowDraft.nodes.some((item) => item.nodeId === node.nodeId));
        if (addedNode) {
          selectWorkflowNode(addedNode.nodeId);
        }
        setDetailTab('designer');
      });
    },
    [applyDesignerPatch, clampFlowPosition, selectWorkflowNode, workflowDraft]
  );

  const handleFlowDrop = useCallback(
    (event: DragEvent<HTMLDivElement>) => {
      event.preventDefault();
      const raw = event.dataTransfer.getData('application/strategy-studio-node');
      if (!raw) {
        return;
      }
      let payload: { kind?: string; nodeType?: string } = {};
      try {
        payload = JSON.parse(raw) as { kind?: string; nodeType?: string };
      } catch {
        return;
      }
      if (payload.kind !== 'registry' || !payload.nodeType) {
        return;
      }
      const projectedPosition = flowInstanceRef.current
        ? flowInstanceRef.current.screenToFlowPosition({ x: event.clientX, y: event.clientY })
        : { x: event.clientX, y: event.clientY };
      insertRegistryNode(payload.nodeType, {
        x: projectedPosition.x - CANVAS_NODE_WIDTH / 2,
        y: projectedPosition.y - CANVAS_NODE_HEIGHT / 2
      });
    },
    [insertRegistryNode]
  );

  const closeCreateWorkflowModal = () => {
    if (creatingWorkflow) {
      return;
    }
    setIsCreateWorkflowOpen(false);
    setNewWorkflowSourceError(null);
  };

  const handleCreateWorkflow = async () => {
    setCreatingWorkflow(true);
    setError(null);
    setNewWorkflowSourceError(null);
    try {
      const normalizedName = pickFirstNonEmpty(newWorkflowName);
      if (!normalizedName) {
        setNewWorkflowSourceError('Workflow name is required.');
        return;
      }
      const saved = await createWorkflowFromSource({
        sourceText: newWorkflowSourceText,
        name: normalizedName,
        changeNote: 'Create workflow from manual JSON/YAML source'
      });
      setNewWorkflowName('');
      setNewWorkflowSourceText('');
      setNewWorkflowSourceError(null);
      setIsCreateWorkflowOpen(false);
      setWorkflowDetail(saved);
      setWorkflowDraft(saved.workflow);
      setWorkflowDesignerBaseline(workflowDesignerSignature(saved.workflow, deriveWorkflowSubscriptions(saved.workflow)));
      openWorkflowAfterCreate(saved.workflow.workflowId);
      await refreshBase(saved.workflow.workflowId);
      setStatus('Workflow created.');
    } catch (createError) {
      setNewWorkflowSourceError(createError instanceof Error ? createError.message : 'Failed to create workflow');
    } finally {
      setCreatingWorkflow(false);
    }
  };

  const applyBackendWorkflowDraft = useCallback(
    (response: StudioWorkflowValidateResponse, options: { allowValidationIssues?: boolean; notifyValidationIssues?: boolean } = {}): boolean => {
      setValidationResult(response);
      const blockingIssue = response.issues.find((issue) => issue.severity === 'error');
      if ((!response.ok || blockingIssue) && !options.allowValidationIssues) {
        setError(blockingIssue?.message ?? 'Workflow validation failed.');
        return false;
      }
      setWorkflowDraft(response.normalizedWorkflow);
      // Node-config patches are normalized by the backend (for example, a
      // market-bars symbol/timeframe edit derives a new subscriptionId). Keep
      // the detail snapshot in lockstep with the editable draft so a later
      // page action cannot reintroduce the stale config it was loaded with.
      setWorkflowDetail((current) => (
        current?.workflow.workflowId === response.normalizedWorkflow.workflowId
          ? { ...current, workflow: response.normalizedWorkflow }
          : current
      ));
      setWorkflowDesignerDirtyFromBackend(Boolean(response.isDirty));
      setError(null);
      if (blockingIssue && options.notifyValidationIssues) {
        dispatch(addToast({
          message: blockingIssue.message || 'Workflow draft has validation issues. Review Checks before saving.',
          variant: 'warning',
          duration: 5000
        }));
      }
      return true;
    },
    [dispatch]
  );

  const applySelectedNodeConfigPatch = useCallback(
    async (payload: { operation: 'set' | 'add' | 'delete'; path: ConfigPathSegment[]; key?: ConfigPathSegment | null; value?: unknown }) => {
      if (!workflowDraft || !selectedWorkflowId || !selectedEditorNodeId) {
        return false;
      }
      try {
        const response = await applyWorkflowNodeConfigPatch(selectedWorkflowId, selectedEditorNodeId, {
          operation: payload.operation,
          path: payload.path,
          key: payload.key ?? null,
          value: payload.value
        });
        return applyBackendWorkflowDraft(response, { allowValidationIssues: true, notifyValidationIssues: true });
      } catch (patchError) {
        setError(patchError instanceof Error ? patchError.message : 'Failed to update node config.');
        return false;
      }
    },
    [applyBackendWorkflowDraft, selectedEditorNodeId, selectedWorkflowId, workflowDraft]
  );

  const commitConfigEditorDraft = useCallback(() => {
    if (!selectedEditorNode || !configEditorDraft) {
      return;
    }
    void applySelectedNodeConfigPatch({
      operation: 'set',
      path: configEditorDraft.path,
      value: configEditorDraft.value
    }).then((ok) => {
      if (ok) {
      setConfigEditorDraft(null);
      }
    });
  }, [applySelectedNodeConfigPatch, configEditorDraft, selectedEditorNode]);

  const commitConfigAddDraft = useCallback(() => {
    if (!selectedEditorNode || !configAddDraft) {
      return;
    }
    const parentValue = getConfigValueAtPath(selectedEditorNode.config ?? {}, configAddDraft.parentPath);
    const normalizedKey = configAddDraft.key.trim();
    if (!Array.isArray(parentValue) && !normalizedKey) {
      dispatch(addToast({ message: 'Config property key is required.', variant: 'warning', duration: 5000 }));
      return;
    }
    void applySelectedNodeConfigPatch({
      operation: 'add',
      path: configAddDraft.parentPath,
      key: Array.isArray(parentValue) ? 0 : normalizedKey,
      value: configAddDraft.value
    }).then((ok) => {
      if (ok) {
      setConfigAddDraft(null);
      }
    });
  }, [applySelectedNodeConfigPatch, configAddDraft, dispatch, selectedEditorNode]);

  const deleteSelectedNodeConfigAtPath = useCallback(
    (path: ConfigPathSegment[]) => {
      if (!selectedEditorNode) {
        return;
      }
      void applySelectedNodeConfigPatch({ operation: 'delete', path }).then((ok) => {
        if (ok) {
          setConfigEditorDraft((current) => (current && current.path.join('.') === path.join('.') ? null : current));
          setConfigAddDraft((current) => (current && current.parentPath.join('.') === path.join('.') ? null : current));
        }
      });
    },
    [applySelectedNodeConfigPatch, selectedEditorNode]
  );

  const handleValidateSignalRuleEngineConfig = useCallback(async () => {
    if (!selectedEditorNode || selectedEditorNode.type !== 'decision.signal_rule_engine') {
      return;
    }
    setValidatingSignalRuleEngine(true);
    setSignalRuleEngineValidationError(null);
    try {
      const response = await validateSignalRuleEngineConfig({
        nodeId: selectedEditorNode.nodeId,
        config: asRecord(selectedEditorNode.config),
        availableFeatures: signalRuleAvailableFeatures
      });
      setSignalRuleEngineValidation(response);
      const message = buildSignalRuleValidationToastMessage(response);
      dispatch(addToast({
        title: response.ok ? 'Signal rule DSL' : 'Signal rule DSL validation',
        message,
        variant: response.ok ? 'success' : 'warning',
        duration: response.ok ? 3000 : 8000
      }));
    } catch (validationError) {
      const message = validationError instanceof Error ? validationError.message : 'Failed to validate signal rule DSL.';
      setSignalRuleEngineValidationError(message);
      dispatch(addToast({ message, variant: 'error', duration: 3000 }));
    } finally {
      setValidatingSignalRuleEngine(false);
    }
  }, [dispatch, selectedEditorNode, signalRuleAvailableFeatures]);

  const selectAndApplySpecEditorDraft = (draft: Record<string, unknown>) => {
    if (!specEditorKind) {
      return;
    }
    const nextDraft = cloneJson(draft);
    setSpecEditorDraft(nextDraft);
    setStatus('Template applied to editor draft.');
    setError(null);
  };

  const selectSpecTemplate = async (kind: 'risk' | 'ee', templateId: string) => {
    if (!specEditorKind || specEditorKind !== kind) {
      return;
    }
    try {
      const response = await applySpecTemplate({
        kind,
        templateId,
        workflow: workflowDraft ?? null,
        workflowId: selectedWorkflowId,
        currentSpec: specEditorDraft
      });
      setSpecEditorDraft(cloneJson(response.spec));
      setRiskEeValidation(response.validation ?? null);
      setStatus('Template applied to editor draft.');
      setError(null);
    } catch (templateError) {
      setError(templateError instanceof Error ? templateError.message : 'Failed to apply template.');
    }
  };

  const handleApplySpecEditor = async () => {
    if (!specEditorKind || !workflowDraft || !selectedWorkflowId) {
      return;
    }
    try {
      const response = await applyWorkflowSpecEditorDraft(selectedWorkflowId, specEditorKind, {
        draft: specEditorDraft
      });
      if (!applyBackendWorkflowDraft(response)) {
        return;
      }
      setStatus('Spec applied to workflow draft. Use Save Workflow to persist it.');
      closeSpecEditor();
    } catch (applyError) {
      setError(applyError instanceof Error ? applyError.message : 'Failed to apply spec editor draft.');
    }
  };

  const buildWorkflowWithRuntimeSubscriptions = useCallback(
    (workflow: StudioWorkflowDefinition): StudioWorkflowDefinition => ({
      ...workflow,
      dataSubscriptionSpec: {
        subscriptions: derivedSubscriptions
      }
    }),
    [derivedSubscriptions]
  );

  const validateRuntimeRulesDraft = useCallback(
    async (workflow: StudioWorkflowDefinition): Promise<StudioRiskEEValidateResponse | null> => {
      setValidatingRuntimeRules(true);
      setRiskEeValidation(null);
      setEffectiveRuntimePreview(null);
      try {
        const payloadWorkflow = buildWorkflowWithRuntimeSubscriptions(workflow);
        const validation = await validateRiskEeSpec({ workflow: payloadWorkflow, workflowId: workflow.workflowId });
        setRiskEeValidation(validation);
        if (validation.ok) {
          setError(null);
        }
        try {
          const preview = await previewEffectiveRuntime({ workflow: payloadWorkflow, workflowId: workflow.workflowId });
          setEffectiveRuntimePreview(preview);
        } catch (previewError) {
          setEffectiveRuntimePreview(null);
          if (!validation.ok) {
            setError(previewError instanceof Error ? previewError.message : 'Failed to preview effective Runtime Rules');
          }
        }
        return validation;
      } catch (validationError) {
        setError(validationError instanceof Error ? validationError.message : 'Failed to validate Risk / EE specs');
        return null;
      } finally {
        setValidatingRuntimeRules(false);
      }
    },
    [buildWorkflowWithRuntimeSubscriptions]
  );

  const applyRuntimeRulesDefaultsDraft = useCallback(
    async (
      workflow: StudioWorkflowDefinition,
      riskMode: RuntimeRulesRiskChoice,
      eeMode: RuntimeRulesEeChoice
    ) => {
      setValidatingRuntimeRules(true);
      setRiskEeValidation(null);
      setEffectiveRuntimePreview(null);
      try {
        const payloadWorkflow = buildWorkflowWithRuntimeSubscriptions(workflow);
        const response = await applyRuntimeDefaults({
          workflow: payloadWorkflow,
          workflowId: payloadWorkflow.workflowId,
          riskMode,
          eeMode
        });
        setRiskEeValidation(response.validation);
        if (response.validation.ok) {
          setError(null);
        }
        try {
          const preview = await previewEffectiveRuntime({ workflow: response.workflow, workflowId: response.workflow.workflowId });
          setEffectiveRuntimePreview(preview);
        } catch {
          setEffectiveRuntimePreview(null);
        }
        return response;
      } catch (applyError) {
        setError(applyError instanceof Error ? applyError.message : 'Failed to apply Runtime Rules defaults');
        return null;
      } finally {
        setValidatingRuntimeRules(false);
      }
    },
    [buildWorkflowWithRuntimeSubscriptions]
  );

  const handleSaveWorkflow = async (changeNote: string): Promise<boolean> => {
    if (!workflowDraft || !workflowDetail || !selectedWorkflowId) {
      return false;
    }
    const normalizedChangeNote = changeNote.trim();
    if (!normalizedChangeNote) {
      dispatch(addToast({ message: 'Please enter release notes before saving the workflow.', variant: 'warning', duration: 5000 }));
      return false;
    }
    setSavingWorkflow(true);
    setError(null);
    setStatus(null);
    try {
      const nextWorkflow = buildWorkflowWithRuntimeSubscriptions(workflowDraft);
      const runtimeValidation = await validateRuntimeRulesDraft(nextWorkflow);
      if (!runtimeValidation || !runtimeValidation.ok) {
        if (runtimeValidation) {
          setRuntimeRulesRiskChoice(DEFAULT_RUNTIME_RULES_RISK_CHOICE);
          setRuntimeRulesEeChoice(DEFAULT_RUNTIME_RULES_EE_CHOICE);
          const defaults = await applyRuntimeRulesDefaultsDraft(
            nextWorkflow,
            DEFAULT_RUNTIME_RULES_RISK_CHOICE,
            DEFAULT_RUNTIME_RULES_EE_CHOICE
          );
          setRuntimeRulesFixModal({
            workflow: defaults?.workflow ?? nextWorkflow,
            validation: defaults?.validation ?? runtimeValidation
          });
        }
        dispatch(addToast({ message: 'Risk / EE validation failed. Choose explicit Runtime Rules before saving the workflow.', variant: 'warning', duration: 5000 }));
        return false;
      }
      const response = await saveWorkflow(selectedWorkflowId, {
        changeNote: normalizedChangeNote
      });
      setWorkflowDetail(response);
      setWorkflowDraft(response.workflow);
      setWorkflowDesignerBaseline(workflowDesignerSignature(response.workflow, deriveWorkflowSubscriptions(response.workflow)));
      setWorkflowDesignerDirtyFromBackend(false);
      setPendingWorkflowSaveChangeNote(null);
      setStatus('Workflow saved.');
      await refreshBase(response.workflow.workflowId);
      return true;
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save workflow');
      return false;
    } finally {
      setSavingWorkflow(false);
    }
  };

  const handleSaveWorkflowMetadata = async (): Promise<boolean> => {
    if (!workflowMetadataDraft || !workflowDetail || !selectedWorkflowId) {
      return false;
    }
    setSavingWorkflow(true);
    setError(null);
    setStatus(null);
    try {
      const response = await saveWorkflowMetadata(selectedWorkflowId, {
        workflow: workflowMetadataDraft
      });
      setWorkflowDetail(response);
      setWorkflowDraft(response.workflow);
      setWorkflowMetadataDraft(null);
      setIsWorkflowMetadataModalOpen(false);
      setStatus('Workflow details saved.');
      await refreshBase(response.workflow.workflowId);
      return true;
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save workflow details');
      return false;
    } finally {
      setSavingWorkflow(false);
    }
  };

  const openWorkflowMetadataModal = () => {
    if (!workflowDraft) {
      return;
    }
    setWorkflowMetadataDraft(cloneJson(workflowDraft));
    setIsWorkflowMetadataModalOpen(true);
  };

  const closeWorkflowMetadataModal = () => {
    if (savingWorkflow) {
      return;
    }
    setWorkflowMetadataDraft(null);
    setIsWorkflowMetadataModalOpen(false);
  };

  const openWorkflowSaveNotesModal = () => {
    if (!workflowDraft || !selectedWorkflowId || savingWorkflow || !isWorkflowDesignerDirty) {
      return;
    }
    setWorkflowSaveChangeNote('');
    setError(null);
    setIsWorkflowSaveNotesModalOpen(true);
  };

  const closeWorkflowSaveNotesModal = () => {
    if (savingWorkflow) {
      return;
    }
    setIsWorkflowSaveNotesModalOpen(false);
  };

  const handleConfirmWorkflowSave = async () => {
    const normalizedChangeNote = workflowSaveChangeNote.trim();
    if (!normalizedChangeNote) {
      dispatch(addToast({ message: 'Please enter release notes before saving the workflow.', variant: 'warning', duration: 5000 }));
      return;
    }
    setPendingWorkflowSaveChangeNote(normalizedChangeNote);
    setIsWorkflowSaveNotesModalOpen(false);
    const saved = await handleSaveWorkflow(normalizedChangeNote);
    if (saved) {
      setWorkflowSaveChangeNote('');
    }
  };

  const updateWorkflowMetadataDraft = useCallback(
    (updater: (current: StudioWorkflowDefinition) => StudioWorkflowDefinition) => {
      setWorkflowMetadataDraft((current) => (current ? updater(current) : current));
    },
    []
  );

  const handleApplyRuntimeRulesAndSave = async () => {
    if (!runtimeRulesFixModal || !workflowDetail || !selectedWorkflowId) {
      return;
    }
    const normalizedChangeNote = pendingWorkflowSaveChangeNote?.trim() ?? '';
    if (!normalizedChangeNote) {
      dispatch(addToast({ message: 'Please enter release notes before saving the workflow.', variant: 'warning', duration: 5000 }));
      setRuntimeRulesFixModal(null);
      setIsWorkflowSaveNotesModalOpen(true);
      return;
    }
    setSavingWorkflow(true);
    setError(null);
    setStatus(null);
    try {
      const defaults = await applyRuntimeRulesDefaultsDraft(
        runtimeRulesFixModal.workflow,
        runtimeRulesRiskChoice,
        runtimeRulesEeChoice
      );
      if (!defaults || !defaults.validation.ok) {
        setRuntimeRulesFixModal({
          workflow: defaults?.workflow ?? runtimeRulesFixModal.workflow,
          validation: defaults?.validation ?? runtimeRulesFixModal.validation
        });
        dispatch(addToast({ message: 'Selected Runtime Rules are still invalid. Review the Risk / EE issues before saving.', variant: 'warning', duration: 5000 }));
        return;
      }
      const response = await saveWorkflow(selectedWorkflowId, {
        changeNote: normalizedChangeNote
      });
      setRuntimeRulesFixModal(null);
      setWorkflowDetail(response);
      setWorkflowDraft(response.workflow);
      setWorkflowDesignerBaseline(workflowDesignerSignature(response.workflow, deriveWorkflowSubscriptions(response.workflow)));
      setPendingWorkflowSaveChangeNote(null);
      setStatus('Workflow saved with explicit Runtime Rules.');
      await refreshBase(response.workflow.workflowId);
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save workflow with Runtime Rules');
    } finally {
      setSavingWorkflow(false);
    }
  };

  const handleRuntimeRulesRiskChoiceChange = (choice: RuntimeRulesRiskChoice) => {
    setRuntimeRulesRiskChoice(choice);
    if (!runtimeRulesFixModal) {
      return;
    }
    void applyRuntimeRulesDefaultsDraft(runtimeRulesFixModal.workflow, choice, runtimeRulesEeChoice).then((response) => {
      if (response) {
        setRuntimeRulesFixModal({ workflow: response.workflow, validation: response.validation });
      }
    });
  };

  const handleRuntimeRulesEeChoiceChange = (choice: RuntimeRulesEeChoice) => {
    setRuntimeRulesEeChoice(choice);
    if (!runtimeRulesFixModal) {
      return;
    }
    void applyRuntimeRulesDefaultsDraft(runtimeRulesFixModal.workflow, runtimeRulesRiskChoice, choice).then((response) => {
      if (response) {
        setRuntimeRulesFixModal({ workflow: response.workflow, validation: response.validation });
      }
    });
  };

  const openWorkflowDeleteConfirm = () => {
    if (!selectedWorkflowId) {
      return;
    }
    const selectedWorkflowSummary =
      workflowsWorkflowItems.find((item) => item.workflowId === selectedWorkflowId) ??
      workflows.find((item) => item.workflowId === selectedWorkflowId);
    const workflowName =
      workflowDraft?.name ||
      workflowDetail?.workflow.name ||
      selectedWorkflowSummary?.name ||
      selectedWorkflowId;
    setWorkflowDeleteConfirm({ workflowId: selectedWorkflowId, name: workflowName });
  };

  const closeWorkflowDeleteConfirm = () => {
    if (deletingWorkflowId) {
      return;
    }
    setWorkflowDeleteConfirm(null);
  };

  const handleDeleteWorkflow = async () => {
    if (!workflowDeleteConfirm) {
      return;
    }
    const { workflowId, name } = workflowDeleteConfirm;
    const deletedIndex = workflowsWorkflowItems.findIndex((item) => item.workflowId === workflowId);
    const nextWorkflowId =
      deletedIndex >= 0
        ? (
            workflowsWorkflowItems[deletedIndex + 1]?.workflowId ??
            workflowsWorkflowItems[deletedIndex - 1]?.workflowId ??
            null
          )
        : null;
    setDeletingWorkflowId(workflowId);
    setError(null);
    setStatus(null);
    try {
      const response = await deleteWorkflow(workflowId);
      if (!response.deleted) {
        throw new Error('Workflow was not deleted by the server.');
      }
      setWorkflowDetail(null);
      setWorkflowDraft(null);
      setValidationResult(null);
      setBindingResolution(null);
      setNodeDebugResult(null);
      setWorkflowRun(null);
      setWorkflowRuns([]);
      setRunNodes([]);
      setSelectedRunNodeId(null);
      setSelectedEditorNodeId(null);
      if (selectedWorkflowId === workflowId) {
        setSelectedWorkflowId(nextWorkflowId);
      }
      setWorkflowDeleteConfirm(null);
      await refreshBase(selectedWorkflowId === workflowId ? nextWorkflowId : selectedWorkflowId);
      setStatus(`Workflow "${name}" deleted.`);
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Failed to delete workflow');
    } finally {
      setDeletingWorkflowId(null);
    }
  };

  const handleArchiveWorkflow = async (workflow: StudioWorkflowSummary) => {
    if (archivingWorkflowId) {
      return;
    }
    const confirmed = window.confirm(`Archive workflow "${workflow.name}"?`);
    if (!confirmed) {
      return;
    }
    setArchivingWorkflowId(workflow.workflowId);
    setError(null);
    setStatus(null);
    try {
      await archiveWorkflow(workflow.workflowId);
      if (selectedWorkflowId === workflow.workflowId) {
        setWorkflowDetail(null);
        setWorkflowDraft(null);
        setValidationResult(null);
        setBindingResolution(null);
        setNodeDebugResult(null);
        setWorkflowRun(null);
        setWorkflowRuns([]);
        setRunNodes([]);
        setSelectedRunNodeId(null);
        setSelectedEditorNodeId(null);
        setSelectedWorkflowId(null);
      }
      await refreshBase();
      setStatus(`Workflow "${workflow.name}" archived.`);
    } catch (archiveError) {
      setError(archiveError instanceof Error ? archiveError.message : 'Failed to archive workflow');
    } finally {
      setArchivingWorkflowId(null);
    }
  };

  const handleValidateWorkflow = async () => {
    if (!workflowDraft || !selectedWorkflowId) {
      return;
    }
    try {
      setStatus(null);
      const response = await validateWorkflow(selectedWorkflowId);
      setValidationResult(response);
      setDetailTab('checks');
    } catch (validateError) {
      setError(validateError instanceof Error ? validateError.message : 'Failed to validate workflow');
    }
  };

  const openWorkflowSourceModal = useCallback(() => {
    if (!workflowDraft) {
      return;
    }
    setWorkflowSourceText('');
    setWorkflowSourceError(null);
    setWorkflowSourceIssues([]);
    setIsWorkflowSourceModalOpen(true);
  }, [workflowDraft]);

  const closeWorkflowSourceModal = useCallback(() => {
    if (refreshingWorkflowSource) {
      return;
    }
    setIsWorkflowSourceModalOpen(false);
    setWorkflowSourceError(null);
    setWorkflowSourceIssues([]);
  }, [refreshingWorkflowSource]);

  const openWorkflowVersionsModal = useCallback(() => {
    setWorkflowVersionPage(1);
    setWorkflowVersionView('list');
    setWorkflowVersions(null);
    setWorkflowVersionTreeVersions(null);
    setIsWorkflowVersionsModalOpen(true);
  }, []);

  const closeWorkflowVersionsModal = useCallback(() => {
    setIsWorkflowVersionsModalOpen(false);
  }, []);

  const handleLoadWorkflowVersion = useCallback(
    async (version: number) => {
      if (!selectedWorkflowId) {
        return;
      }
      if (isWorkflowDesignerDirty && workflowDetail?.versionNumber !== version) {
        if (!window.confirm('Workflow Designer has unsaved changes. Switch versions and discard these changes?')) {
          return;
        }
      }
      setLoadingWorkflowVersionNumber(version);
      setError(null);
      try {
        const activation = await activateWorkflowVersion(selectedWorkflowId, version);
        // Reload the canonical active definition after activation.  The
        // activation response is enough to update the version badge, but the
        // designer also needs the active node-config projection and every
        // runtime spec from the newly persisted definition.
        const [response, nextSpecSummary] = await Promise.all([
          fetchWorkflowDetailWithNodeConfigs(activation.workflow.workflowId),
          fetchSpecSummary({ workflowId: activation.workflow.workflowId })
        ]);
        setWorkflowDetail(response);
        setWorkflowDraft(response.workflow);
        setWorkflowDesignerBaseline(workflowDesignerSignature(response.workflow, deriveWorkflowSubscriptions(response.workflow)));
        setSpecSummary(nextSpecSummary);
        closeSpecEditor();
        setSelectedEditorNodeId((previous) =>
          response.workflow.nodes.some((item) => item.nodeId === previous)
            ? previous
            : response.workflow.nodes[0]?.nodeId ?? null
        );
        setValidationResult(null);
        setBindingResolution(null);
        setNodeDebugResult(null);
        setWorkflowRun(null);
        setWorkflowRuns([]);
        setRunNodes([]);
        setSelectedRunNodeId(null);
        setDetailTab('designer');
        setIsWorkflowVersionsModalOpen(false);
        setStatus(`Workflow version ${version} is now active.`);
        await refreshBase(response.workflow.workflowId);
        setSelectedWorkflowId(response.workflow.workflowId);
      } catch (loadError) {
        setError(loadError instanceof Error ? loadError.message : 'Failed to activate workflow version');
      } finally {
        setLoadingWorkflowVersionNumber(null);
      }
    },
    [closeSpecEditor, isWorkflowDesignerDirty, refreshBase, selectedWorkflowId, workflowDetail?.versionNumber]
  );

  const handleRefreshWorkflowSource = useCallback(async () => {
    if (!workflowDraft || !workflowDetail || !selectedWorkflowId) {
      return;
    }
    if (!workflowSourceText.trim()) {
      setWorkflowSourceError('Workflow JSON/YAML content is required.');
      return;
    }
    setRefreshingWorkflowSource(true);
    setWorkflowSourceError(null);
    setWorkflowSourceIssues([]);
    setError(null);
    setStatus(null);
    try {
      const saved = await saveWorkflowSource(selectedWorkflowId, {
        sourceText: workflowSourceText,
        changeNote: 'Update workflow from manual JSON/YAML source'
      });
      if (!applyBackendWorkflowDraft(saved)) {
        setWorkflowSourceIssues(saved.issues ?? []);
        setWorkflowSourceError(saved.issues.find((issue) => issue.severity === 'error')?.message ?? 'Validation failed.');
        return;
      }
      setIsWorkflowSourceModalOpen(false);
      setStatus('Workflow source applied to draft. Use Save Workflow to persist it.');
    } catch (error) {
      setWorkflowSourceError(error instanceof Error ? error.message : 'Failed to save workflow source.');
    } finally {
      setRefreshingWorkflowSource(false);
    }
  }, [
    refreshBase,
    applyBackendWorkflowDraft,
    selectedWorkflowId,
    workflowDraft,
    workflowDetail,
    workflowSourceText
  ]);

  const handleResolveBindings = async () => {
    if (!workflowDraft || !selectedWorkflowId) {
      return;
    }
    try {
      const response = await resolveWorkflowBindings(selectedWorkflowId);
      setBindingResolution(response);
      setDetailTab('checks');
    } catch (resolveError) {
      setError(resolveError instanceof Error ? resolveError.message : 'Failed to resolve workflow bindings');
    }
  };

  const handleRunWorkflow = async () => {
    if (!selectedWorkflowId) {
      return;
    }
    setIsRunMenuOpen(false);
    setRunningWorkflow(true);
    setError(null);
    setStatus(null);
    try {
      const response = await runWorkflowAsync({
        workflowId: selectedWorkflowId,
        inputs: {},
        variables: {}
      });
      setWorkflowRun(response.run);
      setWorkflowRuns((current) => [response.run, ...current.filter((item) => item.runId !== response.run.runId)]);
      setRunNodes(response.run.nodeRuns ?? []);
      setSelectedRunNodeId((previous) => previous ?? selectedEditorNodeId ?? workflowDraft?.nodes[0]?.nodeId ?? null);
      setSelectedRunNodeDetail(null);
      if (response.run.status === 'failed') {
        notifyWorkflowRunBusinessFailure(response.run);
      } else {
        setStatus('Workflow run started. Inspect node debug output below the canvas.');
        pollWorkflowRunUntilSettled(response.run.runId);
      }
    } catch (runError) {
      setError(runError instanceof Error ? runError.message : 'Failed to queue workflow run');
    } finally {
      setRunningWorkflow(false);
    }
  };

  const openBacktestModalForWorkflow = () => {
    if (!selectedWorkflowId) {
      return;
    }
    setIsRunMenuOpen(false);
    noteCreditConsumption();
    setBacktestWorkflowId(selectedWorkflowId);
    setBacktestRunId(null);
    setBacktestCreateNonce((current) => current + 1);
    switchActiveView('backtests');
  };

  const handleBacktestCreateAutoOpenHandled = useCallback((requestKey: number) => {
    setBacktestCreateNonce((current) => (current === requestKey ? 0 : current));
  }, []);

  const openSimulationModalForWorkflow = () => {
    if (!selectedWorkflowId) {
      return;
    }
    setIsRunMenuOpen(false);
    noteCreditConsumption();
    setSimulationWorkflowId(selectedWorkflowId);
    setSimulationWorkflowVersion(workflowDetail?.versionNumber ?? null);
    setSimulationPrefill(null);
    setSimulationRunId(null);
    setSimulationCreateNonce((current) => current + 1);
    switchActiveView('simulations');
  };

  const openSimulationFromBacktest = useCallback((prefill: StudioSimulationPrefill) => {
    setSimulationWorkflowId(prefill.workflowId);
    setSimulationWorkflowVersion(prefill.workflowVersion ?? null);
    setSimulationPrefill(prefill);
    setSimulationRunId(null);
    setSimulationCreateNonce((current) => current + 1);
    switchActiveView('simulations');
  }, [switchActiveView]);

  const handleSimulationCreateAutoOpenHandled = useCallback((requestKey: number) => {
    setSimulationCreateNonce((current) => (current === requestKey ? 0 : current));
  }, []);

  const handleStartStageJob = async (stageId: StageId, action: 'collect' | 'analyze') => {
    if (!workflowDraft) {
      return;
    }
    const stageNode = workflowDraft.nodes.find((item) => inferStageId(item) === stageId) ?? null;
    const stageKey = `${stageId}:${action}`;
    setRunningStageKey(stageKey);
    setDetailTab('stage-jobs');
    try {
      const initial = await startStageJob({
        action,
        stageId,
        symbol: workflowDraft.executionProfile.symbol ?? null,
        variables: stageNode ? { nodeId: stageNode.nodeId } : {}
      });
      setStageJobs((current) => ({ ...current, [stageId]: initial }));
      let currentJob = initial;
      while (currentJob.status === 'queued' || currentJob.status === 'running') {
        await new Promise((resolve) => window.setTimeout(resolve, 1200));
        currentJob = await fetchStageJob(currentJob.jobId);
        setStageJobs((current) => ({ ...current, [stageId]: currentJob }));
      }
    } catch (stageError) {
      setError(stageError instanceof Error ? stageError.message : 'Failed to run stage job');
    } finally {
      setRunningStageKey(null);
    }
  };

  const openAgentDialog = (mode: AgentDialogMode) => {
    setAgentDialogMode(mode);
    setAgentResearchSource(null);
    setAgentPrompt('');
    setAgentAttachments([]);
    setAgentSession(null);
    setAgentDialogError(null);
  };

  const openResearchAgentDialog = useCallback((source: StudioResearchSource) => {
    const mode: AgentDialogMode = 'research-workflow';
    const pinescript = researchSourceField(source, 'pinescript');
    const subtitleText = researchSourceField(source, 'subtitleText');
    const linkedWorkflowId = existingResearchLinkedWorkflowId(source);
    const attachments = [
      pinescript ? buildAgentAttachment('pinescript.pine', pinescript, 'text/x-pinescript') : null,
      subtitleText ? buildAgentAttachment('subtitle.txt', subtitleText, 'text/plain') : null
    ].filter((item): item is AgentAttachment => item !== null);
    setAgentDialogMode(mode);
    setAgentResearchSource(source);
    setAgentPrompt(buildResearchWorkflowPrompt(source, linkedWorkflowId));
    setAgentAttachments(attachments);
    setAgentSession(null);
    setAgentDialogError(null);
  }, [existingResearchLinkedWorkflowId]);

  const openWorkflowDebugAgent = useCallback(async () => {
    if (!workflowDraft) {
      dispatch(addToast({ message: 'No workflow is selected for AI debug.', variant: 'warning', duration: 5000 }));
      return;
    }
    noteCreditConsumption();
    setAgentBusy(true);
    setAgentDialogError(null);
    try {
      const debugPayload = {
        selectedRunNodeId,
        selectedRunNodeDetail,
        nodeDebugResult,
        workflowRun,
        runNodes
      };
      const attachments = [
        buildAgentAttachment('current_workflow.json', JSON.stringify(workflowDraft, null, 2), 'application/json'),
        buildAgentAttachment('workflow_debug_logs.json', JSON.stringify(debugPayload, null, 2), 'application/json')
      ];
      const session = await createStrategyStudioAgentSession(
        '',
        `Debug Workflow: ${normalizeAgentSessionTitlePart(workflowDraft.name, workflowDraft.workflowId)}`,
        {
          agentMode: 'modify-workflow',
          workflowId: workflowDraft.workflowId,
          runtimeSpecs: {
            riskSpec: workflowDraft.runtimeSpecs?.riskSpec ?? null,
            eeSpec: workflowDraft.runtimeSpecs?.eeSpec ?? null,
            orderSpec: workflowDraft.runtimeSpecs?.orderSpec ?? null,
            simulationSpec: workflowDraft.simulationSpec ?? null
          },
          debugLogs: debugPayload
        }
      );
      const prompt = [
        '/modify_workflow',
        '',
        '请分析附件中的 current_workflow.json 和 workflow_debug_logs.json，定位 workflow run/backtest 失败原因，并输出完整修复后的 SPEC V2 workflow revision。',
        '重点检查 decision.coded_signal 的 generate_signal(inputs, config, helpers) 合约、bars/features 输入、None 迭代、输出 trade_signal_batch 链路，以及是否能产生 vectorized signal rows。',
        '优先把大段 coded signal 拆分为标准节点：market_bars 数据接收、feature.indicator_pack feature 计算、decision.signal_rule_engine 条件组合、execution.trade_signal_batch 信号输出；只有不可标准化的最终决策片段保留在 decision.coded_signal。'
      ].join('\n');
      const updated = await appendAgentSessionMessage(session.sessionId, prompt, serializeAgentAttachments(attachments));
      setAgentDialogMode('modify-workflow');
      setAgentResearchSource(null);
      setAgentPrompt('');
      setAgentAttachments([]);
      setAgentSession(updated);
      void refreshAgentRunsForSession(updated.sessionId);
    } catch (agentError) {
      setAgentDialogError(agentError instanceof Error ? agentError.message : 'Failed to start AI debug');
      setAgentDialogMode('modify-workflow');
    } finally {
      setAgentBusy(false);
    }
  }, [
    dispatch,
    nodeDebugResult,
    refreshAgentRunsForSession,
    runNodes,
    selectedRunNodeId,
    selectedRunNodeDetail,
    noteCreditConsumption,
    workflowDraft,
    workflowRun
  ]);

  const closeAgentDialog = useCallback(() => {
    setAgentDialogMode(null);
    setAgentResearchSource(null);
    setAgentAttachments([]);
    setAgentBusy(false);
    setAgentDialogError(null);
  }, []);

  const openAppliedWorkflowInDesigner = useCallback(
    async (session: StudioAgentSession, options: { closeDialog?: boolean } = {}) => {
      const workflowId = getWorkflowIdFromAgentSession(session);
      if (!workflowId) {
        return false;
      }
      const response = await fetchWorkflowDetailWithNodeConfigs(workflowId);
      setWorkflowDetail(response);
      setWorkflowDraft(response.workflow);
      setWorkflowDesignerBaseline(workflowDesignerSignature(response.workflow, deriveWorkflowSubscriptions(response.workflow)));
      setSelectedEditorNodeId((previous) =>
        response.workflow.nodes.some((item) => item.nodeId === previous)
          ? previous
          : response.workflow.nodes[0]?.nodeId ?? null
      );
      setValidationResult(null);
      setBindingResolution(null);
      setNodeDebugResult(null);
      setWorkflowRun(null);
      setWorkflowRuns([]);
      setRunNodes([]);
      setSelectedRunNodeId(null);
      setSelectedWorkflowId(workflowId);
      setDetailTab('designer');
      startTransition(() => {
        navigate(STUDIO_VIEW_PATHS.workflows);
      });
      if (options.closeDialog) {
        closeAgentDialog();
      }
      setStatus(`Workflow ${workflowId} updated from agent revision.`);
      await refreshBase(workflowId);
      return true;
    },
    [closeAgentDialog, navigate, refreshBase]
  );

  const agentDialogDismiss = useTopModalDismiss(agentDialogMode !== null, closeAgentDialog);
  const workflowSaveNotesModalDismiss = useTopModalDismiss(isWorkflowSaveNotesModalOpen, closeWorkflowSaveNotesModal);
  const createWorkflowModalDismiss = useTopModalDismiss(isCreateWorkflowOpen, closeCreateWorkflowModal);
  const workflowMetadataModalDismiss = useTopModalDismiss(isWorkflowMetadataModalOpen, closeWorkflowMetadataModal);
  const runtimeRulesFixModalDismiss = useTopModalDismiss(Boolean(runtimeRulesFixModal), () => setRuntimeRulesFixModal(null));
  const specEditorModalDismiss = useTopModalDismiss(specEditorKind !== null, closeSpecEditor);
  const workflowSourceModalDismiss = useTopModalDismiss(isWorkflowSourceModalOpen, closeWorkflowSourceModal);
  const workflowVersionsModalDismiss = useTopModalDismiss(isWorkflowVersionsModalOpen, closeWorkflowVersionsModal);
  const workflowDeleteConfirmModalDismiss = useTopModalDismiss(Boolean(workflowDeleteConfirm), closeWorkflowDeleteConfirm);
  const workflowEvaluationReportDismiss = useTopModalDismiss(workflowEvaluationReport !== null, () => setWorkflowEvaluationReport(null));
  const configAddModalDismiss = useTopModalDismiss(Boolean(configAddDraft), () => setConfigAddDraft(null));
  const edgeAddModalDismiss = useTopModalDismiss(isEdgeAddModalOpen, () => setIsEdgeAddModalOpen(false));
  const agentHistoryDeleteConfirmDismiss = useTopModalDismiss(Boolean(agentHistoryDeleteConfirm), () => {
    if (!deletingAgentHistorySessionId) {
      setAgentHistoryDeleteConfirm(null);
    }
  });

  const workflowVersionTreeRoots = useMemo(
    () => buildWorkflowVersionTree(workflowVersionTreeVersions?.items ?? []),
    [workflowVersionTreeVersions?.items]
  );

  const renderWorkflowVersionTreeNodes = (nodes: WorkflowVersionTreeNode[]): ReactNode => {
    return nodes.map((node) => (
      <div key={`${node.item.workflowId}-${node.item.version}`} className={styles.workflowVersionTreeNodeGroup}>
        {node.children.length ? (
          <div className={styles.workflowVersionTreeChildren}>{renderWorkflowVersionTreeNodes(node.children)}</div>
        ) : null}
        <button
          type="button"
          className={clsx(
            styles.workflowVersionTreeNode,
            workflowDetail?.versionNumber === node.item.version && styles.workflowVersionTreeNodeActive
          )}
          onClick={() => void handleLoadWorkflowVersion(node.item.version)}
          disabled={loadingWorkflowVersionNumber === node.item.version}
          style={{ '--version-depth': node.depth } as CSSProperties}
        >
          <strong>Version {node.item.version}</strong>
          <span>{formatTime(node.item.updatedAt)}</span>
          <span>{node.item.changeNote?.trim() || 'No release notes'}</span>
          <small>
            {node.parentVersion == null
              ? 'Root version'
              : `Based on Version ${node.parentVersion}`}
          </small>
        </button>
      </div>
    ));
  };

  const handleRunAgent = async (mode: AgentDialogMode) => {
    const prompt = agentPrompt.trim();
    if (!prompt) {
      setAgentDialogError('Agent prompt is empty');
      return;
    }
    noteCreditConsumption();
    setAgentBusy(true);
    setAgentDialogError(null);
    try {
      let effectivePrompt = prompt;
      let researchWorkflowId = mode === 'research-workflow' ? existingResearchLinkedWorkflowId(agentResearchSource) : '';
      if (researchWorkflowId) {
        try {
          await fetchWorkflowDetail(researchWorkflowId);
        } catch {
          setMissingAgentResearchWorkflowIds((current) => new Set(current).add(researchWorkflowId));
          effectivePrompt = effectivePrompt.replace(
            /^目标：修改已有 workflow .+$/m,
            '目标：基于 research idea 和已附加资料生成新的 workflow draft。旧 linked workflow 已不存在，不要修改或保留旧 workflowId。'
          );
          researchWorkflowId = '';
          setStatus('Linked workflow no longer exists. Creating a new workflow draft from this idea.');
        }
      }
      const session = await createStrategyStudioAgentSession(
        '',
        buildAgentSessionTitle(mode, prompt),
        buildAgentDialogContext(researchWorkflowId)
      );
      setAgentPrompt('');
      const command = mode === 'research-workflow'
        ? `${researchWorkflowId ? '/modify_workflow' : '/generate_strategy_intent'}\n\n${effectivePrompt}`
        : effectivePrompt;
      const updated = await appendAgentSessionMessage(
        session.sessionId,
        command,
        mode === 'research-workflow' ? serializeAgentAttachments(agentAttachments) : []
      );
      if (mode === 'research-workflow') {
        setAgentAttachments([]);
      }
      setAgentSession(updated);
      void refreshAgentRunsForSession(updated.sessionId);
    } catch (agentError) {
      setAgentDialogError(agentError instanceof Error ? agentError.message : 'Failed to start agent session');
    } finally {
      setAgentBusy(false);
    }
  };

  const handleSendAgentFollowup = async () => {
    if (!agentSession || !agentPrompt.trim()) {
      return;
    }
    noteCreditConsumption();
    setAgentBusy(true);
    setAgentDialogError(null);
    try {
      const session = await appendAgentSessionMessage(
        agentSession.sessionId,
        agentPrompt.trim(),
        serializeAgentAttachments(agentAttachments)
      );
      setAgentSession(session);
      void refreshAgentRunsForSession(session.sessionId);
      setAgentPrompt('');
      setAgentAttachments([]);
    } catch (agentError) {
      setAgentDialogError(agentError instanceof Error ? agentError.message : 'Failed to send agent message');
    } finally {
      setAgentBusy(false);
    }
  };

  const handleSendAgentHelp = async () => {
    if (!agentDialogMode) {
      return;
    }
    setAgentBusy(true);
    setAgentDialogError(null);
    try {
      const session =
        agentSession ??
        (await createStrategyStudioAgentSession(
          '',
          buildAgentSessionTitle(agentDialogMode),
          agentDialogContext
        ));
      const updated = await appendAgentSessionMessage(session.sessionId, '/help');
      setAgentSession(updated);
      void refreshAgentRunsForSession(updated.sessionId);
      setAgentPrompt('');
    } catch (agentError) {
      setAgentDialogError(agentError instanceof Error ? agentError.message : 'Failed to load agent help');
    } finally {
      setAgentBusy(false);
    }
  };

  const handleAgentAttachmentSelect = async (event: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(event.target.files ?? []);
    event.target.value = '';
    if (!files.length) {
      return;
    }
    try {
      const nextAttachments = await Promise.all(
        files.map(async (file) => buildAgentAttachment(file.name, await file.text(), file.type || 'text/plain'))
      );
      setAgentAttachments((current) => {
        const existingContents = new Set(current.map((item) => item.content));
        return [
          ...current,
          ...nextAttachments.filter((item) => !existingContents.has(item.content))
        ];
      });
    } catch (attachmentError) {
      setAgentDialogError(attachmentError instanceof Error ? attachmentError.message : 'Failed to read attachment');
    }
  };

  const removeAgentAttachment = (attachmentId: string) => {
    setAgentAttachments((current) => current.filter((item) => item.id !== attachmentId));
  };

  const toggleAgentMessageExpanded = (messageId: string) => {
    setExpandedAgentMessageIds((current) => {
      const next = new Set(current);
      if (next.has(messageId)) {
        next.delete(messageId);
      } else {
        next.add(messageId);
      }
      return next;
    });
  };

  const runAgentSessionAction = async (sessionId: string, action: Pick<StudioAgentAction, 'actionId' | 'command'>): Promise<StudioAgentSession> => {
    const command = action.command.trim();
    const isChatCommand = ['/help', '/examples', '/status', '/artifacts'].includes(command);
    return isChatCommand
      ? appendAgentSessionMessage(sessionId, command)
      : (await triggerAgentSessionAction(sessionId, action.actionId), await fetchAgentSession(sessionId));
  };

  const handleSaveGeneratedWorkflow = async (
    session: StudioAgentSession,
    setActionError: (message: string | null) => void = setAgentDialogError
  ): Promise<boolean> => {
    const draftArtifact = [...getAgentSessionArtifacts(session)].reverse().find((artifact) => artifact.type === 'workflow_draft');
    const draftContent = asPlainRecord(draftArtifact?.content);
    if (!draftContent) {
      setActionError('No workflow draft artifact is available.');
      return false;
    }
    setAgentBusy(true);
    setActionError(null);
    try {
      const draftWorkflow = cloneJson(unwrapWorkflowEditorInput(draftContent)) as unknown as StudioWorkflowDefinition;
      const workflowId = stringValue(draftWorkflow.workflowId)
        || stringValue(draftArtifact?.metadata?.workflowId)
        || generateWorkflowId();
      const researchIdea = asPlainRecord(session.context?.researchIdea);
      const researchSourceId = stringValue(researchIdea?.sourceId);
      if (researchSourceId) {
        draftWorkflow.metadata = {
          ...asPlainRecord(draftWorkflow.metadata),
          researchSourceId
        };
      }
      const response = await saveWorkflow(workflowId, {
        changeNote: 'Save agent-generated workflow draft',
        workflow: draftWorkflow
      });
      setWorkflowDetail(response);
      setWorkflowDraft(response.workflow);
      setWorkflowDesignerBaseline(workflowDesignerSignature(response.workflow, deriveWorkflowSubscriptions(response.workflow)));
      openWorkflowAfterCreate(response.workflow.workflowId);
      setStatus(researchSourceId ? 'Workflow saved and linked to research idea.' : 'Workflow saved.');
      await refreshBase(response.workflow.workflowId);
      closeAgentDialog();
      return true;
    } catch (saveError) {
      setActionError(saveError instanceof Error ? saveError.message : 'Failed to save generated workflow');
      return false;
    } finally {
      setAgentBusy(false);
    }
  };

  const handleRunAgentAction = async (action: Pick<StudioAgentAction, 'actionId' | 'command'>) => {
    if (!agentSession) {
      return;
    }
    if (action.actionId === 'save_workflow') {
      await handleSaveGeneratedWorkflow(agentSession);
      return;
    }
    if (action.command.trim() === '/artifacts') {
      let session = agentSession;
      if (!getAgentSessionArtifacts(session).length) {
        setAgentBusy(true);
        setAgentDialogError(null);
        try {
          session = await fetchAgentSession(session.sessionId);
          loadedAgentSessionIdsRef.current.add(session.sessionId);
          updateAgentSessionSnapshot(session);
        } catch (agentError) {
          setAgentDialogError(agentError instanceof Error ? agentError.message : 'Failed to load agent artifacts');
          setAgentBusy(false);
          return;
        }
        setAgentBusy(false);
      }
      const report = buildWorkflowEvaluationReport(session);
      if (report) {
        setWorkflowEvaluationReport(report);
        return;
      }
    if (session.state === 'workflow_evaluation_ready') {
      setAgentDialogError('No workflow evaluation artifact is available for this session.');
      return;
    }
    }
    noteCreditConsumption();
    setAgentBusy(true);
    setAgentDialogError(null);
    try {
      const refreshed = await runAgentSessionAction(agentSession.sessionId, action);
      updateAgentSessionSnapshot(refreshed);
      void refreshAgentRunsForSession(refreshed.sessionId);
      const appliedWorkflow = action.actionId === 'apply_workflow_revision'
        ? await openAppliedWorkflowInDesigner(refreshed, { closeDialog: true })
        : false;
      if (!appliedWorkflow) {
        await refreshBase();
      }
    } catch (agentError) {
      setAgentDialogError(agentError instanceof Error ? agentError.message : 'Failed to run agent action');
    } finally {
      setAgentBusy(false);
    }
  };

  const handleCancelAgentRun = async (run: StudioAgentRun) => {
    setAgentDialogError(null);
    try {
      const cancelled = await cancelAgentRun(run.runId);
      setAgentRuns((current) => current.map((item) => (item.runId === cancelled.runId ? cancelled : item)));
      if (agentSession?.sessionId === cancelled.sessionId) {
        void fetchAgentSession(cancelled.sessionId).then(setAgentSession).catch(() => undefined);
      }
      void refreshAgentRunsForSession(cancelled.sessionId);
    } catch (cancelError) {
      setAgentDialogError(cancelError instanceof Error ? cancelError.message : 'Failed to cancel agent run');
    }
  };

  const handleRetryAgentRun = async (run: StudioAgentRun, scope: 'dialog' | 'history') => {
    if (scope === 'dialog') {
      setAgentBusy(true);
      setAgentDialogError(null);
    } else {
      setAgentHistoryBusy(true);
      setAgentHistoryError(null);
    }
    try {
      const retry = await retryAgentRun(run.runId);
      setAgentRuns((current) => {
        const index = current.findIndex((item) => item.runId === retry.runId);
        if (index < 0) {
          return [retry, ...current];
        }
        const next = current.slice();
        next[index] = retry;
        return next;
      });
      void refreshAgentRunsForSession(retry.sessionId);
    } catch (retryError) {
      const message = retryError instanceof Error ? retryError.message : 'Failed to retry agent run';
      if (scope === 'dialog') {
        setAgentDialogError(message);
      } else {
        setAgentHistoryError(message);
      }
    } finally {
      if (scope === 'dialog') {
        setAgentBusy(false);
      } else {
        setAgentHistoryBusy(false);
      }
    }
  };

  const handleSendAgentHistoryMessage = async () => {
    if (!selectedAgentHistorySession || !agentHistoryPrompt.trim()) {
      return;
    }
    setAgentHistoryBusy(true);
    setAgentHistoryError(null);
    try {
      const session = await appendAgentSessionMessage(selectedAgentHistorySession.sessionId, agentHistoryPrompt.trim());
      updateAgentSessionSnapshot(session);
      void refreshAgentRunsForSession(session.sessionId);
      setAgentHistoryPrompt('');
      await refreshBase();
    } catch (agentError) {
      setAgentHistoryError(agentError instanceof Error ? agentError.message : 'Failed to send agent message');
    } finally {
      setAgentHistoryBusy(false);
    }
  };

  const handleRunAgentHistoryAction = async (action: Pick<StudioAgentAction, 'actionId' | 'command'>) => {
    if (!selectedAgentHistorySession) {
      return;
    }
    if (action.actionId === 'save_workflow') {
      await handleSaveGeneratedWorkflow(selectedAgentHistorySession, setAgentHistoryError);
      return;
    }
    if (action.command.trim() === '/artifacts') {
      let session = selectedAgentHistorySession;
      if (!getAgentSessionArtifacts(session).length) {
        setAgentHistoryBusy(true);
        setAgentHistoryError(null);
        try {
          session = await fetchAgentSession(session.sessionId);
          loadedAgentSessionIdsRef.current.add(session.sessionId);
          updateAgentSessionSnapshot(session);
        } catch (agentError) {
          setAgentHistoryError(agentError instanceof Error ? agentError.message : 'Failed to load agent artifacts');
          setAgentHistoryBusy(false);
          return;
        }
        setAgentHistoryBusy(false);
      }
      const artifacts = getAgentSessionArtifacts(session);
      const report = buildWorkflowEvaluationReport(session);
      if (report) {
        setWorkflowEvaluationReport(report);
        return;
      }
      if (!artifacts.length) {
        setAgentHistoryError('No artifacts are available for this session.');
        return;
      }
      setAgentHistoryError(null);
      setIsAgentHistoryArtifactsOpen(true);
      window.setTimeout(() => agentHistoryArtifactsRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 0);
      return;
    }
    noteCreditConsumption();
    setAgentHistoryBusy(true);
    setAgentHistoryError(null);
    try {
      const session = await runAgentSessionAction(selectedAgentHistorySession.sessionId, action);
      updateAgentSessionSnapshot(session);
      void refreshAgentRunsForSession(session.sessionId);
      const appliedWorkflow = action.actionId === 'apply_workflow_revision'
        ? await openAppliedWorkflowInDesigner(session)
        : false;
      if (!appliedWorkflow) {
        await refreshBase();
      }
    } catch (agentError) {
      setAgentHistoryError(agentError instanceof Error ? agentError.message : 'Failed to run agent action');
    } finally {
      setAgentHistoryBusy(false);
    }
  };

  const renderAgentRunCard = (run: StudioAgentRun, scope: 'dialog' | 'history'): ReactNode => {
    if (!shouldShowAgentRunProgress(run)) {
      return null;
    }
    return (
      <div className={styles.agentRunBubble}>
        <div className={styles.agentRunHeader}>
          <strong>{formatAgentRunAction(run.actionId)}</strong>
          <span>{run.status} · {Math.round(run.progress)}%</span>
        </div>
        <div className={styles.agentRunProgressTrack}>
          <div className={styles.agentRunProgressFill} style={{ width: `${Math.max(0, Math.min(run.progress, 100))}%` }} />
        </div>
        <div className={styles.agentRunSteps}>
          {run.steps.map((step) => (
            <span key={step.stepId} className={clsx(styles.agentRunStep, styles[`agentRunStep_${step.status}`])}>
              {step.title}
            </span>
          ))}
        </div>
        {run.error ? <div className={styles.agentRunError}>{run.error}</div> : null}
        {run.status === 'queued' || run.status === 'running' ? (
          <button
            type="button"
            className={clsx(styles.secondaryButton, styles.agentRunCornerButton)}
            onClick={() => void handleCancelAgentRun(run)}
            aria-label="Cancel run"
            title="Cancel run"
          >
            ×
          </button>
        ) : null}
        {run.status === 'failed' ? (
          <button
            type="button"
            className={clsx(styles.secondaryButton, styles.agentRunCornerButton)}
            onClick={() => void handleRetryAgentRun(run, scope)}
            disabled={scope === 'dialog' ? agentBusy : agentHistoryBusy}
            aria-label="Retry run"
            title="Retry run"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
              <path d="M20 11a8 8 0 1 0-2.3 5.6" />
              <path d="M20 4v7h-7" />
            </svg>
          </button>
        ) : null}
      </div>
    );
  };

  const handleAgentHistoryScroll = (event: UIEvent<HTMLDivElement>) => {
    const target = event.currentTarget;
    if (target.scrollTop + target.clientHeight >= target.scrollHeight - 24) {
      setVisibleAgentHistoryCount((current) => Math.min(current + 10, agentSessions.length));
    }
  };

  const openAgentHistoryDeleteConfirm = (session: StudioAgentSession) => {
    setAgentHistoryError(null);
    setAgentHistoryDeleteConfirm({ sessionId: session.sessionId, title: session.title || session.sessionId });
  };

  const handleDeleteAgentHistorySession = async () => {
    if (!agentHistoryDeleteConfirm) {
      return;
    }
    const { sessionId } = agentHistoryDeleteConfirm;
    setDeletingAgentHistorySessionId(sessionId);
    setAgentHistoryError(null);
    try {
      await deleteAgentSession(sessionId);
      loadedAgentSessionIdsRef.current.delete(sessionId);
      const remainingSessions = agentSessions.filter((item) => item.sessionId !== sessionId);
      setAgentSessions((current) => {
        return current.filter((item) => item.sessionId !== sessionId);
      });
      setSelectedAgentHistorySessionId((previous) => (previous === sessionId ? remainingSessions[0]?.sessionId ?? null : previous));
      setAgentSession((current) => (current?.sessionId === sessionId ? null : current));
      setAgentHistoryDeleteConfirm(null);
      setAgentHistoryPrompt('');
      setIsAgentHistoryArtifactsOpen(false);
    } catch (deleteError) {
      setAgentHistoryError(deleteError instanceof Error ? deleteError.message : 'Failed to delete agent session');
    } finally {
      setDeletingAgentHistorySessionId(null);
    }
  };

  const handleAddEdge = () => {
    if (!edgeDraft.fromNodeId || !edgeDraft.toNodeId || !edgeDraft.toInputKey.trim()) {
      return;
    }
    void applyDesignerPatch({
      operation: 'add_edge',
      fromNodeId: edgeDraft.fromNodeId,
      toNodeId: edgeDraft.toNodeId,
      toInputKey: edgeDraft.toInputKey.trim(),
      fromPath: edgeDraft.fromPath.trim() || DEFAULT_EDGE_PATH
    }).then((response) => {
      if (!response) {
        return;
      }
      setEdgeDraft({
        fromNodeId: '',
        toNodeId: '',
        toInputKey: '',
        fromPath: DEFAULT_EDGE_PATH
      });
      setIsEdgeAddModalOpen(false);
    });
  };

  const handleDeleteEdge = (index: number) => {
    void applyDesignerPatch({
      operation: 'delete_edge',
      edgeIndex: index
    });
  };

  const renderConfigValueControl = (path: ConfigPathSegment[], value: unknown, editing: boolean): ReactNode => {
    const baseOptions = getConfigValueOptions(selectedEditorNodeDefinition, path, value);
    const leafKey = String(path[path.length - 1] ?? '');
    const dslOptions =
      selectedEditorNode?.type === 'decision.signal_rule_engine' && leafKey === 'operator'
        ? signalRuleEngineOperators?.items.map((item) => item.operator) ?? signalRuleEngineSchema?.operators ?? []
        : selectedEditorNode?.type === 'decision.signal_rule_engine' && leafKey === 'ref'
          ? signalRuleAvailableFeatures
          : [];
    const options = uniqueOptionValues(normalizeOptionValues([...baseOptions, ...dslOptions, value]));
    const isTimeframeField = leafKey === 'timeframe';
    // Timeframes are a protocol enum. Do not add an arbitrary existing value to
    // the choices: editing must select one of the supported subscription periods.
    const controlOptions = isTimeframeField ? TIMEFRAME_OPTIONS : options;
    // Symbols are free-form market identifiers; a registry/default value must not turn
    // their inline editor into a closed select control.
    // Lookback is a free-form duration (for example, 30d or 180d), not a
    // protocol enum. Keep it editable even when a registry supplies examples.
    const hasOptions = leafKey !== 'symbol' && leafKey !== 'historyLookback' && controlOptions.length > 0;
    const isSignalRuleFeatureRef = selectedEditorNode?.type === 'decision.signal_rule_engine' && leafKey === 'ref';
    const editValue = configEditorDraft?.value ?? '';
    const datalistId = `config-value-options-${path.join('-')}`;
    const commitSelectValue = (nextValue: string) => {
      void applySelectedNodeConfigPatch({ operation: 'set', path, value: nextValue }).then((ok) => {
        if (ok) {
          setConfigEditorDraft(null);
        }
      });
    };
    if (editing) {
      if (hasOptions) {
        if (controlOptions.length > 8 && !isSignalRuleFeatureRef && !isTimeframeField) {
          return (
            <>
              <input
                className={styles.configValueInput}
                value={editValue}
                list={datalistId}
                autoFocus
                onChange={(event) => setConfigEditorDraft({ path, value: event.target.value })}
                onBlur={commitConfigEditorDraft}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    event.preventDefault();
                    commitConfigEditorDraft();
                  }
                  if (event.key === 'Escape') {
                    setConfigEditorDraft(null);
                  }
                }}
              />
              <datalist id={datalistId}>
                {controlOptions.map((option) => (
                  <option key={optionToInputValue(option)} value={optionToInputValue(option)} />
                ))}
              </datalist>
            </>
          );
        }
        return (
          <select
            className={styles.configValueInput}
            value={editValue}
            autoFocus
            onChange={(event) => commitSelectValue(event.target.value)}
            onBlur={() => setConfigEditorDraft(null)}
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                setConfigEditorDraft(null);
              }
            }}
          >
            {controlOptions.map((option) => (
              <option key={optionToInputValue(option)} value={optionToInputValue(option)}>
                {optionToInputValue(option)}
              </option>
            ))}
          </select>
        );
      }
      return (
        <input
          className={styles.configValueInput}
          value={editValue}
          autoFocus
          onChange={(event) => setConfigEditorDraft({ path, value: event.target.value })}
          onBlur={commitConfigEditorDraft}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              commitConfigEditorDraft();
            }
            if (event.key === 'Escape') {
              setConfigEditorDraft(null);
            }
          }}
        />
      );
    }
    return (
      <button
        type="button"
        className={clsx(styles.configValueButton, hasOptions && styles.configValueButtonConstrained)}
        onDoubleClick={() => setConfigEditorDraft({ path, value: stringifyConfigScalar(value) })}
        title={hasOptions ? 'Double-click to select a value' : 'Double-click to edit'}
      >
        {stringifyConfigScalar(value) || 'empty'}
      </button>
    );
  };

  const renderConfigRows = (
    value: unknown,
    path: ConfigPathSegment[] = [],
    depth = 0,
    label = 'config'
  ): ReactNode[] => {
    const rows: ReactNode[] = [];
    const isContainer = value !== null && typeof value === 'object';
    const isArray = Array.isArray(value);
    const entries = isArray
      ? (value as unknown[]).map((item, index) => [index, item] as const)
      : isContainer
        ? Object.entries(value as Record<string, unknown>).filter(([key]) => key !== 'nodeId')
        : [];
    const pathKey = path.length ? path.join('.') : 'root';
    const editing = configEditorDraft && configEditorDraft.path.join('.') === path.join('.');
    const canDelete = path.length > 0 && (!isContainer || entries.length === 0);

    if (path.length) {
      rows.push(
        <div
          key={pathKey}
          className={clsx(
            styles.configRow,
            isContainer && styles.configContainerRow,
            runtimeConfigErrorPaths.has(pathKey) && styles.configRowInvalid,
            signalRuleEngineValidation?.issues.some((issue) => issue.path === `config.${pathKey}`) && styles.configRowInvalid
          )}
          style={{ '--config-depth': depth } as CSSProperties}
        >
          <span className={styles.configKey}>{label}</span>
          <span className={styles.configValue}>
            {isContainer ? (
              <span>{isArray ? `Array (${entries.length})` : `Object (${entries.length})`}</span>
            ) : (
              renderConfigValueControl(path, value, Boolean(editing))
            )}
          </span>
          <span className={styles.configActions}>
            {isContainer ? (
              <button
                type="button"
                className={styles.configAddButton}
                onClick={() => setConfigAddDraft({ parentPath: path, key: '', value: '' })}
                aria-label={`Add config under ${label}`}
                title="Add property"
              >
                +
              </button>
            ) : null}
            {canDelete ? (
              <button
                type="button"
                className={styles.configDeleteButton}
                onClick={() => deleteSelectedNodeConfigAtPath(path)}
                aria-label={`Delete config ${label}`}
                title="Delete property"
              >
                x
              </button>
            ) : null}
          </span>
        </div>
      );
    }

    if (!path.length) {
      rows.push(
        <div key="config-root" className={clsx(styles.configRow, styles.configContainerRow)}>
          <span className={styles.configKey}>config</span>
          <span className={styles.configValue}>Object ({entries.length})</span>
          <span className={styles.configActions}>
            <button
              type="button"
              className={styles.configAddButton}
              onClick={() => setConfigAddDraft({ parentPath: [], key: '', value: '' })}
              aria-label="Add config property"
              title="Add property"
            >
              +
            </button>
          </span>
        </div>
      );
    }

    entries.forEach(([entryKey, entryValue]) => {
      rows.push(...renderConfigRows(entryValue, [...path, entryKey], path.length ? depth + 1 : depth + 1, String(entryKey)));
    });

    if (path.length && isContainer && entries.length === 0) {
      rows.push(
        <div
          key={`${pathKey}-empty`}
          className={clsx(styles.configRow, styles.configEmptyRow)}
          style={{ '--config-depth': depth + 1 } as CSSProperties}
        >
          <span className={styles.configKey}>empty</span>
          <span className={styles.configValue}>No properties</span>
        </div>
      );
    }
    return rows;
  };

  const renderSignalRuleEngineValidationPanel = (): ReactNode => {
    if (!selectedEditorNode || selectedEditorNode.type !== 'decision.signal_rule_engine') {
      return null;
    }
    const operators = signalRuleEngineOperators?.items.map((item) => item.operator) ?? signalRuleEngineSchema?.operators ?? [];
    const issues = signalRuleEngineValidation?.issues ?? [];
    return (
      <div className={styles.edgeEditor}>
        <div className={styles.edgeHeader}>
          <div>
            <div className={styles.sectionEyebrow}>Signal Rule DSL</div>
            <strong>{signalRuleEngineSchema?.version ?? 'signal_rule_engine.dsl.v1'}</strong>
          </div>
          <button
            type="button"
            className={styles.secondaryButton}
            onClick={() => void handleValidateSignalRuleEngineConfig()}
            disabled={validatingSignalRuleEngine}
          >
            {validatingSignalRuleEngine ? 'Validating...' : 'Validate'}
          </button>
        </div>
        <div className={styles.configBlockList}>
          <span>Operators: {operators.length ? operators.join(', ') : 'loading'}</span>
          <span>Available features: {signalRuleAvailableFeatures.slice(0, 18).join(', ')}</span>
          {signalRuleAvailableFeatures.length > 18 ? <span>+{signalRuleAvailableFeatures.length - 18} more features</span> : null}
          {signalRuleEngineValidation ? (
            <span>
              {signalRuleEngineValidation.ok
                ? `Valid DSL: ${signalRuleEngineValidation.entryRuleCount} entry rule(s), ${signalRuleEngineValidation.exitRuleCount} exit rule(s).`
                : `Invalid DSL: ${issues.length} issue(s).`}
            </span>
          ) : null}
          {signalRuleEngineValidationError ? <span>{signalRuleEngineValidationError}</span> : null}
        </div>
        {issues.length ? (
          <div className={styles.edgeList}>
            {issues.map((issue, index) => (
              <div key={`${issue.path}-${issue.code ?? index}`} className={styles.edgeItem}>
                <div>
                  <strong>{issue.code ?? issue.severity}</strong>
                  <span>{issue.path}</span>
                  {issue.ruleId ? <span>Rule: {issue.ruleId}</span> : null}
                  <span>{issue.message}</span>
                  <span>Fix: {signalRuleIssueFixHint(issue)}</span>
                </div>
              </div>
            ))}
          </div>
        ) : null}
      </div>
    );
  };

  const renderFlowLabel = (node: ReactFlowNode<FlowNodeData>) => (
    <div className={styles.flowNodeLabel}>
      <div className={styles.flowNodeHeader}>
        <strong>{node.data.title}</strong>
        <button
          type="button"
          className={styles.flowNodeDelete}
          onClick={(event) => {
            event.preventDefault();
            event.stopPropagation();
            deleteWorkflowNode(node.id);
          }}
        >
          X
        </button>
      </div>
      <span className={styles.flowNodeType}>{node.data.nodeType}</span>
      {node.data.summary.slice(0, 2).map((item) => (
        <span key={item} className={styles.flowNodeMeta}>
          {item}
        </span>
      ))}
      <span className={styles.flowNodeStatus}>{node.data.statusLabel}</span>
    </div>
  );

  const runtimeSpecCards = specSummary?.runtimeSpecs;
  const unavailableRuntimeSummary = ['Not loaded'];
  const runtimeConfigCards: Array<{ kind: SpecEditorKind; title: string; eyebrow: string; summary: string[] }> = [
    {
      kind: 'risk',
      title: 'Risk Policy',
      eyebrow: 'Runtime Rules',
      summary: runtimeSpecCards?.risk.summary ?? unavailableRuntimeSummary
    },
    {
      kind: 'ee',
      title: 'Exit Engine',
      eyebrow: 'Runtime Rules',
      summary: runtimeSpecCards?.ee.summary ?? unavailableRuntimeSummary
    },
    {
      kind: 'order',
      title: 'Order Spec',
      eyebrow: 'Config Block',
      summary: runtimeSpecCards?.order.summary ?? unavailableRuntimeSummary
    },
    {
      kind: 'simulation',
      title: 'Simulation',
      eyebrow: 'Config Block',
      summary: runtimeSpecCards?.simulation.summary ?? unavailableRuntimeSummary
    }
  ];

  const orderEntryDraft = asRecord(specEditorDraft.entry);
  const orderExitDraft = asRecord(specEditorDraft.exit);
  const orderDefaultsDraft = asRecord(specEditorDraft.defaults);
  const orderRiskGuardsDraft = asRecord(specEditorDraft.riskGuards);
  const orderCapabilitiesDraft = asRecord(specEditorDraft.capabilities);
  const orderExitProtectionDraft = asRecord(specEditorDraft.exitProtection);
  const orderExitProtectionTriggerDraft = asRecord(orderExitProtectionDraft.trigger);
  const orderExitProtectionExecutionDraft = asRecord(orderExitProtectionDraft.execution);
  const orderExitProtectionRetryDraft = asRecord(orderExitProtectionExecutionDraft.retry);
  const orderExitProtectionFallbackDraft = asRecord(orderExitProtectionExecutionDraft.marketFallback);
  const workflowRuntimeSpecsDraft = asRecord(workflowDraft?.runtimeSpecs);
  const workflowTradePlanDraft = asRecord(workflowDraft?.tradePlan);
  const workflowUiLayoutDraft = asRecord(workflowDraft?.uiLayout);
  const workflowReferencePrice = firstFiniteNumber(
    workflowTradePlanDraft.price,
    workflowTradePlanDraft.entryPrice,
    workflowTradePlanDraft.lastPrice,
    workflowTradePlanDraft.markPrice,
    workflowRuntimeSpecsDraft.marketPrice,
    workflowRuntimeSpecsDraft.lastPrice,
    workflowRuntimeSpecsDraft.markPrice,
    workflowUiLayoutDraft.lastPrice
  );
  const workflowSuggestedOrderTick = inferSuggestedPriceTickSize(
    workflowDraft?.executionProfile?.symbol,
    workflowDraft?.universeSpec?.instrumentType,
    workflowReferencePrice,
    undefined
  );
  const suggestedOrderTick = inferSuggestedPriceTickSize(
    workflowDraft?.executionProfile?.symbol,
    workflowDraft?.universeSpec?.instrumentType,
    workflowReferencePrice,
    orderExitProtectionDraft.tickSize
  );
  const orderTickStep = formatDecimalNumber(Math.min(Math.max(suggestedOrderTick.tickSize, 0.000001), 1));
  const orderTickHint = `Price tick size ${formatDecimalNumber(suggestedOrderTick.tickSize)} (${suggestedOrderTick.source}); decimal tick counts are allowed.`;
  const applyWorkflowTickSizeToOrderSpec = (spec: Record<string, unknown>): Record<string, unknown> =>
    mergeOrderSpecDefaults({
      ...spec,
      exitProtection: {
        ...asRecord(spec.exitProtection),
        tickSize: workflowSuggestedOrderTick.tickSize
      }
    });
  const applyWorkflowTickSizeToSimulationSpec = (spec: Record<string, unknown>): Record<string, unknown> => {
    const normalized = normalizeSimulationSpec(spec);
    const profiles = Array.isArray(normalized.profiles) ? (normalized.profiles as Array<Record<string, unknown>>) : [];
    return normalizeSimulationSpec({
      ...normalized,
      profiles: profiles.map((profile) => ({
        ...profile,
        executionModel: {
          ...asRecord(profile.executionModel),
          tickSize: workflowSuggestedOrderTick.tickSize
        }
      }))
    });
  };
  const simulationProfilesDraft = Array.isArray(specEditorDraft.profiles) ? (specEditorDraft.profiles as Array<Record<string, unknown>>) : [];
  const simulationProfileDraft = asRecord(simulationProfilesDraft[0]);
  const simulationDataSourceDraft = asRecord(simulationProfileDraft.dataSource);
  const simulationExecutionDraft = asRecord(simulationProfileDraft.executionModel);
  const simulationRiskModelDraft = asRecord(simulationProfileDraft.riskModel);
  const simulationExitModelDraft = asRecord(simulationProfileDraft.exitModel);
  const simulationOrderModelDraft = asRecord(simulationProfileDraft.orderModel);
  const specEditorRuntimeTimeframe =
    String(asRecord(asRecord(specEditorDraft.strategyEESpec).runtime).timeframe ?? workflowDraft?.executionProfile?.timeframe ?? '5m').trim() || '5m';

  const visibleRuleParamEntries = (ruleId: string, params: Record<string, unknown>): Array<[string, unknown]> => {
    if (!isHardStopRuleId(ruleId)) {
      return Object.entries(params);
    }
    const mode = String(params.mode ?? (ruleId === 'hard_stop.atr_multiple' ? 'atr_multiple' : ruleId === 'hard_stop.percent' ? 'percent' : 'fixed_points'));
    const normalizedParams: Record<string, unknown> = {
      ...params,
      mode,
      unit: mode === 'atr_multiple' ? 'atr' : mode === 'percent' ? 'percent' : (params.unit ?? 'points'),
      ...(mode === 'atr_multiple' ? { atrPeriod: params.atrPeriod ?? 14, timeframe: params.timeframe ?? specEditorRuntimeTimeframe } : {})
    };
    const keys =
      mode === 'atr_multiple'
        ? ['mode', 'value', 'unit', 'atrPeriod', 'timeframe', 'orderType', 'triggerMode', 'orderLink']
        : ['mode', 'value', 'unit', 'orderType', 'triggerMode', 'orderLink'];
    return keys.map((key) => [key, normalizedParams[key]]);
  };

  const buildHardStopParamPatch = (currentParams: Record<string, unknown>, paramKey: string, value: unknown): Record<string, unknown> => {
    if (paramKey !== 'mode') {
      return { [paramKey]: value };
    }
    const mode = String(value);
    if (mode === 'atr_multiple') {
      return {
        mode,
        unit: 'atr',
        value: Number(currentParams.value || 2),
        atrPeriod: Number(currentParams.atrPeriod || 14),
        timeframe: String(currentParams.timeframe ?? specEditorRuntimeTimeframe)
      };
    }
    if (mode === 'percent') {
      return {
        mode,
        unit: 'percent',
        value: Number(currentParams.value || 0.005),
        atrPeriod: undefined,
        timeframe: undefined
      };
    }
    return {
      mode: 'fixed_points',
      unit: currentParams.unit === 'percent' ? 'percent' : 'points',
      value: Number(currentParams.value || 10),
      atrPeriod: undefined,
      timeframe: undefined
    };
  };

  const renderRuleParamField = (
    paramKey: string,
    paramValue: unknown,
    onChange: (value: unknown) => void,
    ruleId?: string,
    params?: Record<string, unknown>
  ): ReactNode => {
    const label = humanizeTemplateKey(paramKey);
    const detail = getEeRuleParamDetail(ruleId, paramKey);
    if (typeof paramValue === 'boolean') {
      return (
        <label key={paramKey} className={styles.ruleParamToggle}>
          <input type="checkbox" checked={Boolean(paramValue)} onChange={(event) => onChange(event.target.checked)} />
          <TemplateInfoWrap label={label} detail={detail}>
            <span>{label}</span>
          </TemplateInfoWrap>
        </label>
      );
    }
    const options = parameterOptionsFor(paramKey, ruleId, params);
    if (options) {
      const currentValue = String(paramValue ?? options[0] ?? '');
      const normalizedOptions = options.includes(currentValue) || !currentValue ? options : [currentValue, ...options];
      return (
        <label key={paramKey} className={styles.ruleParamField}>
          <TemplateInfoWrap label={label} detail={detail}>
            <span>{label}</span>
          </TemplateInfoWrap>
          <select className={styles.formInput} value={currentValue} onChange={(event) => onChange(event.target.value)}>
            {normalizedOptions.map((option) => (
              <option key={option} value={option}>
                {humanizeTemplateKey(option)}
              </option>
            ))}
          </select>
        </label>
      );
    }
    if (Array.isArray(paramValue) || (paramValue !== null && typeof paramValue === 'object')) {
      return (
        <label key={paramKey} className={styles.ruleParamField}>
          <TemplateInfoWrap label={label} detail={detail}>
            <span>{label}</span>
          </TemplateInfoWrap>
          <textarea
            className={styles.formInput}
            rows={4}
            value={JSON.stringify(paramValue, null, 2)}
            onChange={(event) => {
              try {
                onChange(JSON.parse(event.target.value));
              } catch {
                // Keep the last valid structured value until the user finishes typing valid JSON.
              }
            }}
          />
        </label>
      );
    }
    return (
      <label key={paramKey} className={styles.ruleParamField}>
        <TemplateInfoWrap label={label} detail={detail}>
          <span>{label}</span>
        </TemplateInfoWrap>
        <input
          className={styles.formInput}
          type={typeof paramValue === 'number' ? 'number' : 'text'}
          value={String(paramValue ?? '')}
          onChange={(event) => onChange(typeof paramValue === 'number' ? Number(event.target.value || 0) : event.target.value)}
        />
      </label>
    );
  };

  const reportEvaluation = workflowEvaluationReport?.evaluation ?? null;
  const reportDiff = workflowEvaluationReport?.diff ?? null;
  const reportRuntime = asPlainRecord(reportEvaluation?.currentRuntime);
  const reportChangedPaths = stringListValue(reportDiff?.changedPaths);
  const reportSummary = stringValue(reportEvaluation?.summary);
  const reportDescriptionNote = stringValue(reportEvaluation?.descriptionNote);

  const agentDialogModal =
    agentDialogMode === null ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={agentDialogDismiss.handleBackdropClick}>
        <div className={clsx(styles.modalCard, styles.agentModalCard)} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Agent Dialog</div>
              <h3 className={styles.sectionTitle}>{agentDialogTitle}</h3>
            </div>
            <button
              type="button"
              className={clsx(styles.linkButton, styles.agentDialogCloseButton)}
              onClick={closeAgentDialog}
              aria-label="Close agent dialog"
              title="Close"
            >
              ×
            </button>
          </div>
          <div className={styles.agentDialogLayout}>
            <div className={styles.agentDialogMain}>
              <div className={styles.agentConversationCard}>
                <div ref={agentMessagesRef} className={styles.agentMessageList}>
                  {agentSession ? (
                    <>
                      {agentSession.messages.filter((message) => !isDefaultAgentWelcomeMessage(message)).map((message) => {
                        const isExpanded = expandedAgentMessageIds.has(message.messageId);
                        const isCollapsible = isAgentMessageCollapsible(message.content);
                        return (
                        <Fragment key={message.messageId}>
                          <div
                            className={clsx(
                              styles.agentMessageRow,
                              message.role === 'user' ? styles.agentMessageRowUser : styles.agentMessageRowAssistant
                            )}
                          >
                            <div className={clsx(styles.agentMessageBubble, isCollapsible && styles.agentMessageBubbleCollapsible)}>
                              <div className={styles.agentMessageMeta}>
                                <strong>{message.role === 'user' ? 'user' : 'agent'}</strong>
                                <span>{formatTime(message.createdAt)}</span>
                              </div>
                              <div
                                className={clsx(
                                  styles.agentMessageContent,
                                  isExpanded || !isCollapsible
                                    ? styles.agentMessageContentExpanded
                                    : styles.agentMessageContentCollapsed
                                )}
                              >
                                {message.content}
                              </div>
                              {isCollapsible ? (
                                <button
                                  type="button"
                                  className={styles.agentMessageToggleButton}
                                  onClick={() => toggleAgentMessageExpanded(message.messageId)}
                                  aria-expanded={isExpanded}
                                  aria-label={isExpanded ? 'Collapse message' : 'Expand message'}
                                  title={isExpanded ? 'Collapse message' : 'Expand message'}
                                >
                                  ^
                                </button>
                              ) : null}
                              {message.attachments?.length ? (
                                <div className={styles.agentMessageAttachmentList}>
                                  {message.attachments.map((attachment) => (
                                    <span key={attachment.name} className={styles.agentMessageAttachment}>
                                      {attachment.name}
                                    </span>
                                  ))}
                                </div>
                              ) : null}
                              {getAgentMessageActions(message).length ? (
                                <div className={styles.cardActions}>
                                  {getAgentMessageActions(message).map((action) => (
                                    <button
                                      key={`${action.actionId}-${action.command}`}
                                      type="button"
                                      className={action.variant === 'primary' ? styles.primaryButton : styles.secondaryButton}
                                      onClick={() => void handleRunAgentAction(action)}
                                      disabled={agentBusy}
                                    >
                                      {getAgentActionLabel(agentSession, action)} <CreditCostMark estimateKey="workflow_ai_generate" estimates={studioCloudConfig?.creditEstimates} />
                                    </button>
                                  ))}
                                </div>
                              ) : null}
                            </div>
                          </div>
                          {(agentRunMessageGroups.byMessageId.get(message.messageId) ?? []).map((run) => (
                            <div key={run.runId} className={clsx(styles.agentMessageRow, styles.agentMessageRowAssistant)}>
                              <div className={styles.agentMessageBubble}>
                                {renderAgentRunCard(run, 'dialog')}
                              </div>
                            </div>
                          ))}
                        </Fragment>
                        );
                      })}
                      {agentRunMessageGroups.unanchored.map((run) => (
                        <div key={run.runId} className={clsx(styles.agentMessageRow, styles.agentMessageRowAssistant)}>
                          <div className={styles.agentMessageBubble}>
                            {renderAgentRunCard(run, 'dialog')}
                          </div>
                        </div>
                      ))}
                    </>
                  ) : null}
                </div>
                <div ref={agentComposerRef} className={styles.agentComposer}>
                  {agentDialogError ? <div className={styles.errorBanner}>{agentDialogError}</div> : null}
                  <div className={styles.agentComposerInputBar}>
                    <div className={styles.agentPromptBox}>
                      <input
                        ref={agentAttachmentInputRef}
                        className={styles.agentAttachmentInput}
                        type="file"
                        multiple
                        onChange={(event) => void handleAgentAttachmentSelect(event)}
                      />
                      {agentAttachments.length ? (
                        <div className={styles.agentAttachmentList} aria-label="Agent attachments">
                          {agentAttachments.map((attachment) => (
                            <div key={attachment.id} className={styles.agentAttachmentCard}>
                              <div className={styles.agentAttachmentIcon} aria-hidden="true" />
                              <div className={styles.agentAttachmentText}>
                                <strong>{attachment.name}</strong>
                                <span>{attachment.mimeType || 'Document'}</span>
                              </div>
                              <button
                                type="button"
                                className={styles.agentAttachmentRemove}
                                onClick={() => removeAgentAttachment(attachment.id)}
                                aria-label={`Remove ${attachment.name}`}
                                title="Remove attachment"
                                disabled={agentBusy}
                              >
                                ×
                              </button>
                            </div>
                          ))}
                        </div>
                      ) : null}
                      <div className={styles.agentPromptInputRow}>
                        <button
                          type="button"
                          className={styles.agentAttachmentAdd}
                          onClick={() => agentAttachmentInputRef.current?.click()}
                          aria-label="Add attachment"
                          title="Add attachment"
                          disabled={agentBusy}
                        >
                          +
                        </button>
                        <textarea
                          ref={agentPromptRef}
                          className={styles.agentPromptInput}
                          value={agentPrompt}
                          onChange={(event) => setAgentPrompt(event.target.value)}
                          placeholder={
                            agentDialogMode === 'modify-workflow'
                              ? 'Describe how the current workflow should be changed.'
                              : agentDialogMode === 'research-workflow'
                                ? 'Generate or update the one-to-one workflow for this research idea.'
                                : 'Describe a new SPEC V2 workflow to generate.'
                          }
                          spellCheck={false}
                        />
                      </div>
                    </div>
                    <div className={clsx(styles.cardActions, styles.agentComposerActions)}>
                      <button
                        type="button"
                        className={clsx(styles.primaryButton, styles.agentSendButton)}
                        onClick={() => void (agentSession ? handleSendAgentFollowup() : handleRunAgent(agentDialogMode))}
                        disabled={agentBusy}
                      >
                        {agentBusy ? 'Running...' : 'Send'} <CreditCostMark estimateKey="workflow_ai_generate" estimates={studioCloudConfig?.creditEstimates} />
                      </button>
                      <button
                        type="button"
                        className={clsx(styles.secondaryButton, styles.agentHelpButton)}
                        onClick={() => void handleSendAgentHelp()}
                        disabled={agentBusy}
                        aria-label="Show agent help"
                        title="Show agent help"
                      >
                        ?
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    );

  const workflowEvaluationReportModal =
    workflowEvaluationReport === null || reportEvaluation === null ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={workflowEvaluationReportDismiss.handleBackdropClick}>
        <div className={clsx(styles.modalCard, styles.evaluationReportModalCard)} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Workflow Evaluation</div>
              <h3 className={styles.sectionTitle}>Evaluation Report</h3>
            </div>
            <button type="button" className={styles.linkButton} onClick={() => setWorkflowEvaluationReport(null)}>
              Close
            </button>
          </div>
          <div className={styles.evaluationReportHero}>
            <div>
              <span>Conclusion</span>
              <strong>{reportSummary || 'Workflow evaluation completed.'}</strong>
            </div>
          </div>
          <div className={styles.evaluationReportGrid}>
            <section className={styles.evaluationReportSection}>
              <h4>Risk Recommendation</h4>
              <p>{stringValue(reportEvaluation.recommendedRiskType) || '-'}</p>
            </section>
            <section className={styles.evaluationReportSection}>
              <h4>Exit Recommendation</h4>
              <p>{stringValue(reportEvaluation.suggestedExitRule) || '-'}</p>
            </section>
          </div>
          <div className={styles.evaluationReportGrid}>
            <section className={styles.evaluationReportSection}>
              <h4>Order Recommendation</h4>
              <ul>
                {stringListValue(reportEvaluation.recommendedOrderRules).map((item) => <li key={item}>{item}</li>)}
                {!stringListValue(reportEvaluation.recommendedOrderRules).length ? <li>No explicit Order Spec recommendation was returned.</li> : null}
              </ul>
            </section>
            <section className={styles.evaluationReportSection}>
              <h4>Simulation Recommendation</h4>
              <ul>
                {stringListValue(reportEvaluation.recommendedSimulationRules).map((item) => <li key={item}>{item}</li>)}
                {!stringListValue(reportEvaluation.recommendedSimulationRules).length ? <li>No explicit Simulation Spec recommendation was returned.</li> : null}
              </ul>
            </section>
          </div>
          <div className={styles.evaluationReportGrid}>
            <section className={styles.evaluationReportSection}>
              <h4>Workflow Weaknesses</h4>
              <ul>
                {stringListValue(reportEvaluation.weaknesses).map((item) => <li key={item}>{item}</li>)}
              </ul>
            </section>
            <section className={styles.evaluationReportSection}>
              <h4>Recommended Actions</h4>
              <div className={styles.evaluationActionGroups}>
                {[
                  ['Risk', stringListValue(reportEvaluation.recommendedRiskRules)],
                  ['Exit', stringListValue(reportEvaluation.recommendedExitRules)],
                  ['Order', stringListValue(reportEvaluation.recommendedOrderRules)],
                  ['Simulation', stringListValue(reportEvaluation.recommendedSimulationRules)]
                ].map(([label, items]) => (
                  <div key={label as string}>
                    <strong>{label as string}</strong>
                    <ul>
                      {(items as string[]).map((item) => <li key={item}>{item}</li>)}
                      {!(items as string[]).length ? <li>No explicit recommendation returned.</li> : null}
                    </ul>
                  </div>
                ))}
              </div>
            </section>
          </div>
          <section className={styles.evaluationReportSection}>
            <h4>Planned Description Revision</h4>
            <p>{reportDescriptionNote || '-'}</p>
          </section>
          <div className={styles.evaluationReportGrid}>
            <section className={styles.evaluationReportSection}>
              <h4>Diff Against Current Version</h4>
              <div className={styles.dataList}>
                <div className={styles.dataRow}><span>Changed</span><strong>{String(Boolean(reportDiff?.changed))}</strong></div>
                <div className={styles.dataRow}><span>Changed paths</span><strong>{String(reportDiff?.changedPathCount ?? reportChangedPaths.length)}</strong></div>
                <div className={styles.dataRow}><span>Summary</span><strong>{stringValue(reportDiff?.summary) || '-'}</strong></div>
              </div>
              {reportChangedPaths.length ? (
                <ul>
                  {reportChangedPaths.slice(0, 20).map((item) => <li key={item}>{item}</li>)}
                </ul>
              ) : null}
            </section>
            <section className={styles.evaluationReportSection}>
              <h4>Manual Review Risks</h4>
              <ul>
                {stringListValue(reportEvaluation.reviewRisks).map((item) => <li key={item}>{item}</li>)}
              </ul>
            </section>
          </div>
          {reportRuntime ? (
            <section className={styles.evaluationReportSection}>
              <h4>Current Runtime Snapshot</h4>
              <div className={styles.dataList}>
                {Object.entries(reportRuntime).map(([key, value]) => (
                  <div key={key} className={styles.dataRow}>
                    <span>{humanizeTemplateKey(key)}</span>
                    <strong>{typeof value === 'boolean' ? String(value) : stringValue(value) || formatJson(value)}</strong>
                  </div>
                ))}
              </div>
            </section>
          ) : null}
        </div>
      </div>
    );

  const agentHistoryDeleteConfirmModal =
    agentHistoryDeleteConfirm === null ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={agentHistoryDeleteConfirmDismiss.handleBackdropClick}>
        <div className={clsx(styles.modalCard, styles.confirmModalCard)} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Delete Conversation</div>
              <h3 className={styles.sectionTitle}>Delete this history item?</h3>
            </div>
          </div>
          <p className={styles.confirmText}>
            This will delete <strong>{agentHistoryDeleteConfirm.title}</strong> from the conversation history.
          </p>
          <div className={styles.cardActions}>
            <button
              ref={agentHistoryDeleteConfirmButtonRef}
              type="button"
              className={styles.primaryButton}
              onClick={() => void handleDeleteAgentHistorySession()}
              disabled={deletingAgentHistorySessionId === agentHistoryDeleteConfirm.sessionId}
            >
              {deletingAgentHistorySessionId === agentHistoryDeleteConfirm.sessionId ? 'Deleting...' : 'Confirm Delete'}
            </button>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => setAgentHistoryDeleteConfirm(null)}
              disabled={Boolean(deletingAgentHistorySessionId)}
            >
              Cancel
            </button>
          </div>
        </div>
      </div>
    );

  const workflowSaveNotesModal =
    !isWorkflowSaveNotesModalOpen ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={workflowSaveNotesModalDismiss.handleBackdropClick}>
        <div className={clsx(styles.modalCard, styles.workflowSaveNotesModalCard)} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Save Workflow</div>
              <h3 className={styles.sectionTitle}>Release Notes</h3>
            </div>
            <button type="button" className={styles.linkButton} onClick={closeWorkflowSaveNotesModal} disabled={savingWorkflow}>
              Close
            </button>
          </div>
          <p className={styles.workflowSaveNotesHint}>Enter a short summary of what changed in this workflow version.</p>
          <textarea
            className={styles.workflowSaveNotesInput}
            value={workflowSaveChangeNote}
            onChange={(event) => setWorkflowSaveChangeNote(event.target.value)}
            placeholder="Example: Adjusted TrendTracker thresholds, refined entry filters, and updated risk defaults."
            rows={5}
            autoFocus
          />
          <div className={styles.cardActions}>
            <button type="button" className={styles.secondaryButton} onClick={closeWorkflowSaveNotesModal} disabled={savingWorkflow}>
              Cancel
            </button>
            <button type="button" className={styles.primaryButton} onClick={() => void handleConfirmWorkflowSave()} disabled={savingWorkflow || !workflowSaveChangeNote.trim()}>
              {savingWorkflow ? 'Saving...' : 'Save Workflow'}
            </button>
          </div>
        </div>
      </div>
    );

  const workflowMetadataModal =
    !isWorkflowMetadataModalOpen || !workflowMetadataDraft ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={workflowMetadataModalDismiss.handleBackdropClick}>
        <div className={styles.modalCard} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Workflow Detail</div>
              <h3 className={styles.sectionTitle}>Edit Basic Information</h3>
            </div>
            <button type="button" className={styles.linkButton} onClick={closeWorkflowMetadataModal} disabled={savingWorkflow}>
              Close
            </button>
          </div>
          <div className={styles.formGrid}>
            <input className={styles.formInput} value={workflowMetadataDraft.name ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, name: event.target.value }))} placeholder="Workflow name" />
            <input className={styles.formInput} value={workflowMetadataDraft.description ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, description: event.target.value }))} placeholder="Workflow description" />
            <input className={styles.formInput} value={workflowMetadataDraft.category ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, category: event.target.value }))} placeholder="Category" />
            <input
              className={styles.formInput}
              value={(workflowMetadataDraft.tags ?? []).join(', ')}
              onChange={(event) =>
                updateWorkflowMetadataDraft((current) => ({
                  ...current,
                  tags: event.target.value.split(',').map((item) => item.trim()).filter(Boolean)
                }))
              }
              placeholder="Tags"
            />
            <input
              className={styles.formInput}
              value={workflowMetadataDraft.executionProfile.symbol ?? ''}
              onChange={(event) =>
                updateWorkflowMetadataDraft((current) => ({
                  ...current,
                  executionProfile: { ...current.executionProfile, symbol: event.target.value },
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    symbols: event.target.value.trim() ? [event.target.value.trim().toUpperCase()] : []
                  }
                }))
              }
              placeholder="Primary symbol"
            />
            <input
              className={styles.formInput}
              value={workflowMetadataDraft.executionProfile.timeframe ?? ''}
              onChange={(event) =>
                updateWorkflowMetadataDraft((current) => ({
                  ...current,
                  executionProfile: { ...current.executionProfile, timeframe: event.target.value },
                  universeSpec: { ...(current.universeSpec ?? { symbols: [] }), primaryTimeframe: event.target.value }
                }))
              }
              placeholder="Timeframe"
            />
            <input className={styles.formInput} value={workflowMetadataDraft.executionProfile.duration ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, executionProfile: { ...current.executionProfile, duration: event.target.value } }))} placeholder="Duration" />
            <select
              className={styles.formInput}
              value={workflowMetadataDraft.workflowConfig?.runtimeMode ?? workflowMetadataDraft.executionProfile.mode ?? 'research'}
              onChange={(event) =>
                updateWorkflowMetadataDraft((current) => ({
                  ...current,
                  executionProfile: { ...current.executionProfile, mode: event.target.value as StudioWorkflowDefinition['executionProfile']['mode'] },
                  workflowConfig: {
                    ...(current.workflowConfig ?? {}),
                    runtimeMode: event.target.value as StudioWorkflowDefinition['executionProfile']['mode'],
                    liveTradingEnabled: false
                  }
                }))
              }
            >
              {RUNTIME_MODE_OPTIONS.map((item) => (
                <option key={item} value={item}>{item}</option>
              ))}
            </select>
            <input className={styles.formInput} value={workflowMetadataDraft.workflowConfig?.assetFamily ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, workflowConfig: { ...(current.workflowConfig ?? {}), assetFamily: event.target.value } }))} placeholder="Asset family" />
            <input
              className={styles.formInput}
              value={workflowMetadataDraft.workflowConfig?.timezone ?? workflowMetadataDraft.executionProfile.timezone ?? ''}
              onChange={(event) =>
                updateWorkflowMetadataDraft((current) => ({
                  ...current,
                  executionProfile: { ...current.executionProfile, timezone: event.target.value },
                  workflowConfig: { ...(current.workflowConfig ?? {}), timezone: event.target.value }
                }))
              }
              placeholder="Timezone"
            />
            <input className={styles.formInput} value={workflowMetadataDraft.workflowConfig?.positionScope ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, workflowConfig: { ...(current.workflowConfig ?? {}), positionScope: event.target.value } }))} placeholder="Position scope" />
            <input
              className={styles.formInput}
              value={(workflowMetadataDraft.universeSpec?.symbols ?? []).join(', ')}
              onChange={(event) =>
                updateWorkflowMetadataDraft((current) => ({
                  ...current,
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    symbols: event.target.value.split(',').map((item) => item.trim().toUpperCase()).filter(Boolean)
                  }
                }))
              }
              placeholder="Universe symbols"
            />
            <input className={styles.formInput} value={workflowMetadataDraft.universeSpec?.instrumentType ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, universeSpec: { ...(current.universeSpec ?? { symbols: [] }), instrumentType: event.target.value } }))} placeholder="Instrument type" />
            <input className={styles.formInput} value={workflowMetadataDraft.universeSpec?.exchange ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, universeSpec: { ...(current.universeSpec ?? { symbols: [] }), exchange: event.target.value } }))} placeholder="Exchange" />
            <input className={styles.formInput} value={workflowMetadataDraft.universeSpec?.currency ?? ''} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, universeSpec: { ...(current.universeSpec ?? { symbols: [] }), currency: event.target.value } }))} placeholder="Currency" />
            <input className={styles.formInput} value={String(workflowMetadataDraft.metadata?.notes ?? '')} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, metadata: { ...(current.metadata ?? {}), notes: event.target.value } }))} placeholder="Notes" />
            <select className={styles.formInput} value={String(workflowMetadataDraft.workflowConfig?.previewSupported ?? true)} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, workflowConfig: { ...(current.workflowConfig ?? {}), previewSupported: event.target.value === 'true' } }))}>
              <option value="true">Preview enabled</option>
              <option value="false">Preview disabled</option>
            </select>
            <select className={styles.formInput} value={String(workflowMetadataDraft.workflowConfig?.simulationSupported ?? true)} onChange={(event) => updateWorkflowMetadataDraft((current) => ({ ...current, workflowConfig: { ...(current.workflowConfig ?? {}), simulationSupported: event.target.value === 'true' } }))}>
              <option value="true">Simulation enabled</option>
              <option value="false">Simulation disabled</option>
            </select>
          </div>
          <div className={styles.cardActions}>
            <button type="button" className={styles.secondaryButton} onClick={closeWorkflowMetadataModal} disabled={savingWorkflow}>
              Cancel
            </button>
            <button type="button" className={styles.primaryButton} onClick={() => void handleSaveWorkflowMetadata()} disabled={savingWorkflow}>
              {savingWorkflow ? 'Saving...' : 'Save'}
            </button>
          </div>
        </div>
      </div>
    );

  const runtimeRulesFixModalView = runtimeRulesFixModal ? (
    <div className={styles.modalOverlay} role="presentation" onClick={runtimeRulesFixModalDismiss.handleBackdropClick}>
      <div className={styles.modalCard} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
        <div className={styles.sectionHeader}>
          <div>
            <div className={styles.sectionEyebrow}>Runtime Rules</div>
            <h3 className={styles.sectionTitle}>Choose Risk / EE Defaults</h3>
          </div>
          <button type="button" className={styles.linkButton} onClick={() => setRuntimeRulesFixModal(null)}>
            Close
          </button>
        </div>
        <div className={styles.errorBanner}>
          Risk / EE validation failed. Choose explicit defaults below, then apply and save the workflow.
        </div>
        {runtimeRulesFixModal.validation.issues.length ? (
          <div className={styles.timelineList}>
            {runtimeRulesFixModal.validation.issues.map((issue, index) => (
              <div key={`${issue.path}-${index}`} className={styles.timelineItem}>
                <strong>{issue.severity}</strong>
                <span>{issue.path}</span>
                <span>{issue.message}</span>
              </div>
            ))}
          </div>
        ) : null}
        <div className={styles.runtimeChoiceGrid}>
          <label className={styles.runtimeChoiceCard}>
            <input
              type="radio"
              name="runtime-risk-choice"
              checked={runtimeRulesRiskChoice === 'minimal_guardrails'}
              onChange={() => handleRuntimeRulesRiskChoiceChange('minimal_guardrails')}
            />
            <span>
              <strong>Minimal V2 Guardrails</strong>
              <small>Use strategy-first daily loss, order risk, position, and trade-count limits.</small>
            </span>
          </label>
          <label className={styles.runtimeChoiceCard}>
            <input
              type="radio"
              name="runtime-ee-choice"
              checked={runtimeRulesEeChoice === 'intraday_trend_atr_trailing'}
              onChange={() => handleRuntimeRulesEeChoiceChange('intraday_trend_atr_trailing')}
            />
            <span>
              <strong>Intraday Trend ATR EE</strong>
              <small>Use ATR hard stop, RR target, break-even, trailing ATR, and stale-data protection on the workflow timeframe.</small>
            </span>
          </label>
          <label className={styles.runtimeChoiceCard}>
            <input
              type="radio"
              name="runtime-ee-choice"
              checked={runtimeRulesEeChoice === 'layered_v2'}
              onChange={() => handleRuntimeRulesEeChoiceChange('layered_v2')}
            />
            <span>
              <strong>Layered V2 EE</strong>
              <small>Use hard stop, take-profit RR, and break-even rules on the workflow timeframe.</small>
            </span>
          </label>
        </div>
        <div className={styles.cardActions}>
          <button type="button" className={styles.secondaryButton} onClick={() => setRuntimeRulesFixModal(null)} disabled={savingWorkflow}>
            Cancel
          </button>
          <button type="button" className={styles.primaryButton} onClick={() => void handleApplyRuntimeRulesAndSave()} disabled={savingWorkflow}>
            {savingWorkflow ? 'Saving...' : 'Apply & Save Workflow'}
          </button>
        </div>
      </div>
    </div>
  ) : null;

  const renderServerCalculatedDistance = (value: unknown): string => {
    const distance = asRecord(value);
    const parts: string[] = [];
    const appendDistance = (rawValue: unknown, suffix: string) => {
      if (rawValue === null || rawValue === undefined || rawValue === '') return;
      const numericValue = Number(rawValue);
      if (Number.isFinite(numericValue)) parts.push(`${formatDecimalNumber(numericValue)}${suffix}`);
    };
    appendDistance(distance.points, ' points');
    appendDistance(distance.percentOfEntry, '% of entry');
    appendDistance(distance.atrMultiple, ' ATR');
    return parts.join(' · ') || 'Unavailable';
  };
  const renderEeRuleCalculation = (ruleId: string): ReactNode => {
    if (!eeCalculationPreview) return null;
    if (!eeCalculationPreview.available) {
      return <p className={styles.mutedText}>Calculation unavailable: {eeCalculationPreview.issues.join(' ')}</p>;
    }
    if (isHardStopRuleId(ruleId)) {
      const hardStop = asRecord(eeCalculationPreview.hardStop);
      return <p className={styles.mutedText}>Hard stop is {renderServerCalculatedDistance(hardStop.distance)} below/above from the entry price.</p>;
    }
    if (ruleId === 'take_profit.rr') {
      const takeProfit = asRecord(eeCalculationPreview.takeProfitRR);
      return Object.keys(takeProfit).length
        ? <p className={styles.mutedText}>TP is {renderServerCalculatedDistance(takeProfit.distance)} above/below from the entry price.</p>
        : null;
    }
    if (ruleId === 'trailing_stop.atr') {
      const trailing = asRecord(eeCalculationPreview.trailingATR);
      const activation = asRecord(trailing.activationFromEntry);
      const fromLatest = asRecord(trailing.fromLatestPrice);
      return Object.keys(trailing).length ? (
        <p className={styles.mutedText}>
          Trailing ATR activates when price is {renderServerCalculatedDistance(activation.distance)} above/below from the entry price.<br />
          Trail stop is {renderServerCalculatedDistance(fromLatest.trailingStopDistance)} below/above from the latest price.<br />
          Trail TP is {renderServerCalculatedDistance(fromLatest.trailingTakeProfitDistance)} above/below from the latest price.
        </p>
      ) : null;
    }
    return null;
  };

  const specEditorModal =
    specEditorKind === null ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={specEditorModalDismiss.handleBackdropClick}>
        <div className={styles.modalCard} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Template Editor</div>
              <h3 className={styles.sectionTitle}>
                {specEditorKind === 'risk'
                  ? 'Risk Spec'
                  : specEditorKind === 'ee'
                    ? 'Exit Engine Spec'
                    : specEditorKind === 'order'
                      ? 'Order Spec'
                      : 'Simulation Spec'}
              </h3>
            </div>
            <button type="button" className={styles.linkButton} onClick={closeSpecEditor}>
              Close
            </button>
          </div>
          {specEditorKind === 'risk' ? (
            <>
              <div className={styles.cardActions}>
                <button
                  type="button"
                  className={styles.secondaryButton}
                  onClick={() => void selectSpecTemplate('risk', 'risk_template.minimal_guardrails')}
                >
                  Minimal Guardrails
                </button>
                <TemplateInfoWrap label="Trend Guardrails" detail={getRiskTemplateDetail('risk_template.trend_guardrails')}>
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() => void selectSpecTemplate('risk', 'risk_template.trend_guardrails')}
                  >
                    Trend Guardrails
                  </button>
                </TemplateInfoWrap>
                <TemplateInfoWrap label="Position Loss Controls" detail={getRiskTemplateDetail('risk_template.position_loss_controls')}>
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() => void selectSpecTemplate('risk', 'risk_template.position_loss_controls')}
                  >
                    Position Loss Controls
                  </button>
                </TemplateInfoWrap>
              </div>
              {currentRiskRuleEditorItems.length ? (
                <div className={styles.ruleToggleGrid}>
                  {currentRiskRuleEditorItems.map((item) => {
                    const enabled = item.rule.enabled !== false;
                    const params = { ...defaultRiskRuleParams(item.normalized), ...asRecord(item.rule.params) };
                    return (
                      <div key={item.key} className={styles.ruleEditorCard}>
                        <TemplateInfoWrap label={item.ruleId} detail={getRiskTemplateDetail(item.normalized)}>
                          <label className={styles.ruleEditorToggle}>
                            <input
                              type="checkbox"
                              checked={enabled}
                              onChange={(event) => setSpecEditorDraft((current) => setRiskRuleEnabled(current, item.normalized, event.target.checked))}
                            />
                            <span>{item.ruleId}</span>
                          </label>
                        </TemplateInfoWrap>
                        {enabled && Object.keys(params).length ? (
                          <div className={styles.ruleParamGrid}>
                            {Object.entries(params).map(([paramKey, paramValue]) =>
                              renderRuleParamField(paramKey, paramValue, (value) =>
                                setSpecEditorDraft((current) => updateRiskRuleParams(current, item.group, item.normalized, { [paramKey]: value }))
                              )
                            )}
                          </div>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              ) : null}
              <div className={styles.formGrid}>
                <FieldInfoWrap label="Risk spec id" detail={getSpecFieldDetail('risk.id')}>
                  <input
                    className={styles.formInput}
                    value={String(specEditorDraft.riskSpecId ?? '')}
                    onChange={(event) => setSpecEditorDraft((current) => ({ ...current, riskSpecId: event.target.value }))}
                    placeholder="Risk spec id"
                  />
                </FieldInfoWrap>
                <FieldInfoWrap label="Risk mode" detail={getSpecFieldDetail('risk.mode')}>
                  <select
                    className={styles.formInput}
                    value={String(specEditorDraft.mode ?? 'strategy_first')}
                    onChange={(event) => setSpecEditorDraft((current) => ({ ...current, mode: event.target.value }))}
                  >
                    <option value="strategy_first">strategy_first</option>
                    <option value="legacy_first">legacy_first</option>
                  </select>
                </FieldInfoWrap>
                <FieldInfoWrap label="Max symbol position" detail={getSpecFieldDetail('risk.maxSymbolPosition')}>
                  <input
                    className={styles.formInput}
                    type="number"
                    value={String(findRiskRuleParams(specEditorDraft, 'position', 'max_symbol_position').maxSymbolPosition ?? '')}
                    onChange={(event) => setSpecEditorDraft((current) => updateRiskRuleParams(current, 'position', 'max_symbol_position', { maxSymbolPosition: Number(event.target.value || 0) }))}
                    placeholder="Max symbol position"
                  />
                </FieldInfoWrap>
                <FieldInfoWrap label="Max risk per trade" detail={getSpecFieldDetail('risk.maxRiskPerTrade')}>
                  <input
                    className={styles.formInput}
                    type="number"
                    value={String(findRiskRuleParams(specEditorDraft, 'order', 'max_risk_per_trade').maxRiskPerTrade ?? '')}
                    onChange={(event) => setSpecEditorDraft((current) => updateRiskRuleParams(current, 'order', 'max_risk_per_trade', { maxRiskPerTrade: Number(event.target.value || 0) }))}
                    placeholder="Max risk per trade"
                  />
                </FieldInfoWrap>
              </div>
            </>
          ) : null}
          {specEditorKind === 'ee' ? (
            <>
              <div className={styles.cardActions}>
                {visibleEeTemplates.map((template) => {
                  const templateId = String(template.templateId);
                  const label = templateId.replace('ee_template.', '');
                  return (
                    <TemplateInfoWrap
                      key={templateId}
                      label={label}
                      detail={getEeTemplateDetail(templateId)}
                    >
                      <button
                        type="button"
                        className={styles.secondaryButton}
                        onClick={() => void selectSpecTemplate('ee', templateId)}
                      >
                        {label}
                      </button>
                    </TemplateInfoWrap>
                  );
                })}
                <TemplateInfoWrap label="Default Layered" detail={getEeTemplateDetail('ee_template.default_layered')}>
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() => void selectSpecTemplate('ee', 'ee_template.default_layered')}
                  >
                    Default Layered
                  </button>
                </TemplateInfoWrap>
              </div>
              <div className={styles.formGrid}>
                <FieldInfoWrap label="EE spec id" detail={getSpecFieldDetail('ee.id')}>
                  <input
                    className={styles.formInput}
                    value={String(specEditorDraft.eeSpecId ?? '')}
                    onChange={(event) => setSpecEditorDraft((current) => ({ ...current, eeSpecId: event.target.value }))}
                    placeholder="EE spec id"
                  />
                </FieldInfoWrap>
                <FieldInfoWrap label="EE scope" detail={getSpecFieldDetail('ee.scope')}>
                  <select
                    className={styles.formInput}
                    value={String(asRecord(specEditorDraft.strategyEESpec).scope ?? 'strategy_position')}
                    onChange={(event) =>
                      setSpecEditorDraft((current) => ({
                        ...current,
                        strategyEESpec: { ...asRecord(current.strategyEESpec), scope: event.target.value }
                      }))
                    }
                  >
                    <option value="strategy_position">Strategy position</option>
                    <option value="strategy">Strategy</option>
                    <option value="asset">Asset</option>
                  </select>
                </FieldInfoWrap>
                <FieldInfoWrap label="Runtime timeframe" detail={getSpecFieldDetail('ee.timeframe')}>
                  <input
                    className={styles.formInput}
                    value={String(asRecord(asRecord(specEditorDraft.strategyEESpec).runtime).timeframe ?? '')}
                    onChange={(event) =>
                      setSpecEditorDraft((current) => {
                        const strategySpec = asRecord(current.strategyEESpec);
                        return { ...current, strategyEESpec: { ...strategySpec, runtime: { ...asRecord(strategySpec.runtime), timeframe: event.target.value } } };
                      })
                    }
                    placeholder="Runtime timeframe"
                  />
                </FieldInfoWrap>
              </div>
              <div className={styles.eePriorityLayerList}>
                {EE_LAYER_EXECUTION_ORDER.map((layer, layerIndex) => {
                  const priorityOffset = EE_LAYER_EXECUTION_ORDER.slice(0, layerIndex).reduce(
                    (total, previousLayer) => total + EE_RULE_CATALOG[previousLayer].length,
                    0
                  );
                  const enabledCount = EE_RULE_CATALOG[layer].filter((ruleConfig) => {
                    const rule = findRuntimeRule(specEditorDraft, layer, ruleConfig.ruleId);
                    return rule !== null && rule.enabled !== false;
                  }).length;
                  return (
                    <section key={layer} className={styles.eePriorityLayerPanel}>
                      <div className={styles.eePriorityLayerHeader}>
                        <div>
                          <div className={styles.eePriorityLayerTitle}>{EE_LAYER_LABELS[layer]} layer</div>
                          <div className={styles.eePriorityLayerMeta}>
                            {enabledCount}/{EE_RULE_CATALOG[layer].length} enabled
                          </div>
                        </div>
                        <span className={styles.badge}>#{layerIndex + 1}</span>
                      </div>
                      <div className={styles.eePriorityRuleList}>
                        {EE_RULE_CATALOG[layer].map((ruleConfig, ruleIndex) => {
                          const rule = findRuntimeRule(specEditorDraft, layer, ruleConfig.ruleId);
                          const enabled = rule !== null && rule.enabled !== false;
                          const params = { ...ruleConfig.defaultParams, ...asRecord(rule?.params) };
                          const displayRuleId = String(rule?.ruleId ?? ruleConfig.ruleId);
                          const displayParamEntries = visibleRuleParamEntries(displayRuleId, params);
                          return (
                            <div key={`${layer}:${ruleConfig.ruleId}`} className={styles.eePriorityRuleCard}>
                              <div className={styles.eePriorityRuleHeader}>
                                <span className={styles.badge}>#{priorityOffset + ruleIndex + 1}</span>
                                <span className={styles.eePriorityMeta}>{enabled ? 'enabled' : 'disabled'}</span>
                              </div>
                              <TemplateInfoWrap label={ruleConfig.label} detail={getEeTemplateDetail(ruleConfig.ruleId)}>
                                <label className={styles.ruleEditorToggle}>
                                  <input
                                    type="checkbox"
                                    checked={enabled}
                                    onChange={(event) => setSpecEditorDraft((current) => setEeRuleEnabled(current, layer, ruleConfig, event.target.checked))}
                                  />
                                  <span>{ruleConfig.label}</span>
                                </label>
                              </TemplateInfoWrap>
                              {enabled ? (
                                <>
                                  <div className={styles.ruleParamGrid}>
                                    {displayParamEntries.map(([paramKey, paramValue]) =>
                                      renderRuleParamField(
                                        paramKey,
                                        paramValue,
                                        (value) =>
                                          setSpecEditorDraft((current) =>
                                            updateRuntimeRuleParams(
                                              current,
                                              layer,
                                              ruleConfig.ruleId,
                                              isHardStopRuleId(displayRuleId) ? buildHardStopParamPatch(params, paramKey, value) : { [paramKey]: value }
                                            )
                                          ),
                                        ruleConfig.ruleId,
                                        Object.fromEntries(displayParamEntries)
                                      )
                                    )}
                                  </div>
                                  {renderEeRuleCalculation(ruleConfig.ruleId)}
                                </>
                              ) : null}
                            </div>
                          );
                        })}
                      </div>
                    </section>
                  );
                })}
              </div>
            </>
          ) : null}
          {specEditorKind === 'order' ? (
            <>
              <div className={styles.cardActions}>
                <TemplateInfoWrap label="Direct Limit" detail={getOrderTemplateDetail('order_spec.direct_limit')}>
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() =>
                      setSpecEditorDraft(
                        applyWorkflowTickSizeToOrderSpec({
                          id: 'order_spec.direct_limit',
                          type: 'NON_OPTION_ORDER_SPEC',
                          defaults: { orderType: 'limit', timeInForce: 'DAY', allowLiveOrders: false, requiresHumanReview: true },
                          entry: { mode: 'DIRECT_LIMIT', limitFormula: 'last', fallback: 'REJECT_IF_NO_PRICE' },
                          exit: { mode: 'DIRECT_LIMIT', limitFormula: 'last', fallback: 'REJECT_IF_NO_PRICE' },
                          riskGuards: { maxSlippageTicks: 1, rejectIfStaleQuoteSeconds: 10 }
                        })
                      )
                    }
                  >
                    Direct Limit
                  </button>
                </TemplateInfoWrap>
                <TemplateInfoWrap label="Marketable Limit" detail={getOrderTemplateDetail('order_spec.marketable_limit')}>
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() =>
                      setSpecEditorDraft(
                        applyWorkflowTickSizeToOrderSpec({
                          id: 'order_spec.marketable_limit',
                          type: 'NON_OPTION_ORDER_SPEC',
                          defaults: { orderType: 'limit', timeInForce: 'DAY', allowLiveOrders: false, requiresHumanReview: true },
                          entry: { mode: 'MARKETABLE_LIMIT', limitFormula: 'bid_ask_mid', fallback: 'REPRICE_ONCE' },
                          exit: { mode: 'MARKETABLE_LIMIT', limitFormula: 'bid_ask_mid', fallback: 'REPRICE_ONCE' },
                          riskGuards: { maxSlippageTicks: 2, rejectIfStaleQuoteSeconds: 5 }
                        })
                      )
                    }
                  >
                    Marketable Limit
                  </button>
                </TemplateInfoWrap>
                <TemplateInfoWrap label="Passive Maker" detail={getOrderTemplateDetail('order_spec.passive_maker')}>
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() =>
                      setSpecEditorDraft(
                        applyWorkflowTickSizeToOrderSpec({
                          id: 'order_spec.passive_maker',
                          type: 'NON_OPTION_ORDER_SPEC',
                          defaults: { orderType: 'limit', timeInForce: 'DAY', allowLiveOrders: false, requiresHumanReview: true },
                          entry: { mode: 'PASSIVE_LIMIT', limitFormula: 'best_bid_or_offer', fallback: 'REJECT_IF_NO_FILL' },
                          exit: { mode: 'DIRECT_LIMIT', limitFormula: 'last', fallback: 'REPRICE_ONCE' },
                          riskGuards: { maxSlippageTicks: 1, rejectIfStaleQuoteSeconds: 8 }
                        })
                      )
                    }
                  >
                    Passive Maker
                  </button>
                </TemplateInfoWrap>
              </div>
              <div className={styles.editorSectionGrid}>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Identity</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Order spec id" detail={getSpecFieldDetail('order.id')}>
                      <input
                        className={styles.formInput}
                        value={String(specEditorDraft.id ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => ({ ...current, id: event.target.value }))}
                        placeholder="order_spec.direct_limit"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Order spec type" detail={getSpecFieldDetail('order.type')}>
                      <select
                        className={styles.formInput}
                        value={String(specEditorDraft.type ?? 'NON_OPTION_ORDER_SPEC')}
                        onChange={(event) => setSpecEditorDraft((current) => ({ ...current, type: event.target.value }))}
                      >
                        <option value="NON_OPTION_ORDER_SPEC">Non-option order spec</option>
                      </select>
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Entry Orders</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Entry mode" detail={getSpecFieldDetail('order.entryMode')}>
                      <select
                        className={styles.formInput}
                        value={String(orderEntryDraft.mode ?? 'DIRECT_LIMIT')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderSectionField(current, 'entry', 'mode', event.target.value))}
                      >
                        <option value="DIRECT_LIMIT">Direct limit</option>
                        <option value="MARKETABLE_LIMIT">Marketable limit</option>
                        <option value="PASSIVE_LIMIT">Passive limit</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Entry limit formula" detail={getSpecFieldDetail('order.limitFormula')}>
                      <select
                        className={styles.formInput}
                        value={String(orderEntryDraft.limitFormula ?? 'last')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderSectionField(current, 'entry', 'limitFormula', event.target.value))}
                      >
                        <option value="last">Last price</option>
                        <option value="bid_ask_mid">Bid/ask mid</option>
                        <option value="best_bid_or_offer">Best bid/offer</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Entry fallback" detail={getSpecFieldDetail('order.fallback')}>
                      <select
                        className={styles.formInput}
                        value={String(orderEntryDraft.fallback ?? 'REJECT_IF_NO_PRICE')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderSectionField(current, 'entry', 'fallback', event.target.value))}
                      >
                        <option value="REJECT_IF_NO_PRICE">Reject if no price</option>
                        <option value="REPRICE_ONCE">Reprice once</option>
                        <option value="REJECT_IF_NO_FILL">Reject if no fill</option>
                      </select>
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Exit Orders</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Exit mode" detail={getSpecFieldDetail('order.exitMode')}>
                      <select
                        className={styles.formInput}
                        value={String(orderExitDraft.mode ?? 'DIRECT_LIMIT')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderSectionField(current, 'exit', 'mode', event.target.value))}
                      >
                        <option value="DIRECT_LIMIT">Direct limit</option>
                        <option value="MARKETABLE_LIMIT">Marketable limit</option>
                        <option value="PASSIVE_LIMIT">Passive limit</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Exit limit formula" detail={getSpecFieldDetail('order.limitFormula')}>
                      <select
                        className={styles.formInput}
                        value={String(orderExitDraft.limitFormula ?? 'last')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderSectionField(current, 'exit', 'limitFormula', event.target.value))}
                      >
                        <option value="last">Last price</option>
                        <option value="bid_ask_mid">Bid/ask mid</option>
                        <option value="best_bid_or_offer">Best bid/offer</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Exit fallback" detail={getSpecFieldDetail('order.fallback')}>
                      <select
                        className={styles.formInput}
                        value={String(orderExitDraft.fallback ?? 'REPRICE_ONCE')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderSectionField(current, 'exit', 'fallback', event.target.value))}
                      >
                        <option value="REJECT_IF_NO_PRICE">Reject if no price</option>
                        <option value="REPRICE_ONCE">Reprice once</option>
                        <option value="REJECT_IF_NO_FILL">Reject if no fill</option>
                      </select>
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Risk & Safety</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Default order type" detail={getSpecFieldDetail('order.orderType')}>
                      <select
                        className={styles.formInput}
                        value={String(orderDefaultsDraft.orderType ?? 'market')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'defaults', 'orderType', event.target.value))}
                      >
                        <option value="market">Market</option>
                        <option value="limit">Limit</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Time in force" detail={getSpecFieldDetail('order.timeInForce')}>
                      <select
                        className={styles.formInput}
                        value={String(orderDefaultsDraft.timeInForce ?? 'DAY')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'defaults', 'timeInForce', event.target.value))}
                      >
                        <option value="DAY">DAY</option>
                        <option value="GTC">GTC</option>
                        <option value="IOC">IOC</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Max slippage ticks" detail={getSpecFieldDetail('order.maxSlippageTicks')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={0}
                        step={orderTickStep}
                        value={String(orderRiskGuardsDraft.maxSlippageTicks ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'riskGuards', 'maxSlippageTicks', Number(event.target.value || 0)))}
                        placeholder="Max slippage ticks"
                      />
                      <span className={styles.formHint}>{orderTickHint}</span>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Reject stale quote seconds" detail={getSpecFieldDetail('order.rejectStaleQuoteSeconds')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        value={String(orderRiskGuardsDraft.rejectIfStaleQuoteSeconds ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'riskGuards', 'rejectIfStaleQuoteSeconds', Number(event.target.value || 0)))}
                        placeholder="Reject stale quote seconds"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Legacy live-order flag" detail={getSpecFieldDetail('order.allowLiveOrders')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={Boolean(orderDefaultsDraft.allowLiveOrders)}
                          onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'defaults', 'allowLiveOrders', event.target.checked))}
                        />
                        <span>Keep disabled for local workflows</span>
                      </label>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Human review" detail={getSpecFieldDetail('order.requiresHumanReview')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={orderDefaultsDraft.requiresHumanReview !== false}
                          onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'defaults', 'requiresHumanReview', event.target.checked))}
                        />
                        <span>Require review</span>
                      </label>
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Exit Protection Runner</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Exit protection" detail={getSpecFieldDetail('order.exitProtectionEnabled')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={orderExitProtectionDraft.enabled !== false}
                          onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'exitProtection', 'enabled', event.target.checked))}
                        />
                        <span>Enable runner</span>
                      </label>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Allowed order types" detail={getSpecFieldDetail('order.orderType')}>
                      <select
                        className={styles.formInput}
                        value={Array.isArray(orderCapabilitiesDraft.allowedOrderTypes) ? orderCapabilitiesDraft.allowedOrderTypes.join(',') : 'MKT,LMT'}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'capabilities', 'allowedOrderTypes', event.target.value.split(',').filter(Boolean)))}
                      >
                        <option value="MKT,LMT">MKT + LMT</option>
                        <option value="LMT">LMT only</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Tick size" detail={getSpecFieldDetail('order.tickSize')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={0}
                        step={orderTickStep}
                        value={String(orderExitProtectionDraft.tickSize ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderNestedField(current, 'exitProtection', 'tickSize', Number(event.target.value || 0)))}
                        placeholder={formatDecimalNumber(suggestedOrderTick.tickSize)}
                      />
                      <span className={styles.formHint}>{orderTickHint}</span>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Pre-exit ticks" detail={getSpecFieldDetail('order.preExitTicks')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={0}
                        step={orderTickStep}
                        value={String(orderExitProtectionTriggerDraft.preExitTicks ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderExitProtectionField(current, 'trigger', 'preExitTicks', Number(event.target.value || 0)))}
                        placeholder="4"
                      />
                      <span className={styles.formHint}>{orderTickHint}</span>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Initial slippage ticks" detail={getSpecFieldDetail('order.maxInitialSlippageTicks')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={0}
                        step={orderTickStep}
                        value={String(orderExitProtectionExecutionDraft.maxInitialSlippageTicks ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderExitProtectionField(current, 'execution', 'maxInitialSlippageTicks', Number(event.target.value || 0)))}
                        placeholder="8"
                      />
                      <span className={styles.formHint}>{orderTickHint}</span>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Retry timeout ms" detail={getSpecFieldDetail('order.retryTimeoutMs')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={0}
                        value={String(orderExitProtectionRetryDraft.timeoutMs ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderExitExecutionNestedField(current, 'retry', 'timeoutMs', Number(event.target.value || 0)))}
                        placeholder="400"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Retry attempts" detail={getSpecFieldDetail('order.retryMaxAttempts')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={1}
                        value={String(orderExitProtectionRetryDraft.maxAttempts ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderExitExecutionNestedField(current, 'retry', 'maxAttempts', Number(event.target.value || 1)))}
                        placeholder="3"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Widen ticks" detail={getSpecFieldDetail('order.widenTicksPerAttempt')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={0}
                        step={orderTickStep}
                        value={String(orderExitProtectionRetryDraft.widenTicksPerAttempt ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateOrderExitExecutionNestedField(current, 'retry', 'widenTicksPerAttempt', Number(event.target.value || 0)))}
                        placeholder="4"
                      />
                      <span className={styles.formHint}>{orderTickHint}</span>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Market fallback" detail={getSpecFieldDetail('order.marketFallbackEnabled')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={Boolean(orderExitProtectionFallbackDraft.enabled)}
                          onChange={(event) => setSpecEditorDraft((current) => updateOrderExitExecutionNestedField(current, 'marketFallback', 'enabled', event.target.checked))}
                        />
                        <span>Allow final MKT</span>
                      </label>
                    </FieldInfoWrap>
                  </div>
                </div>
              </div>
            </>
          ) : null}
          {specEditorKind === 'simulation' ? (
            <>
              <div className={styles.cardActions}>
                {visibleSimulationTemplates.slice(0, 3).map((template) => {
                  return (
                    <TemplateInfoWrap
                      key={template.template_id}
                      label={template.name}
                      detail={getSimulationTemplateDetail(template.template_id, template.name, template.config)}
                    >
                      <button
                        type="button"
                        className={styles.secondaryButton}
                        onClick={() =>
                        setSpecEditorDraft(
                            cloneJson(applyWorkflowTickSizeToSimulationSpec({
                              enabled: template.enabled,
                              templateId: template.template_id,
                              name: template.name,
                              ...template.config
                            }))
                          )
                        }
                      >
                        {template.name}
                      </button>
                    </TemplateInfoWrap>
                  );
                })}
                <TemplateInfoWrap
                  label="Historical Replay"
                  detail={getSimulationTemplateDetail('simulation_template.historical_replay', 'Historical Replay')}
                >
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() =>
                      setSpecEditorDraft(
                        cloneJson(applyWorkflowTickSizeToSimulationSpec({
                          enabled: true,
                          mode: 'shadow',
                          enforcementMode: 'shadow',
                          defaultProfileId: 'default_historical_replay',
                          profiles: [
                            {
                              profileId: 'default_historical_replay',
                              name: 'Default Historical Replay',
                              simulationType: 'HISTORICAL_REPLAY',
                              dataSource: { type: 'HISTORICAL_BARS', subscriptionRefs: derivedSubscriptions.map((item) => item.subscriptionId), lookbackDays: 60 },
                              executionModel: { fillModel: 'NEXT_BAR_OPEN', slippageModel: 'FIXED_TICKS', fixedSlippageTicks: 1, commissionModel: 'IBKR_DEFAULT' },
                              riskModel: { useRiskSpec: true },
                              exitModel: { useEESpec: true },
                              orderModel: { useOrderSpec: true }
                            }
                          ]
                        }))
                      )
                    }
                  >
                    Historical Replay
                  </button>
                </TemplateInfoWrap>
                <TemplateInfoWrap
                  label="Counterfactual"
                  detail={getSimulationTemplateDetail('simulation_template.counterfactual', 'Counterfactual')}
                >
                  <button
                    type="button"
                    className={styles.secondaryButton}
                    onClick={() =>
                      setSpecEditorDraft(
                        cloneJson(applyWorkflowTickSizeToSimulationSpec({
                          enabled: true,
                          mode: 'shadow',
                          enforcementMode: 'shadow',
                          defaultProfileId: 'counterfactual_batch',
                          profiles: [
                            {
                              profileId: 'counterfactual_batch',
                              name: 'Counterfactual Batch',
                              simulationType: 'COUNTERFACTUAL_BATCH',
                              dataSource: { type: 'HISTORICAL_BARS', subscriptionRefs: derivedSubscriptions.map((item) => item.subscriptionId), lookbackDays: 90 },
                              executionModel: { fillModel: 'NEXT_BAR_OPEN', slippageModel: 'FIXED_TICKS', fixedSlippageTicks: 2 },
                              parameterSweep: { enabled: true, dimensions: ['slippage', 'exit_template'] }
                            }
                          ]
                        }))
                      )
                    }
                  >
                    Counterfactual
                  </button>
                </TemplateInfoWrap>
              </div>
              <div className={styles.editorSectionGrid}>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Global</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Simulation enabled" detail={getSpecFieldDetail('simulation.enabled')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={specEditorDraft.enabled !== false}
                          onChange={(event) => setSpecEditorDraft((current) => ({ ...current, enabled: event.target.checked }))}
                        />
                        <span>Enable simulation</span>
                      </label>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Template id" detail={getSpecFieldDetail('simulation.templateId')}>
                      <input
                        className={styles.formInput}
                        value={String(specEditorDraft.templateId ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => ({ ...current, templateId: event.target.value }))}
                        placeholder="simulation_template.historical_replay"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Default profile id" detail={getSpecFieldDetail('simulation.defaultProfileId')}>
                      <input
                        className={styles.formInput}
                        value={String(specEditorDraft.defaultProfileId ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => ({ ...current, defaultProfileId: event.target.value }))}
                        placeholder="default_historical_replay"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Runtime mode" detail={getSpecFieldDetail('simulation.mode')}>
                      <select
                        className={styles.formInput}
                        value={normalizeSimulationMode(specEditorDraft.mode ?? specEditorDraft.enforcementMode)}
                        onChange={(event) => {
                          const mode = normalizeSimulationMode(event.target.value);
                          setSpecEditorDraft((current) => ({ ...current, mode, enforcementMode: mode }));
                        }}
                      >
                        <option value="shadow">Shadow</option>
                        <option value="advisory">Advisory</option>
                        <option value="block">Block</option>
                        <option value="degrade">Degrade</option>
                      </select>
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Profile</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Profile id" detail={getSpecFieldDetail('simulation.profileId')}>
                      <input
                        className={styles.formInput}
                        value={String(simulationProfileDraft.profileId ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileField(current, 'profileId', event.target.value))}
                        placeholder="default_historical_replay"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Profile name" detail={getSpecFieldDetail('simulation.profileName')}>
                      <input
                        className={styles.formInput}
                        value={String(simulationProfileDraft.name ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileField(current, 'name', event.target.value))}
                        placeholder="Default Historical Replay"
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Simulation type" detail={getSpecFieldDetail('simulation.type')}>
                      <select
                        className={styles.formInput}
                        value={String(simulationProfileDraft.simulationType ?? 'HISTORICAL_REPLAY')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileField(current, 'simulationType', event.target.value))}
                      >
                        <option value="HISTORICAL_REPLAY">Historical replay</option>
                        <option value="COUNTERFACTUAL_BATCH">Counterfactual batch</option>
                      </select>
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Data Source</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Data source type" detail={getSpecFieldDetail('simulation.dataSourceType')}>
                      <select
                        className={styles.formInput}
                        value={String(simulationDataSourceDraft.type ?? 'HISTORICAL_BARS')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'dataSource', 'type', event.target.value))}
                      >
                        <option value="HISTORICAL_BARS">Historical bars</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Subscription refs" detail={getSpecFieldDetail('simulation.subscriptionRefs')}>
                      <input
                        className={styles.formInput}
                        value={asArray(simulationDataSourceDraft.subscriptionRefs).map((item) => String(item)).join(', ')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'dataSource', 'subscriptionRefs', parseCsvRefs(event.target.value)))}
                        placeholder={derivedSubscriptions.map((item) => item.subscriptionId).join(', ')}
                      />
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Lookback days" detail={getSpecFieldDetail('simulation.lookbackDays')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        value={String(simulationDataSourceDraft.lookbackDays ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'dataSource', 'lookbackDays', Number(event.target.value || 0)))}
                        placeholder="60"
                      />
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Execution Model</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Fill model" detail={getSpecFieldDetail('simulation.fillModel')}>
                      <select
                        className={styles.formInput}
                        value={String(simulationExecutionDraft.fillModel ?? 'NEXT_BAR_OPEN')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'executionModel', 'fillModel', event.target.value))}
                      >
                        <option value="NEXT_BAR_OPEN">Next bar open</option>
                        <option value="LIVE_BOOK_ESTIMATE">Live book estimate</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Slippage model" detail={getSpecFieldDetail('simulation.slippageModel')}>
                      <select
                        className={styles.formInput}
                        value={String(simulationExecutionDraft.slippageModel ?? 'FIXED_TICKS')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'executionModel', 'slippageModel', event.target.value))}
                      >
                        <option value="FIXED_TICKS">Fixed ticks</option>
                        <option value="BOOK_DEPTH">Book depth</option>
                      </select>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Fixed slippage ticks" detail={getSpecFieldDetail('simulation.fixedSlippageTicks')}>
                      <input
                        className={styles.formInput}
                        type="number"
                        min={0}
                        step={orderTickStep}
                        value={String(simulationExecutionDraft.fixedSlippageTicks ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'executionModel', 'fixedSlippageTicks', Number(event.target.value || 0)))}
                        placeholder="1"
                      />
                      <span className={styles.formHint}>{orderTickHint}</span>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Commission model" detail={getSpecFieldDetail('simulation.commissionModel')}>
                      <select
                        className={styles.formInput}
                        value={String(simulationExecutionDraft.commissionModel ?? '')}
                        onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'executionModel', 'commissionModel', event.target.value))}
                      >
                        <option value="">Not configured</option>
                        <option value="IBKR_DEFAULT">IBKR default</option>
                        <option value="NONE">None</option>
                      </select>
                    </FieldInfoWrap>
                  </div>
                </div>
                <div className={styles.editorSectionCard}>
                  <div className={styles.editorSectionTitle}>Runtime Links</div>
                  <div className={styles.compactFormGrid}>
                    <FieldInfoWrap label="Use Risk Policy" detail={getSpecFieldDetail('simulation.useRiskSpec')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={simulationRiskModelDraft.useRiskSpec !== false}
                          onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'riskModel', 'useRiskSpec', event.target.checked))}
                        />
                        <span>Apply Risk Policy</span>
                      </label>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Use Exit Engine" detail={getSpecFieldDetail('simulation.useEESpec')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={simulationExitModelDraft.useEESpec !== false}
                          onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'exitModel', 'useEESpec', event.target.checked))}
                        />
                        <span>Apply Exit Engine</span>
                      </label>
                    </FieldInfoWrap>
                    <FieldInfoWrap label="Use Order Spec" detail={getSpecFieldDetail('simulation.useOrderSpec')}>
                      <label className={styles.formToggle}>
                        <input
                          type="checkbox"
                          checked={simulationOrderModelDraft.useOrderSpec !== false}
                          onChange={(event) => setSpecEditorDraft((current) => updateSimulationProfileSectionField(current, 'orderModel', 'useOrderSpec', event.target.checked))}
                        />
                        <span>Apply Order Spec</span>
                      </label>
                    </FieldInfoWrap>
                  </div>
                </div>
              </div>
              <div className={styles.previewBlock}>
                <pre>{derivedSubscriptions.map(subscriptionDisplayLabel).join('\n') || 'No compatible subscription nodes detected.'}</pre>
              </div>
            </>
          ) : null}
          <div className={clsx(styles.cardActions, styles.modalStickyActions)}>
            {specEditorKind === 'ee' ? (
              <button
                type="button"
                className={clsx(styles.secondaryButton, styles.modalRecalculateButton)}
                onClick={() => void recalculateEePreview()}
                disabled={recalculatingEePreview || !Object.keys(specEditorDraft).length}
              >
                {recalculatingEePreview ? 'Recalculating...' : 'Recalculate'}
              </button>
            ) : null}
            <button type="button" className={styles.secondaryButton} onClick={closeSpecEditor}>
              Cancel
            </button>
            <button type="button" className={styles.primaryButton} onClick={() => void handleApplySpecEditor()}>
              Apply to Workflow
            </button>
          </div>
        </div>
      </div>
    );

  const workflowSourceModal =
    !isWorkflowSourceModalOpen || !workflowDraft ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={workflowSourceModalDismiss.handleBackdropClick}>
        <div className={clsx(styles.modalCard, styles.workflowSourceModalCard)} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Workflow Source</div>
              <h3 className={styles.sectionTitle}>Edit Workflow Source</h3>
            </div>
            <button type="button" className={styles.linkButton} onClick={closeWorkflowSourceModal} disabled={refreshingWorkflowSource}>
              Close
            </button>
          </div>
          <div className={styles.readonlyField}>
            <span>workflowId</span>
            <code>{workflowDraft.workflowId}</code>
          </div>
          <textarea
            className={styles.configEditor}
            value={workflowSourceText}
            onChange={(event) => setWorkflowSourceText(event.target.value)}
            placeholder="Paste workflow JSON or YAML"
            spellCheck={false}
          />
          {workflowSourceError ? <div className={styles.errorBanner}>{workflowSourceError}</div> : null}
          {workflowSourceIssues.length ? (
            <div className={styles.previewBlock}>
              <pre>{workflowSourceIssues.map((issue) => `[${issue.severity.toUpperCase()}] ${issue.path}: ${issue.message}`).join('\n')}</pre>
            </div>
          ) : null}
          <div className={styles.cardActions}>
            <button type="button" className={styles.secondaryButton} onClick={closeWorkflowSourceModal} disabled={refreshingWorkflowSource}>
              Cancel
            </button>
            <button type="button" className={styles.primaryButton} onClick={() => void handleRefreshWorkflowSource()} disabled={refreshingWorkflowSource}>
              {refreshingWorkflowSource ? 'Saving...' : 'Save'}
            </button>
          </div>
        </div>
      </div>
    );

  const createWorkflowModal =
    !isCreateWorkflowOpen ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={createWorkflowModalDismiss.handleBackdropClick}>
        <div className={clsx(styles.modalCard, styles.workflowSourceModalCard)} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Create Workflow</div>
              <h3 className={styles.sectionTitle}>New Workflow Source</h3>
            </div>
            <button type="button" className={styles.linkButton} onClick={closeCreateWorkflowModal} disabled={creatingWorkflow}>
              Close
            </button>
          </div>
          <input
            className={styles.formInput}
            value={newWorkflowName}
            onChange={(event) => setNewWorkflowName(event.target.value)}
            placeholder="Workflow name"
            aria-label="Workflow name"
            disabled={creatingWorkflow}
            autoFocus
          />
          <textarea
            className={styles.configEditor}
            value={newWorkflowSourceText}
            onChange={(event) => {
              const nextText = event.target.value;
              setNewWorkflowSourceText(nextText);
              if (!newWorkflowName.trim()) {
                const name = getWorkflowNameFromJsonSource(nextText);
                if (name) {
                  setNewWorkflowName(name);
                }
              }
              setNewWorkflowSourceError(null);
            }}
            placeholder="Optional: paste workflow JSON or YAML"
            spellCheck={false}
            disabled={creatingWorkflow}
          />
          {newWorkflowSourceError ? <div className={styles.errorBanner}>{newWorkflowSourceError}</div> : null}
          <div className={styles.cardActions}>
            <button type="button" className={styles.secondaryButton} onClick={closeCreateWorkflowModal} disabled={creatingWorkflow}>
              Cancel
            </button>
            <button type="button" className={styles.primaryButton} onClick={() => void handleCreateWorkflow()} disabled={creatingWorkflow}>
              {creatingWorkflow ? 'Saving...' : 'Save Workflow'}
            </button>
          </div>
        </div>
      </div>
    );

  const workflowVersionsModal =
    !isWorkflowVersionsModalOpen || !selectedWorkflowId ? null : (
      <div className={styles.modalOverlay} role="presentation" onClick={workflowVersionsModalDismiss.handleBackdropClick}>
        <div className={clsx(styles.modalCard, styles.workflowVersionsModalCard)} role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
          <div className={styles.sectionHeader}>
            <div>
              <div className={styles.sectionEyebrow}>Workflow Versions</div>
              <h3 className={styles.sectionTitle}>Workflow History</h3>
            </div>
            <button type="button" className={styles.linkButton} onClick={closeWorkflowVersionsModal}>
              Close
            </button>
          </div>
          <div className={styles.tabRow} role="tablist" aria-label="Workflow version views">
            <button
              type="button"
              role="tab"
              aria-selected={workflowVersionView === 'list'}
              className={clsx(styles.tabButton, workflowVersionView === 'list' && styles.tabButtonActive)}
              onClick={() => setWorkflowVersionView('list')}
            >
              List
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={workflowVersionView === 'tree'}
              className={clsx(styles.tabButton, workflowVersionView === 'tree' && styles.tabButtonActive)}
              onClick={() => setWorkflowVersionView('tree')}
            >
              Tree
            </button>
          </div>
          {workflowVersionView === 'list' ? (
            <>
              {loadingWorkflowVersions ? (
                <div className={styles.loadingState}>Loading versions...</div>
              ) : workflowVersions?.items.length ? (
                <div className={styles.workflowList}>
                  {workflowVersions.items.map((item) => (
                    <div
                      key={`${item.workflowId}-${item.version}`}
                      className={clsx(styles.workflowItem, workflowDetail?.versionNumber === item.version && styles.workflowItemActive)}
                    >
                      <button
                        type="button"
                        className={styles.workflowVersionButton}
                        onClick={() => void handleLoadWorkflowVersion(item.version)}
                        disabled={loadingWorkflowVersionNumber === item.version}
                      >
                        <strong>Version {item.version}</strong>
                        <span>{formatTime(item.updatedAt)}</span>
                        <span>{item.changeNote?.trim() || 'No release notes'}</span>
                        <span>
                          {item.isActiveVersion ? 'Active' : 'Activate and load'}
                          {item.isLatestVersion && !item.isActiveVersion ? ' / Latest' : ''}
                        </span>
                      </button>
                    </div>
                  ))}
                </div>
              ) : (
                <div className={styles.empty}>No workflow versions.</div>
              )}
              <div className={styles.versionPager}>
                <button
                  type="button"
                  className={styles.secondaryButton}
                  onClick={() => setWorkflowVersionPage((current) => Math.max(1, current - 1))}
                  disabled={loadingWorkflowVersions || workflowVersionPage <= 1}
                >
                  Previous
                </button>
                <span>
                  Page {workflowVersions?.page ?? workflowVersionPage} /{' '}
                  {Math.max(1, Math.ceil((workflowVersions?.total ?? 0) / (workflowVersions?.pageSize ?? 10)))}
                </span>
                <button
                  type="button"
                  className={styles.secondaryButton}
                  onClick={() => setWorkflowVersionPage((current) => current + 1)}
                  disabled={
                    loadingWorkflowVersions ||
                    ((workflowVersions?.page ?? workflowVersionPage) * (workflowVersions?.pageSize ?? 10) >= (workflowVersions?.total ?? 0))
                  }
                >
                  Next
                </button>
              </div>
            </>
          ) : loadingWorkflowVersionTree ? (
            <div className={styles.loadingState}>Loading version tree...</div>
          ) : workflowVersionTreeRoots.length ? (
            <div className={styles.workflowVersionTreeViewport}>
              <div className={styles.workflowVersionTree}>{renderWorkflowVersionTreeNodes(workflowVersionTreeRoots)}</div>
            </div>
          ) : (
            <div className={styles.empty}>No workflow versions.</div>
          )}
        </div>
      </div>
    );

  const workflowDeleteConfirmModal = !workflowDeleteConfirm ? null : (
    <div className={styles.modalOverlay} role="presentation" onClick={workflowDeleteConfirmModalDismiss.handleBackdropClick}>
      <div
        className={clsx(styles.modalCard, styles.confirmModalCard)}
        role="dialog"
        aria-modal="true"
        aria-labelledby="workflow-delete-confirm-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className={styles.sectionHeader}>
          <div>
            <div className={styles.sectionEyebrow}>Delete Workflow</div>
            <h3 id="workflow-delete-confirm-title" className={styles.sectionTitle}>
              Confirm workflow deletion
            </h3>
          </div>
        </div>
        <p className={styles.confirmText}>
          Delete workflow <strong>{workflowDeleteConfirm.name}</strong>? This action cannot be undone.
        </p>
        <div className={styles.cardActions}>
          <button
            type="button"
            className={styles.secondaryButton}
            onClick={closeWorkflowDeleteConfirm}
            disabled={deletingWorkflowId === workflowDeleteConfirm.workflowId}
          >
            Cancel
          </button>
          <button
            ref={workflowDeleteConfirmButtonRef}
            type="button"
            className={clsx(styles.primaryButton, styles.dangerButton)}
            onClick={() => void handleDeleteWorkflow()}
            disabled={deletingWorkflowId === workflowDeleteConfirm.workflowId}
          >
            {deletingWorkflowId === workflowDeleteConfirm.workflowId ? 'Deleting...' : 'Delete Workflow'}
          </button>
        </div>
      </div>
    </div>
  );

  const relatedBacktestsPanel = (
    <div className={styles.relatedRunPanel}>
      {loadingRelatedBacktests ? <div className={styles.loadingState}>Loading related backtests...</div> : null}
      {!loadingRelatedBacktests && !relatedBacktestRuns.length ? <div className={styles.empty}>No backtests found for this workflow.</div> : null}
      <div className={styles.relatedRunList}>
        {relatedBacktestRuns.map((run) => (
          <button
            key={run.runId}
            type="button"
            className={clsx(styles.relatedRunItem, backtestRunId === run.runId && styles.relatedRunItemActive)}
            onClick={() => openBacktestRunDetail(run)}
          >
            <div className={styles.relatedRunItemHeader}>
              <strong>{run.strategyName}</strong>
              <span className={styles.badge}>{run.status}</span>
            </div>
            <div className={styles.relatedRunMeta}>
              <span>Run {compactHash(run.runId)}</span>
              <span>V{run.workflowVersion ?? '-'}</span>
              <span>{run.symbols.join(', ') || '-'}</span>
              <span>{(run.timeframes?.length ? run.timeframes : [run.timeframe]).join(', ')}</span>
              <span>{formatTime(run.startTime)} - {formatTime(run.endTime)}</span>
            </div>
            <div className={styles.relatedRunMetrics}>
              <span>PnL <strong>{formatCompactNumber(run.totalPnl)}</strong></span>
              <span>Win <strong>{formatCompactPercent(run.winRate)}</strong></span>
              <span>Trades <strong>{run.liveTradeCount}</strong></span>
              <span>Updated <strong>{formatTime(run.updatedAt)}</strong></span>
            </div>
          </button>
        ))}
      </div>
      {!loadingRelatedBacktests && relatedBacktestTotal > relatedBacktestRuns.length ? (
        <div className={styles.listStatus}>Showing {relatedBacktestRuns.length} of {relatedBacktestTotal} backtests.</div>
      ) : null}
    </div>
  );

  const relatedSimulationsPanel = (
    <div className={styles.relatedRunPanel}>
      {loadingRelatedSimulations ? <div className={styles.loadingState}>Loading related simulations...</div> : null}
      {!loadingRelatedSimulations && !relatedSimulationRuns.length ? <div className={styles.empty}>No simulations found for this workflow.</div> : null}
      <div className={styles.relatedRunList}>
        {relatedSimulationRuns.map((run) => (
          <button
            key={run.runId}
            type="button"
            className={clsx(styles.relatedRunItem, simulationRunId === run.runId && styles.relatedRunItemActive)}
            onClick={() => openSimulationRunDetail(run)}
          >
            <div className={styles.relatedRunItemHeader}>
              <strong>{run.strategyName}</strong>
              <span className={styles.badge}>{run.status}</span>
            </div>
            <div className={styles.relatedRunMeta}>
              <span>Run {compactHash(run.runId)}</span>
              <span>V{run.workflowVersion ?? '-'}</span>
              <span>{run.symbols.join(', ') || '-'}</span>
              <span>{(run.timeframes?.length ? run.timeframes : [run.timeframe]).join(', ')}</span>
              <span>{formatTime(run.startTime)} - {formatTime(run.endTime)}</span>
            </div>
            <div className={styles.relatedRunMetrics}>
              <span>Verdict <strong>{run.verdict ?? '-'}</strong></span>
              <span>Confidence <strong>{formatCompactNumber(run.confidenceScore)}</strong></span>
              <span>Template <strong>{run.templateId}</strong></span>
              <span>Updated <strong>{formatTime(run.updatedAt)}</strong></span>
            </div>
          </button>
        ))}
      </div>
      {!loadingRelatedSimulations && relatedSimulationTotal > relatedSimulationRuns.length ? (
        <div className={styles.listStatus}>Showing {relatedSimulationRuns.length} of {relatedSimulationTotal} simulations.</div>
      ) : null}
    </div>
  );

  const selectedDesignerRunNode =
    selectedRunNodeDetail ?? runNodes.find((item) => item.nodeId === selectedRunNodeId) ?? null;
  const designerRunHasErrors = runNodes.some((node) => node.status === 'failed' || Boolean(node.error?.trim()));
  const showDesignerSignalChart = !designerRunHasErrors && workflowRun?.status === 'completed';
  const designerSignalChartData = designerSignalChart?.chart;
  const designerSignalChartIsAvailable =
    (designerSignalChartData?.chartType as string | undefined) === 'candles_with_markers';

  const designerRunDebugPanel = (
    <div className={styles.designerDebugPanel}>
      {!workflowRun ? (
        <div className={styles.empty}>Run the workflow to inspect node input, output, and errors here.</div>
      ) : (
        <>
          {selectedDesignerRunNode ? (
            <div className={styles.designerDebugGrid}>
              <section className={styles.designerDebugSection}>
                <h4>Input</h4>
                <div className={clsx(styles.previewBlock, styles.designerDebugPreview)}>
                  <pre>{formatJson(selectedDesignerRunNode.inputs)}</pre>
                </div>
              </section>
              <section className={styles.designerDebugSection}>
                <h4>Output</h4>
                <div className={clsx(styles.previewBlock, styles.designerDebugPreview)}>
                  <pre>{formatJson(selectedDesignerRunNode.output)}</pre>
                </div>
              </section>
              <section className={styles.designerDebugSection}>
                <div className={styles.designerDebugSectionHeader}>
                  <h4>
                    {showDesignerSignalChart
                      ? `K-line Signals · ${workflowDraft?.executionProfile.timeframe ?? '—'}`
                      : 'Error Log'}
                  </h4>
                  {!showDesignerSignalChart ? (
                    <button
                      type="button"
                      className={styles.compactEditButton}
                      onClick={() => void openWorkflowDebugAgent()}
                      disabled={!workflowDraft || agentBusy}
                    >
                      AI Debug <CreditCostMark estimateKey="workflow_ai_debug" estimates={studioCloudConfig?.creditEstimates} />
                    </button>
                  ) : null}
                </div>
                {showDesignerSignalChart ? (
                  designerSignalChartIsAvailable ? (
                    <ArtifactCandlesChart
                      bars={Array.isArray(designerSignalChartData?.bars) ? (designerSignalChartData.bars as ArtifactChartBar[]) : []}
                      markers={Array.isArray(designerSignalChartData?.markers) ? (designerSignalChartData.markers as ArtifactChartMarker[]) : []}
                    />
                  ) : (
                    <div className={clsx(styles.previewBlock, styles.designerDebugPreview)}>
                      <pre>{designerSignalChartLoading ? 'Loading K-line data...' : 'No K-line signal data available.'}</pre>
                    </div>
                  )
                ) : (
                  <div
                    className={clsx(
                      styles.previewBlock,
                      styles.designerDebugPreview,
                      selectedDesignerRunNode.error && styles.designerDebugErrorPreview
                    )}
                  >
                    <pre>{selectedDesignerRunNode.error ?? 'No error'}</pre>
                  </div>
                )}
              </section>
            </div>
          ) : (
            <div className={styles.empty}>Select an executed node to inspect its run detail.</div>
          )}
        </>
      )}
    </div>
  );

  const designerCanvas = workflowDraft ? (
    <div className={styles.canvasCard}>
      <div className={styles.sectionHeader}>
        <div>
          <div className={styles.sectionEyebrow}>Graph Editor</div>
        </div>
        <div className={styles.cardActions}>
          <button type="button" className={styles.secondaryButton} onClick={openWorkflowVersionsModal} disabled={!selectedWorkflowId}>
            Versions
          </button>
          <div className={styles.versionStatus}>
            <strong>V{workflowDetail?.versionNumber ?? '—'}</strong>
            <span className={styles.badge}>{workflowDetail?.isActiveVersion === false ? 'loaded' : 'active'}</span>
            {workflowDetail?.latestVersionNumber && workflowDetail.latestVersionNumber !== workflowDetail.versionNumber ? (
              <span>Latest V{workflowDetail.latestVersionNumber}</span>
            ) : null}
            <span>{formatTime(workflowDetail?.updatedAt)}</span>
          </div>
          <button type="button" className={styles.secondaryButton} onClick={openWorkflowSourceModal}>
            Edit
          </button>
          <button
            type="button"
            className={styles.secondaryButton}
            onClick={() => {
              if (!workflowDraft) {
                return;
              }
              void applyDesignerPatch({
                operation: 'set_node_positions',
                positions: autoLayoutPositions(workflowDraft.nodes)
              });
            }}
          >
            Auto Layout
          </button>
          <details ref={runMenuRef} className={styles.runMenu} open={isRunMenuOpen}>
            <summary
              className={styles.secondaryButton}
              onClick={(event) => {
                event.preventDefault();
                setIsRunMenuOpen((current) => !current);
              }}
            >
              {runningWorkflow ? 'Queueing...' : 'RUN'}
            </summary>
            <div className={styles.runMenuItems}>
              <button type="button" onClick={handleRunWorkflow} disabled={runningWorkflow || !selectedWorkflowId}>
                Run Workflow
              </button>
              <button type="button" onClick={openBacktestModalForWorkflow} disabled={!selectedWorkflowId}>
                Run Backtest <CreditCostMark estimateKey="backtest_run" estimates={studioCloudConfig?.creditEstimates} />
              </button>
              <button type="button" onClick={openSimulationModalForWorkflow} disabled={!selectedWorkflowId}>
                Run Simulation <CreditCostMark estimateKey="simulation_run" estimates={studioCloudConfig?.creditEstimates} />
              </button>
            </div>
          </details>
          <button
            type="button"
            className={clsx(styles.secondaryButton, isWorkflowDesignerDirty && styles.saveWorkflowDirtyButton)}
            onClick={openWorkflowSaveNotesModal}
            disabled={savingWorkflow || !workflowDraft || !isWorkflowDesignerDirty}
          >
            {savingWorkflow ? 'Saving...' : 'Save Workflow'}
          </button>
          <button
            type="button"
            className={styles.panelToggle}
            onClick={() => setIsRuntimeConfigExpanded((current) => !current)}
            aria-expanded={isRuntimeConfigExpanded}
            title={isRuntimeConfigExpanded ? 'Hide spec config' : 'Show spec config'}
          >
            {isRuntimeConfigExpanded ? 'v' : '^'}
          </button>
        </div>
      </div>
      {isRuntimeConfigExpanded ? (
        <div className={styles.configStrip}>
          {runtimeConfigCards.map((item) => (
            <div key={item.kind} className={styles.configBlockCard}>
              <div className={styles.configBlockHeader}>
                <div>
                  <div className={styles.sectionEyebrow}>{item.eyebrow}</div>
                  <h4 className={styles.configBlockTitle}>{item.title}</h4>
                </div>
                <button type="button" className={styles.compactEditButton} onClick={() => void openSpecEditor(item.kind)}>
                  Edit
                </button>
              </div>
              <div className={styles.configBlockList}>
                {item.summary.map((line) => (
                  <span key={line} className={line.startsWith('Template:') ? styles.configTemplateLine : undefined}>{line}</span>
                ))}
              </div>
            </div>
          ))}
        </div>
      ) : null}
      <div
        className={clsx(
          styles.canvasLayout,
          isRegistryCollapsed && styles.canvasLayoutRegistryCollapsed,
          isNodeDetailCollapsed && styles.canvasLayoutDetailCollapsed,
          isRegistryCollapsed && isNodeDetailCollapsed && styles.canvasLayoutBothCollapsed,
          isDesignerFullscreen && styles.canvasLayoutFullscreen
        )}
      >
        <div className={clsx(styles.registryRail, isRegistryCollapsed && styles.sidePanelCollapsed)}>
          <div className={styles.panelHeader}>
            {!isRegistryCollapsed ? <div className={styles.registryTitle}>Node Registry</div> : null}
            <button
              type="button"
              className={styles.panelToggle}
              onClick={() => setIsRegistryCollapsed((current) => !current)}
            >
              {isRegistryCollapsed ? '>>' : '<<'}
            </button>
          </div>
          {!isRegistryCollapsed ? (
            <div className={styles.registryList}>
              {groupedNodeRegistry.map((group) => (
                <div key={group.category} className={styles.registryGroup}>
                  <div className={styles.registryGroupHeader}>{group.categoryLabel}</div>
                  <div className={styles.registryGroupList}>
                    {group.items.map((definition) => {
                      const title = translateText(definition.title, language);
                      return (
                        <div
                          key={definition.nodeType}
                          className={styles.registryItem}
                          draggable
                          onDragStart={(event) => {
                            event.dataTransfer.setData(
                              'application/strategy-studio-node',
                              JSON.stringify({ kind: 'registry', nodeType: definition.nodeType })
                            );
                          }}
                        >
                          <div className={styles.registryItemHeader}>
                            <strong>{title}</strong>
                            <button
                              type="button"
                              className={styles.iconButton}
                              onClick={() => insertRegistryNode(definition.nodeType)}
                              aria-label={language === 'zh' ? `插入 ${title}` : `Insert ${title}`}
                            >
                              +
                            </button>
                          </div>
                          <span>{definition.nodeType}</span>
                          <span>{translateText(definition.description, language)}</span>
                        </div>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          ) : null}
        </div>
        <div
          ref={flowWrapperRef}
          className={styles.workflowCanvas}
          onDragOver={(event) => event.preventDefault()}
          onDrop={handleFlowDrop}
        >
          <button
            type="button"
            className={styles.canvasFullscreenButton}
            onClick={() => {
              setIsDesignerFullscreen((current) => !current);
              window.setTimeout(() => {
                flowInstanceRef.current?.fitView({ padding: 0.12 });
              }, 80);
            }}
            aria-pressed={isDesignerFullscreen}
            title={isDesignerFullscreen ? 'Exit fullscreen' : 'Fullscreen'}
          >
            {isDesignerFullscreen ? '] [' : '[  ]'}
          </button>
          <ReactFlow
            nodes={flowNodes.map((node) => ({
              ...node,
              selected: selectedEditorNodeId === node.id,
              data: {
                ...node.data,
                label: renderFlowLabel(node)
              }
            }))}
            edges={flowEdges}
            onInit={((instance: unknown) => {
              flowInstanceRef.current = instance as ReactFlowInstance;
            }) as never}
            onNodesChange={handleFlowNodesChange}
            onConnect={handleFlowConnect}
            onNodeClick={(_event: unknown, node: ReactFlowNode<FlowNodeData>) => selectWorkflowNode(node.id)}
            connectionLineType={ConnectionLineType.SmoothStep}
            defaultEdgeOptions={{
              type: 'smoothstep',
              animated: false,
              markerEnd: { type: MarkerType.ArrowClosed }
            }}
            className={styles.reactFlowPane}
          >
            <Background gap={24} size={1} />
            <Controls />
          </ReactFlow>
        </div>
        <div className={clsx(styles.nodeDetailPanel, isNodeDetailCollapsed && styles.sidePanelCollapsed)}>
          <div className={styles.panelHeader}>
            {!isNodeDetailCollapsed ? (
              <div>
                <div className={styles.sectionEyebrow}>Node Detail</div>
                <h3 className={styles.sectionTitle}>{selectedEditorNode?.title ?? 'Select a node'}</h3>
              </div>
            ) : null}
            <button
              type="button"
              className={styles.panelToggle}
              onClick={() => setIsNodeDetailCollapsed((current) => !current)}
            >
              {isNodeDetailCollapsed ? '>>' : '<<'}
            </button>
          </div>
          {!isNodeDetailCollapsed ? (
            <>
              {selectedEditorNode ? (
                <>
                  <div className={styles.metaRow}>
                    <span>{selectedEditorNode.type}</span>
                    <span>{selectedEditorNodeDefinition?.category ?? 'uncategorized'}</span>
                    <span>{selectedEditorNode.enabled ? 'enabled' : 'disabled'}</span>
                  </div>
                  <div className={styles.nodeIdDisplay}>
                    <span>Node ID</span>
                    <code>{selectedEditorNode.nodeId}</code>
                  </div>
                  <div className={styles.configList} aria-label="Node config properties">
                    {renderConfigRows(selectedEditorNode.config ?? {})}
                  </div>
                  {renderSignalRuleEngineValidationPanel()}
                </>
              ) : (
                <div className={styles.empty}>Select a node from the canvas.</div>
              )}
              <div className={styles.edgeEditor}>
                <div className={styles.edgeHeader}>
                  <div className={styles.sectionEyebrow}>Edges</div>
                  <button
                    type="button"
                    className={styles.configAddButton}
                    onClick={() => setIsEdgeAddModalOpen(true)}
                    aria-label="Add edge"
                    title="Add edge"
                  >
                    +
                  </button>
                </div>
                <div className={styles.edgeList}>
                  {workflowDraft.edges.map((edge, index) => (
                    <div key={`${edge.fromNodeId}-${edge.toNodeId}-${edge.toInputKey}-${index}`} className={styles.edgeItem}>
                      <div>
                        <strong>{edge.fromNodeId}</strong>
                        <span>
                          {edge.fromPath || DEFAULT_EDGE_PATH} {'->'} {edge.toNodeId}.{edge.toInputKey}
                        </span>
                      </div>
                      <button
                        type="button"
                        className={styles.edgeRemoveButton}
                        onClick={() => handleDeleteEdge(index)}
                        aria-label={`Remove edge ${edge.fromNodeId} to ${edge.toNodeId}`}
                        title="Remove edge"
                      >
                        X
                      </button>
                    </div>
                  ))}
                  {!workflowDraft.edges.length ? <div className={styles.empty}>No edges configured.</div> : null}
                </div>
              </div>
            </>
          ) : null}
        </div>
        {configAddDraft ? (
          <div className={styles.modalOverlay} role="presentation" onClick={configAddModalDismiss.handleBackdropClick}>
            <div className={clsx(styles.modalCard, styles.compactModalCard)} role="dialog" aria-modal="true" aria-label="Add config property">
              <div className={styles.sectionHeader}>
                <div>
                  <div className={styles.sectionEyebrow}>Config</div>
                  <h3 className={styles.sectionTitle}>Add Property</h3>
                </div>
                <button type="button" className={styles.panelToggle} onClick={() => setConfigAddDraft(null)} aria-label="Close">
                  X
                </button>
              </div>
              <div className={styles.formGrid}>
                {(() => {
                  const parentValue = getConfigValueAtPath(selectedEditorNode?.config ?? {}, configAddDraft.parentPath);
                  const existingKeys = parentValue && typeof parentValue === 'object' && !Array.isArray(parentValue)
                    ? new Set(Object.keys(parentValue as Record<string, unknown>))
                    : new Set<string>();
                  const keyOptions = getConfigKeyOptions(selectedEditorNodeDefinition, configAddDraft.parentPath, parentValue)
                    .filter((option) => !existingKeys.has(option));
                  const keyDatalistId = `config-key-options-${configAddDraft.parentPath.join('-') || 'root'}`;
                  if (Array.isArray(parentValue)) {
                    return (
                      <input className={styles.formInput} value="array item" disabled aria-label="Array item" />
                    );
                  }
                  if (keyOptions.length > 0 && keyOptions.length <= 8) {
                    return (
                      <select
                        className={styles.formInput}
                        value={configAddDraft.key}
                        onChange={(event) => {
                          const nextKey = event.target.value;
                          const nextValue = defaultConfigAddValueForKey(selectedEditorNodeDefinition, configAddDraft.parentPath, nextKey, parentValue);
                          setConfigAddDraft((current) => current ? { ...current, key: nextKey, value: nextValue } : current);
                        }}
                        autoFocus
                      >
                        <option value="">Property key</option>
                        {keyOptions.map((option) => (
                          <option key={option} value={option}>
                            {option}
                          </option>
                        ))}
                      </select>
                    );
                  }
                  return (
                    <>
                      <input
                        className={styles.formInput}
                        value={configAddDraft.key}
                        list={keyOptions.length > 8 ? keyDatalistId : undefined}
                        onChange={(event) => {
                          const nextKey = event.target.value;
                          const nextValue = defaultConfigAddValueForKey(selectedEditorNodeDefinition, configAddDraft.parentPath, nextKey, parentValue);
                          setConfigAddDraft((current) => current ? { ...current, key: nextKey, value: nextValue } : current);
                        }}
                        placeholder="Property key"
                        autoFocus
                      />
                      {keyOptions.length > 8 ? (
                        <datalist id={keyDatalistId}>
                          {keyOptions.map((option) => (
                            <option key={option} value={option} />
                          ))}
                        </datalist>
                      ) : null}
                    </>
                  );
                })()}
                {(() => {
                  const parentValue = getConfigValueAtPath(selectedEditorNode?.config ?? {}, configAddDraft.parentPath);
                  const valuePath = Array.isArray(parentValue)
                    ? [...configAddDraft.parentPath, 0]
                    : [...configAddDraft.parentPath, configAddDraft.key.trim()];
                  const valueOptions = configAddDraft.key.trim() || Array.isArray(parentValue)
                    ? getConfigValueOptions(selectedEditorNodeDefinition, valuePath, configAddDraft.value)
                    : [];
                  const valueDatalistId = `config-add-value-options-${valuePath.join('-') || 'root'}`;
                  if (valueOptions.length > 0 && valueOptions.length <= 8) {
                    return (
                      <select
                        className={styles.formInput}
                        value={configAddDraft.value}
                        onChange={(event) => setConfigAddDraft((current) => current ? { ...current, value: event.target.value } : current)}
                      >
                        <option value="">Value</option>
                        {valueOptions.map((option) => (
                          <option key={optionToInputValue(option)} value={optionToInputValue(option)}>
                            {optionToInputValue(option)}
                          </option>
                        ))}
                      </select>
                    );
                  }
                  return (
                    <>
                      <input
                        className={styles.formInput}
                        value={configAddDraft.value}
                        list={valueOptions.length > 8 ? valueDatalistId : undefined}
                        onChange={(event) => setConfigAddDraft((current) => current ? { ...current, value: event.target.value } : current)}
                        onKeyDown={(event) => {
                          if (event.key === 'Enter') {
                            event.preventDefault();
                            commitConfigAddDraft();
                          }
                        }}
                        placeholder="Value"
                      />
                      {valueOptions.length > 8 ? (
                        <datalist id={valueDatalistId}>
                          {valueOptions.map((option) => (
                            <option key={optionToInputValue(option)} value={optionToInputValue(option)} />
                          ))}
                        </datalist>
                      ) : null}
                    </>
                  );
                })()}
              </div>
              <div className={styles.cardActions}>
                <button type="button" className={styles.primaryButton} onClick={commitConfigAddDraft}>
                  Add
                </button>
                <button type="button" className={styles.secondaryButton} onClick={() => setConfigAddDraft(null)}>
                  Cancel
                </button>
              </div>
            </div>
          </div>
        ) : null}
        {isEdgeAddModalOpen ? (
          <div className={styles.modalOverlay} role="presentation" onClick={edgeAddModalDismiss.handleBackdropClick}>
            <div className={clsx(styles.modalCard, styles.compactModalCard)} role="dialog" aria-modal="true" aria-label="Add edge">
              <div className={styles.sectionHeader}>
                <div>
                  <div className={styles.sectionEyebrow}>Edges</div>
                  <h3 className={styles.sectionTitle}>Add Edge</h3>
                </div>
                <button type="button" className={styles.panelToggle} onClick={() => setIsEdgeAddModalOpen(false)} aria-label="Close">
                  X
                </button>
              </div>
              <div className={styles.formGrid}>
                <select
                  className={styles.formInput}
                  value={edgeDraft.fromNodeId}
                  onChange={(event) => setEdgeDraft((current) => ({ ...current, fromNodeId: event.target.value }))}
                >
                  <option value="">From node</option>
                  {workflowDraft.nodes.map((node) => (
                    <option key={node.nodeId} value={node.nodeId}>
                      {node.nodeId}
                    </option>
                  ))}
                </select>
                <select
                  className={styles.formInput}
                  value={edgeDraft.toNodeId}
                  onChange={(event) => setEdgeDraft((current) => ({ ...current, toNodeId: event.target.value }))}
                >
                  <option value="">To node</option>
                  {workflowDraft.nodes.map((node) => (
                    <option key={node.nodeId} value={node.nodeId}>
                      {node.nodeId}
                    </option>
                  ))}
                </select>
                <input
                  className={styles.formInput}
                  value={edgeDraft.toInputKey}
                  onChange={(event) => setEdgeDraft((current) => ({ ...current, toInputKey: event.target.value }))}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter') {
                      event.preventDefault();
                      handleAddEdge();
                    }
                  }}
                  placeholder="Target input key"
                />
                <input
                  className={styles.formInput}
                  value={edgeDraft.fromPath}
                  onChange={(event) => setEdgeDraft((current) => ({ ...current, fromPath: event.target.value }))}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter') {
                      event.preventDefault();
                      handleAddEdge();
                    }
                  }}
                  placeholder="Source path"
                />
              </div>
              <div className={styles.cardActions}>
                <button type="button" className={styles.primaryButton} onClick={handleAddEdge}>
                  Add Edge
                </button>
                <button type="button" className={styles.secondaryButton} onClick={() => setIsEdgeAddModalOpen(false)}>
                  Cancel
                </button>
              </div>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  ) : (
    <div className={styles.empty}>No workflow selected.</div>
  );

  const workflowDetailView = loadingWorkflowDetail ? (
    <section className={styles.detailPane}>
      <div className={styles.detailHeader}>
        <div>
          <div className={styles.sectionEyebrow}>Workflow Detail</div>
          <h2 className={styles.detailTitle}>Loading workflow...</h2>
        </div>
      </div>
      <div className={styles.loadingState}>Loading workflow detail...</div>
    </section>
  ) : (
    <section className={styles.detailPane}>
      <div className={styles.detailHeader}>
        <div>
          <div className={styles.sectionEyebrow}>Workflow Detail</div>
          <div className={styles.titleWithToggle}>
            <h2 className={styles.detailTitle}>{workflowDraft?.name ?? 'Workflow'}</h2>
            <button
              type="button"
              className={styles.panelToggle}
              onClick={() => setIsWorkflowSummaryExpanded((current) => !current)}
              aria-expanded={isWorkflowSummaryExpanded}
              title={isWorkflowSummaryExpanded ? 'Hide workflow details' : 'Show workflow details'}
            >
              {isWorkflowSummaryExpanded ? 'v' : '^'}
            </button>
          </div>
        </div>
        <div className={styles.tabRow}>
          {WORKFLOW_TABS.map((item) => (
            <button
              key={item.key}
              type="button"
              className={clsx(styles.tabButton, detailTab === item.key && styles.tabButtonActive)}
              onClick={() => switchDetailTab(item.key)}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>

      {isWorkflowSummaryExpanded ? (
      <div className={styles.workflowMetaPanel}>
        {true ? (
          <div className={styles.compactMetaStack}>
            <div className={styles.compactMetaLine}>
              <span className={styles.compactMetaLabel}>Symbol</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.executionProfile.symbol ?? '—'}</strong>
              <span className={styles.compactMetaLabel}>Timeframe</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.executionProfile.timeframe ?? '—'}</strong>
              <span className={styles.compactMetaLabel}>Duration</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.executionProfile.duration ?? '—'}</strong>
              <span className={styles.compactMetaLabel}>Mode</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.executionProfile.mode ?? '—'}</strong>
            </div>
            <div className={styles.compactMetaLine}>
              <span className={styles.compactMetaLabel}>Asset Family</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.workflowConfig?.assetFamily ?? '—'}</strong>
              <span className={styles.compactMetaLabel}>Timezone</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.workflowConfig?.timezone ?? workflowDraft?.executionProfile.timezone ?? '—'}</strong>
              <span className={styles.compactMetaLabel}>Position Scope</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.workflowConfig?.positionScope ?? '—'}</strong>
            </div>
            <div className={styles.compactMetaLine}>
              <span className={styles.compactMetaLabel}>Universe</span>
              <strong className={styles.compactMetaValue}>{(workflowDraft?.universeSpec?.symbols ?? []).join(', ') || '—'}</strong>
              <span className={styles.compactMetaLabel}>Instrument</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.universeSpec?.instrumentType ?? '—'}</strong>
              <span className={styles.compactMetaLabel}>Exchange</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.universeSpec?.exchange ?? '—'}</strong>
              <span className={styles.compactMetaLabel}>Currency</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.universeSpec?.currency ?? '—'}</strong>
            </div>
            <div className={styles.compactMetaLine}>
              <span className={styles.compactMetaLabel}>Description</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.description ?? '—'}</strong>
            </div>
            <div className={styles.compactMetaLine}>
              <span className={styles.compactMetaLabel}>Preview</span>
              <strong className={styles.compactMetaValue}>{String(workflowDraft?.workflowConfig?.previewSupported ?? true)}</strong>
              <span className={styles.compactMetaLabel}>Simulation</span>
              <strong className={styles.compactMetaValue}>{String(workflowDraft?.workflowConfig?.simulationSupported ?? true)}</strong>
              <span className={styles.compactMetaLabel}>Notes</span>
              <strong className={styles.compactMetaValue}>{String(workflowDraft?.metadata?.notes ?? '—')}</strong>
            </div>
            <div className={styles.compactMetaLine}>
              <span className={styles.compactMetaLabel}>Package</span>
              <strong className={styles.compactMetaValue}>{workflowDraft?.packageBinding?.packageKey ?? '—'}</strong>
            </div>
          </div>
        ) : (
          <div className={styles.formGrid}>
            <input
              className={styles.formInput}
              value={workflowDraft?.name ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  name: event.target.value
                }))
              }
              placeholder="Workflow name"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.description ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  description: event.target.value
                }))
              }
              placeholder="Workflow description"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.category ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  category: event.target.value
                }))
              }
              placeholder="Category"
            />
            <input
              className={styles.formInput}
              value={(workflowDraft?.tags ?? []).join(', ')}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  tags: event.target.value
                    .split(',')
                    .map((item) => item.trim())
                    .filter(Boolean)
                }))
              }
              placeholder="Tags"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.executionProfile.symbol ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  executionProfile: {
                    ...current.executionProfile,
                    symbol: event.target.value
                  },
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    symbols: event.target.value.trim() ? [event.target.value.trim().toUpperCase()] : []
                  }
                }))
              }
              placeholder="Primary symbol"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.executionProfile.timeframe ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  executionProfile: {
                    ...current.executionProfile,
                    timeframe: event.target.value
                  },
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    primaryTimeframe: event.target.value
                  }
                }))
              }
              placeholder="Timeframe"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.executionProfile.duration ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  executionProfile: {
                    ...current.executionProfile,
                    duration: event.target.value
                  }
                }))
              }
              placeholder="Duration"
            />
            <select
              className={styles.formInput}
              value={workflowDraft?.workflowConfig?.runtimeMode ?? workflowDraft?.executionProfile.mode ?? 'research'}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  executionProfile: {
                    ...current.executionProfile,
                    mode: event.target.value as StudioWorkflowDefinition['executionProfile']['mode']
                  },
                  workflowConfig: {
                    ...(current.workflowConfig ?? {}),
                    runtimeMode: event.target.value as StudioWorkflowDefinition['executionProfile']['mode'],
                    liveTradingEnabled: false
                  }
                }))
              }
            >
              {RUNTIME_MODE_OPTIONS.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
            <input
              className={styles.formInput}
              value={workflowDraft?.workflowConfig?.assetFamily ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  workflowConfig: {
                    ...(current.workflowConfig ?? {}),
                    assetFamily: event.target.value
                  }
                }))
              }
              placeholder="Asset family"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.workflowConfig?.timezone ?? workflowDraft?.executionProfile.timezone ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  executionProfile: {
                    ...current.executionProfile,
                    timezone: event.target.value
                  },
                  workflowConfig: {
                    ...(current.workflowConfig ?? {}),
                    timezone: event.target.value
                  }
                }))
              }
              placeholder="Timezone"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.workflowConfig?.positionScope ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  workflowConfig: {
                    ...(current.workflowConfig ?? {}),
                    positionScope: event.target.value
                  }
                }))
              }
              placeholder="Position scope"
            />
            <input
              className={styles.formInput}
              value={(workflowDraft?.universeSpec?.symbols ?? []).join(', ')}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    symbols: event.target.value
                      .split(',')
                      .map((item) => item.trim().toUpperCase())
                      .filter(Boolean)
                  }
                }))
              }
              placeholder="Universe symbols"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.universeSpec?.instrumentType ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    instrumentType: event.target.value
                  }
                }))
              }
              placeholder="Instrument type"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.universeSpec?.exchange ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    exchange: event.target.value
                  }
                }))
              }
              placeholder="Exchange"
            />
            <input
              className={styles.formInput}
              value={workflowDraft?.universeSpec?.currency ?? ''}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  universeSpec: {
                    ...(current.universeSpec ?? { symbols: [] }),
                    currency: event.target.value
                  }
                }))
              }
              placeholder="Currency"
            />
            <input
              className={styles.formInput}
              value={String(workflowDraft?.metadata?.notes ?? '')}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  metadata: {
                    ...(current.metadata ?? {}),
                    notes: event.target.value
                  }
                }))
              }
              placeholder="Notes"
            />
            <select
              className={styles.formInput}
              value={String(workflowDraft?.workflowConfig?.previewSupported ?? true)}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  workflowConfig: {
                    ...(current.workflowConfig ?? {}),
                    previewSupported: event.target.value === 'true'
                  }
                }))
              }
            >
              <option value="true">Preview enabled</option>
              <option value="false">Preview disabled</option>
            </select>
            <select
              className={styles.formInput}
              value={String(workflowDraft?.workflowConfig?.simulationSupported ?? true)}
              onChange={(event) =>
                updateWorkflowDraft((current) => ({
                  ...current,
                  workflowConfig: {
                    ...(current.workflowConfig ?? {}),
                    simulationSupported: event.target.value === 'true'
                  }
                }))
              }
            >
              <option value="true">Simulation enabled</option>
              <option value="false">Simulation disabled</option>
            </select>
          </div>
        )}
        <div className={styles.cardActions}>
          <button
            type="button"
            className={styles.secondaryButton}
            onClick={() => {
              noteCreditConsumption();
              openAgentDialog('modify-workflow');
            }}
            disabled={!workflowDraft || agentBusy}
          >
            Modify In Agent <CreditCostMark estimateKey="workflow_ai_modify" estimates={studioCloudConfig?.creditEstimates} />
          </button>
          <button
            type="button"
            className={styles.secondaryButton}
            onClick={openWorkflowMetadataModal}
            disabled={savingWorkflow || !workflowDraft}
          >
            Edit
          </button>
          <button
            type="button"
            className={clsx(styles.secondaryButton, styles.deleteWorkflowButton)}
            onClick={openWorkflowDeleteConfirm}
            disabled={!selectedWorkflowId || deletingWorkflowId === selectedWorkflowId}
          >
            {deletingWorkflowId === selectedWorkflowId ? 'Deleting...' : 'Delete'}
          </button>
        </div>
      </div>
      ) : null}

      {detailTab === 'designer' ? (
        <div className={clsx(styles.designerSurface, isDesignerFullscreen && styles.designerSurfaceFullscreen)}>
          {designerCanvas}
          {designerRunDebugPanel}
        </div>
      ) : null}
      {detailTab === 'backtests' ? <div className={styles.card}>{relatedBacktestsPanel}</div> : null}
      {detailTab === 'simulations' ? <div className={styles.card}>{relatedSimulationsPanel}</div> : null}
      {runtimeRulesFixModalView}
      {specEditorModal}
      {detailTab === 'stage-jobs' ? (
        <div className={styles.stageGrid}>
          <article className={styles.card}>
            <div className={styles.sectionHeader}>
              <div>
                <div className={styles.sectionEyebrow}>Stage List</div>
                <h3 className={styles.sectionTitle}>Execution Stages</h3>
              </div>
            </div>
            <div className={styles.workflowList}>
              {STAGE_ITEMS.map((stage) => {
                const state = stageJobs[stage.id];
                return (
                  <button
                    key={stage.id}
                    type="button"
                    className={clsx(styles.workflowItem, selectedStageId === stage.id && styles.workflowItemActive)}
                    onClick={() => setSelectedStageId(stage.id)}
                  >
                    <strong>{stage.label}</strong>
                    <span>{stage.hint}</span>
                    <span>{state?.status ?? 'idle'}</span>
                  </button>
                );
              })}
            </div>
          </article>
          <article className={styles.card}>
            <div className={styles.sectionHeader}>
              <div>
                <div className={styles.sectionEyebrow}>Stage Detail</div>
                <h3 className={styles.sectionTitle}>{STAGE_ITEMS.find((item) => item.id === selectedStageId)?.label ?? 'Stage'}</h3>
              </div>
              <span className={styles.badge}>{selectedStageState?.status ?? 'idle'}</span>
            </div>
            <p className={styles.cardText}>
              {STAGE_ITEMS.find((item) => item.id === selectedStageId)?.hint ?? 'Select a stage to inspect its latest execution.'}
            </p>
            <div className={styles.cardActions}>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={() => void handleStartStageJob(selectedStageId, 'collect')}
                disabled={runningStageKey === `${selectedStageId}:collect`}
              >
                {runningStageKey === `${selectedStageId}:collect` ? 'Collecting...' : 'Collect'}
              </button>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={() => void handleStartStageJob(selectedStageId, 'analyze')}
                disabled={runningStageKey === `${selectedStageId}:analyze`}
              >
                {runningStageKey === `${selectedStageId}:analyze` ? 'Analyzing...' : 'Analyze'}
              </button>
            </div>
            {selectedStageState ? (
              <>
                <div className={styles.dataList}>
                  <div className={styles.dataRow}><span>Job ID</span><strong>{selectedStageState.jobId}</strong></div>
                  <div className={styles.dataRow}><span>Action</span><strong>{selectedStageState.action}</strong></div>
                  <div className={styles.dataRow}><span>Started</span><strong>{formatTime(selectedStageState.startedAt)}</strong></div>
                  <div className={styles.dataRow}><span>Finished</span><strong>{formatTime(selectedStageState.finishedAt)}</strong></div>
                </div>
                {selectedStageState.result?.logs?.length ? (
                  <div className={styles.timelineList}>
                    {selectedStageState.result.logs.map((log, index) => (
                      <div key={`${log.phase}-${index}`} className={styles.timelineItem}>
                        <strong>{log.phase}</strong>
                        <span>{log.level ?? 'info'}</span>
                        <span>{log.message}</span>
                      </div>
                    ))}
                  </div>
                ) : null}
                <div className={styles.previewBlock}>
                  <pre>{JSON.stringify(selectedStageState.result ?? { error: selectedStageState.error }, null, 2)}</pre>
                </div>
              </>
            ) : (
              <div className={styles.empty}>Run collect or analyze to create the first stage job record.</div>
            )}
          </article>
        </div>
      ) : null}
      {detailTab === 'checks' ? (
        <div className={styles.checksStack}>
          <section className={styles.checkSection}>
            <div className={styles.sectionHeader}>
              <div>
                <div className={styles.sectionEyebrow}>Validation</div>
                <h3 className={styles.sectionTitle}>Diagnostics</h3>
              </div>
              <span className={styles.badge}>{validationResult ? (validationResult.ok ? 'valid' : 'issues') : 'idle'}</span>
            </div>
            {validationResult ? (
              <div className={styles.timelineList}>
                {validationResult.issues.map((issue, index) => (
                  <div key={`${issue.path}-${index}`} className={styles.timelineItem}>
                    <strong>{issue.severity}</strong>
                    <span>{issue.path}</span>
                    <span>{issue.message}</span>
                  </div>
                ))}
                {!validationResult.issues.length ? <div className={styles.empty}>No validation issues.</div> : null}
              </div>
            ) : (
              <div className={styles.empty}>Run validation to inspect workflow diagnostics.</div>
            )}
          </section>
          <section className={styles.checkSection}>
            <div className={styles.sectionHeader}>
              <div>
                <div className={styles.sectionEyebrow}>Bindings</div>
                <h3 className={styles.sectionTitle}>Resolved Inputs</h3>
              </div>
            </div>
            {bindingResolution ? (
              <div className={styles.previewBlock}>
                <pre>{JSON.stringify(bindingResolution.items, null, 2)}</pre>
              </div>
            ) : (
              <div className={styles.empty}>Resolve bindings to inspect the node input map.</div>
            )}
          </section>
        </div>
      ) : null}
      {detailTab === 'runs' ? (
        <div className={styles.detailGrid}>
          <div className={styles.card}>
            <div className={styles.sectionHeader}>
              <div>
                <div className={styles.sectionEyebrow}>Async Runs</div>
                <h3 className={styles.sectionTitle}>Workflow Runs</h3>
              </div>
              <span className={styles.badge}>{workflowRun?.status ?? 'idle'}</span>
            </div>
            {workflowRuns.length ? (
              <div className={styles.workflowList}>
                {workflowRuns.map((run) => (
                  <button
                    key={run.runId}
                    type="button"
                    className={clsx(styles.workflowItem, workflowRun?.runId === run.runId && styles.workflowItemActive)}
                    onClick={() => setWorkflowRun(run)}
                  >
                    <strong>{run.runId}</strong>
                    <span>{formatTime(run.startedAt)}</span>
                  </button>
                ))}
              </div>
            ) : (
              <div className={styles.empty}>Run a workflow to create the first run record.</div>
            )}
          </div>
          <div className={styles.card}>
            <div className={styles.sectionHeader}>
              <div>
                <div className={styles.sectionEyebrow}>Artifacts</div>
                <h3 className={styles.sectionTitle}>Node Outputs</h3>
              </div>
              <span className={styles.badge}>{selectedRunNodeId ?? 'No node'}</span>
            </div>
            <div className={styles.nodePillRow}>
              {(workflowDraft?.nodes ?? []).map((node) => {
                const nodeRun = runNodes.find((item) => item.nodeId === node.nodeId);
                return (
                <button
                  key={node.nodeId}
                  type="button"
                  className={clsx(styles.nodePill, selectedRunNodeId === node.nodeId && styles.nodePillActive)}
                  onClick={() => selectWorkflowNode(node.nodeId)}
                  title={nodeRun?.status ?? 'not executed'}
                >
                  {node.nodeId}
                  {nodeRun?.status ? <span className={styles.nodePillStatus}>{nodeRun.status}</span> : null}
                </button>
                );
              })}
            </div>
            {artifactPreview ? (
              <>
                <div className={styles.previewBlock}>
                  <pre>{JSON.stringify(artifactPreview.preview, null, 2)}</pre>
                </div>
                {artifactPage?.rows.length ? (
                  <div className={styles.tableWrap}>
                    <table className={styles.dataTable}>
                      <thead>
                        <tr>
                          {artifactPage.columns.map((column) => (
                            <th key={column}>{column}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {artifactPage.rows.slice(0, 6).map((row, rowIndex) => (
                          <tr key={rowIndex}>
                            {artifactPage.columns.map((column) => (
                              <td key={`${rowIndex}-${column}`}>
                                {typeof row[column] === 'object' ? JSON.stringify(row[column]) : String(row[column] ?? '')}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
                {artifactChart?.chart ? (
                  <div className={styles.previewBlock}>
                    {(artifactChart.chart.chartType as string | undefined) === 'candles_with_markers'
                      ? (() => {
                          const bars = Array.isArray(artifactChart.chart.bars)
                            ? (artifactChart.chart.bars as ArtifactChartBar[])
                            : [];
                          const offsetRaw = Number(artifactChart.chart.offset ?? artifactChartOffset);
                          const offset = Number.isFinite(offsetRaw) ? offsetRaw : artifactChartOffset;
                          const totalRaw = Number(artifactChart.chart.total ?? 0);
                          const total = Number.isFinite(totalRaw) ? totalRaw : 0;
                          const canLoadEarlier = offset > 0;
                          const canLoadLater = total <= 0 || offset + bars.length < total;
                          return (
                            <ArtifactCandlesChart
                              bars={bars}
                              markers={Array.isArray(artifactChart.chart.markers) ? (artifactChart.chart.markers as ArtifactChartMarker[]) : []}
                              onLoadEarlier={
                                canLoadEarlier
                                  ? () => setArtifactChartOffset(Math.max(0, offset - ARTIFACT_CHART_WINDOW_SIZE))
                                  : undefined
                              }
                              onLoadLater={
                                canLoadLater
                                  ? () => setArtifactChartOffset(offset + Math.max(bars.length, ARTIFACT_CHART_WINDOW_SIZE))
                                  : undefined
                              }
                            />
                          );
                        })()
                      : null}
                    <pre>{JSON.stringify(artifactChart.chart, null, 2)}</pre>
                  </div>
                ) : null}
              </>
            ) : (
              <div className={styles.empty}>Select a run node to inspect artifacts.</div>
            )}
          </div>
          <div className={styles.card}>
            <div className={styles.sectionHeader}>
              <div>
                <div className={styles.sectionEyebrow}>Debug</div>
                <h3 className={styles.sectionTitle}>Single Node Debug</h3>
              </div>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={() => void openWorkflowDebugAgent()}
                disabled={!workflowDraft || agentBusy}
              >
                AI Debug <CreditCostMark estimateKey="workflow_ai_debug" estimates={studioCloudConfig?.creditEstimates} />
              </button>
            </div>
            {nodeDebugResult ? (
              <div className={styles.previewBlock}>
                <pre>{JSON.stringify(nodeDebugResult, null, 2)}</pre>
              </div>
            ) : (
              <div className={styles.empty}>Run node debug to inspect raw output.</div>
            )}
          </div>
        </div>
      ) : null}
    </section>
  );

  const workflowsWorkflowCountLabel = loadingWorkflowsWorkflows && !workflowsWorkflowItems.length
    ? '...'
    : `(${workflowsWorkflowItems.length}/${workflowsWorkflowTotal})`;
  const workflowsView = (
    <section className={clsx(styles.contentLayout, isWorkflowsWorkflowRailCollapsed && styles.contentLayoutRailCollapsed)}>
      <aside className={clsx(styles.workflowRail, isWorkflowsWorkflowRailCollapsed && styles.workflowRailCollapsed)}>
        <div className={styles.workflowRailHeader}>
          {isWorkflowsWorkflowRailCollapsed ? null : (
            <div className={styles.workflowAvailabilityTabs}>
              <button
                type="button"
                className={workflowsWorkflowAvailability === 'available' ? styles.workflowAvailabilityTabActive : undefined}
                onClick={() => setWorkflowsWorkflowAvailability('available')}
              >
                <span>Workflows</span>
              </button>
              <button
                type="button"
                className={workflowsWorkflowAvailability === 'all' ? styles.workflowAvailabilityTabActive : undefined}
                onClick={() => setWorkflowsWorkflowAvailability('all')}
              >
                <span>All</span>
              </button>
            </div>
          )}
          <button
            type="button"
            className={styles.workflowRailToggleButton}
            onClick={() => setIsWorkflowsWorkflowRailCollapsed((current) => !current)}
            aria-label={isWorkflowsWorkflowRailCollapsed ? 'Show workflow list' : 'Hide workflow list'}
            title={isWorkflowsWorkflowRailCollapsed ? 'Show workflow list' : 'Hide workflow list'}
          >
            {isWorkflowsWorkflowRailCollapsed ? '>>' : '<<'}
          </button>
        </div>
        {isWorkflowsWorkflowRailCollapsed ? null : (
          <>
            <div className={styles.workflowsSearchRow}>
              <input
                value={workflowsWorkflowSearchText}
                onChange={(event) => setWorkflowsWorkflowSearchText(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    applyWorkflowsWorkflowSearch();
                  }
                }}
                placeholder="Search workflows"
                aria-label="Search workflows"
              />
              <button
                type="button"
                className={styles.squareIconButton}
                onClick={() => applyWorkflowsWorkflowSearch()}
                aria-label="Search workflows"
                title="Search workflows"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                  <circle cx="11" cy="11" r="6" />
                  <path d="m16 16 4 4" />
                </svg>
              </button>
              <button
                type="button"
                className={styles.squareIconButton}
                onClick={() => setIsCreateWorkflowOpen(true)}
                aria-label="Create workflow"
                title="Create workflow"
              >
                <span aria-hidden="true">+</span>
              </button>
              <button
                type="button"
                className={styles.squareIconButton}
                onClick={() => {
                  noteCreditConsumption();
                  openAgentDialog('generate');
                }}
                aria-label="Create workflow with agent"
                title="Create workflow with agent"
              >
                <span className={styles.compactCreditButtonContent}>
                  <span aria-hidden="true">A</span>
                  <CreditCostMark estimateKey="workflow_ai_generate" estimates={studioCloudConfig?.creditEstimates} />
                </span>
              </button>
            </div>
            {workflowsWorkflowSearchHistory.length ? (
              <div className={styles.searchHistoryList} aria-label="Workflow search history">
                {workflowsWorkflowSearchHistory.map((historyItem) => (
                  <span key={historyItem} className={styles.searchHistoryItem}>
                    <button type="button" onClick={() => applyWorkflowsWorkflowSearch(historyItem)}>
                      {historyItem}
                    </button>
                    <button
                      type="button"
                      className={styles.searchHistoryRemove}
                      onClick={() => removeWorkflowsWorkflowSearchHistory(historyItem)}
                      aria-label={`Remove ${historyItem}`}
                    >
                      x
                    </button>
                  </span>
                ))}
              </div>
            ) : null}
            <div className={styles.workflowsListMeta} aria-label="Workflow list count">
              {workflowsWorkflowCountLabel}
            </div>
            <div className={clsx(styles.workflowList, styles.workflowsWorkflowList)} onScroll={handleWorkflowsWorkflowScroll}>
              {loadingWorkflowsWorkflows && !workflowsWorkflowItems.length ? (
                <div className={styles.empty}>Loading workflows...</div>
              ) : null}
              {workflowsWorkflowItems.map((item) => (
                <div
                  key={item.workflowId}
                  role="button"
                  tabIndex={0}
                  className={clsx(styles.workflowItem, item.workflowId === selectedWorkflowId && styles.workflowItemActive)}
                  onClick={() => handleSelectWorkflow(item.workflowId)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      handleSelectWorkflow(item.workflowId);
                    }
                  }}
                >
                  <strong>{item.name}</strong>
                  <span>{item.category ?? 'general'}</span>
                  <span>{item.status ?? 'draft'} / {formatTime(item.updatedAt)}</span>
                </div>
              ))}
              {!loadingWorkflowsWorkflows && !workflowsWorkflowItems.length ? <div className={styles.empty}>No workflow available.</div> : null}
              {loadingMoreWorkflowsWorkflows ? <div className={styles.listStatus}>Loading more...</div> : null}
              {!loadingWorkflowsWorkflows && !loadingMoreWorkflowsWorkflows && workflowsWorkflowItems.length > 0 && workflowsWorkflowItems.length >= workflowsWorkflowTotal ? (
                <div className={styles.listStatus}>All workflows loaded.</div>
              ) : null}
            </div>
          </>
        )}
      </aside>
      {workflowDetailView}
    </section>
  );
  const agentsView = (
    <section className={styles.contentLayout}>
      <aside className={clsx(styles.workflowRail, styles.agentHistoryRail)}>
        <div className={styles.agentHistoryTitle}>Conversation History</div>
        <div className={clsx(styles.workflowList, styles.agentHistoryList)} onScroll={handleAgentHistoryScroll}>
          {visibleAgentHistorySessions.map((item) => (
            <div key={item.sessionId} className={styles.agentHistoryItemShell}>
              <button
                type="button"
                className={clsx(styles.workflowItem, item.sessionId === selectedAgentHistorySessionId && styles.workflowItemActive)}
                onClick={() => {
                  setSelectedAgentHistorySessionId(item.sessionId);
                  setAgentHistoryPrompt('');
                  setAgentHistoryError(null);
                  setIsAgentHistoryArtifactsOpen(false);
                }}
              >
                <strong>{item.title}</strong>
                <span>{item.state}</span>
                <span>{formatTime(item.updatedAt)}</span>
              </button>
              <button
                type="button"
                className={styles.agentHistoryDeleteButton}
                onClick={(event) => {
                  event.stopPropagation();
                  openAgentHistoryDeleteConfirm(item);
                }}
                disabled={deletingAgentHistorySessionId === item.sessionId}
                aria-label={`Delete ${item.title}`}
              >
                x
              </button>
            </div>
          ))}
          {!agentSessions.length ? <div className={styles.empty}>No agent sessions yet.</div> : null}
          {visibleAgentHistoryCount < agentSessions.length ? <div className={styles.empty}>Loading more conversations...</div> : null}
        </div>
      </aside>
      <section className={styles.detailPane}>
        <div className={styles.detailHeader}>
          <div>
            <div className={styles.sectionEyebrow}>Agents Detail</div>
            <h2 className={styles.detailTitle}>{selectedAgentHistorySession?.title ?? 'Agent session'}</h2>
          </div>
        </div>
        {selectedAgentHistorySession ? (
          <div className={clsx(styles.detailGrid, styles.agentHistoryDetailGrid)}>
            <div className={styles.card}>
              <div className={styles.sectionHeader}>
                <div>
                  <div className={styles.sectionEyebrow}>Messages</div>
                  <h3 className={styles.sectionTitle}>Conversation</h3>
                </div>
              </div>
              <div className={styles.timelineList}>
                  {selectedAgentHistorySession.messages.filter((message) => !isDefaultAgentWelcomeMessage(message)).map((message) => (
                    <Fragment key={message.messageId}>
                      <div className={styles.timelineItem}>
                        <strong>{message.role}</strong>
                        <div className={styles.agentMessageContent}>{message.content}</div>
                        {getAgentMessageActions(message).length ? (
                          <div className={styles.cardActions}>
                            {getAgentMessageActions(message).map((action) => (
                              <button
                                key={`${action.actionId}-${action.command}`}
                                type="button"
                                className={action.variant === 'primary' ? styles.primaryButton : styles.secondaryButton}
                                onClick={() => void handleRunAgentHistoryAction(action)}
                                disabled={agentHistoryBusy}
                              >
                                {getAgentActionLabel(selectedAgentHistorySession, action)} <CreditCostMark estimateKey="workflow_ai_generate" estimates={studioCloudConfig?.creditEstimates} />
                              </button>
                            ))}
                          </div>
                        ) : null}
                      </div>
                      {(agentHistoryRunMessageGroups.byMessageId.get(message.messageId) ?? []).map((run) => (
                        <div key={run.runId} className={styles.timelineItem}>
                          {renderAgentRunCard(run, 'history')}
                        </div>
                      ))}
                    </Fragment>
                  ))}
                  {agentHistoryRunMessageGroups.unanchored.map((run) => (
                    <div key={run.runId} className={styles.timelineItem}>
                      {renderAgentRunCard(run, 'history')}
                    </div>
                  ))}
              </div>
              <div className={styles.agentComposer}>
                {agentHistoryError ? <div className={styles.errorBanner}>{agentHistoryError}</div> : null}
                <textarea
                  className={styles.agentPromptInput}
                  value={agentHistoryPrompt}
                  onChange={(event) => setAgentHistoryPrompt(event.target.value)}
                  placeholder="Continue this session, paste Workflow Evaluation JSON, or enter a command like /artifacts."
                  spellCheck={false}
                />
                <div className={styles.cardActions}>
                  <button
                    type="button"
                    className={styles.primaryButton}
                    onClick={() => void handleSendAgentHistoryMessage()}
                    disabled={agentHistoryBusy || !agentHistoryPrompt.trim()}
                  >
                    {agentHistoryBusy ? 'Sending...' : 'Send Message'}
                  </button>
                </div>
              </div>
            </div>
            <div className={styles.agentHistorySideColumn}>
              {getAgentSessionArtifacts(selectedAgentHistorySession).length ? (
                <div ref={agentHistoryArtifactsRef} className={styles.card}>
                  <div className={styles.sectionHeader}>
                    <div>
                      <div className={styles.sectionEyebrow}>Artifacts</div>
                      <h3 className={styles.sectionTitle}>Generated Results</h3>
                    </div>
                    <button
                      type="button"
                      className={styles.linkButton}
                      onClick={() => setIsAgentHistoryArtifactsOpen((current) => !current)}
                    >
                      {isAgentHistoryArtifactsOpen ? 'Hide' : 'Show JSON'}
                    </button>
                  </div>
                  <div className={styles.dataList}>
                    {getAgentSessionArtifacts(selectedAgentHistorySession).map((artifact) => (
                      <div key={artifact.artifactId} className={styles.dataRow}>
                        <span>{artifact.type}</span>
                        <strong>{artifact.title}</strong>
                      </div>
                    ))}
                  </div>
                  {isAgentHistoryArtifactsOpen ? (
                    <div className={styles.agentLlmLogList}>
                      {getAgentSessionArtifacts(selectedAgentHistorySession).map((artifact) => (
                        <div key={artifact.artifactId} className={styles.agentLlmLogCard}>
                          <div className={styles.timelineItem}>
                            <strong>{artifact.type}</strong>
                            <span>{formatTime(artifact.createdAt)}</span>
                          </div>
                          <div className={styles.dataList}>
                            <div className={styles.dataRow}><span>Title</span><strong>{artifact.title}</strong></div>
                            <div className={styles.dataRow}><span>ID</span><strong>{artifact.artifactId}</strong></div>
                          </div>
                          {Object.keys(artifact.metadata ?? {}).length ? (
                            <div className={styles.previewBlock}>
                              <pre>{formatJson(artifact.metadata)}</pre>
                            </div>
                          ) : null}
                          <div className={styles.previewBlock}>
                            <pre>{formatJson(artifact.content)}</pre>
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              ) : null}
              <div className={styles.card}>
                <div className={styles.sectionHeader}>
                  <div>
                    <div className={styles.sectionEyebrow}>LLM Logs</div>
                    <h3 className={styles.sectionTitle}>Requests And Responses</h3>
                  </div>
                </div>
                {(selectedAgentHistorySession.llmLogs ?? []).length ? (
                  <div className={styles.agentLlmLogList}>
                    {(selectedAgentHistorySession.llmLogs ?? []).map((log) => (
                      <div key={log.id ?? log.requestId ?? `${log.module}-${log.timestamp}`} className={styles.agentLlmLogCard}>
                        <div className={styles.timelineItem}>
                          <strong>{log.module ?? 'llm'}</strong>
                          <span>{formatTime(log.timestamp)}</span>
                        </div>
                        <div className={styles.dataList}>
                          <div className={styles.dataRow}><span>Status</span><strong>{log.status ?? 'unknown'}</strong></div>
                          <div className={styles.dataRow}><span>Model</span><strong>{log.model ?? 'default'}</strong></div>
                          <div className={styles.dataRow}><span>Duration</span><strong>{log.durationMs != null ? `${log.durationMs}ms` : '-'}</strong></div>
                        </div>
                        <div className={styles.agentLlmPayloadGrid}>
                          <div>
                            <div className={styles.label}>Request</div>
                            <div className={styles.previewBlock}>
                              <pre>{formatJson(log.requestPayload)}</pre>
                            </div>
                          </div>
                          <div>
                            <div className={styles.label}>Response</div>
                            <div className={styles.previewBlock}>
                              <pre>{formatJson(log.responsePayload ?? { error: log.error })}</pre>
                            </div>
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className={styles.empty}>No LLM request logs found for this conversation.</div>
                )}
              </div>
            </div>
          </div>
        ) : (
          <div className={styles.empty}>Select an agent session from the left history list.</div>
        )}
      </section>
    </section>
  );

  const versionLabel = systemInfo?.displayVersion || (systemInfo?.version ? `v${systemInfo.version}` : 'unknown');
  const systemUpdatedAt = systemInfo?.sourceUpdatedAt || systemInfo?.gitUpdatedAt || systemInfo?.timestamp || '';
  const cloudAccountDisplayName = (
    cloudOverview?.user.displayName ||
    cloudOverview?.user.username ||
    cloudOverview?.user.email ||
    ''
  ).trim();
  const accountUserName = cloudAccountDisplayName;
  const accountRoleLabel = cloudOverview
    ? (cloudOverview.isAdmin ? 'admin' : cloudOverview.roles.filter(Boolean).join(', ') || 'member')
    : '';
  const accountDisplayName = accountUserName || '...';
  const accountDisplayRole = accountRoleLabel || '...';
  const accountSubscription = cloudSubscription?.subscription ?? null;
  const accountPlan = cloudSubscription?.plan ?? cloudSubscription?.activePlan ?? null;
  const accountPlanName = String(accountPlan?.name || accountPlan?.code || 'Current plan');
  const accountSubscriptionStatus = String(accountSubscription?.status || accountPlan?.status || 'unknown');
  const accountSubscriptionExpiry = String(
    accountSubscription?.currentPeriodEnd
      || accountSubscription?.trialEndsAt
      || accountSubscription?.cancelAt
      || ''
  );
  const accountCreditsBalance = cloudCredits?.balance ?? cloudSubscription?.credits?.balance ?? null;
  const latestCreditEntry = creditLedger[0] ?? null;
  const cloudPlatformHomeUrl = resolveCloudPlatformUrl('/');

  const openUpgradeDialog = useCallback((context: UpgradeContext = {}) => {
    setAccountMenuOpen(false);
    setUpgradeContext(context);
    void fetchCloudMembershipPlans()
      .then((response) => setMembershipPlans(response.items))
      .catch((loadError) => {
        dispatch(addToast({ message: loadError instanceof Error ? loadError.message : 'Unable to load plans', variant: 'error' }));
      });
  }, [dispatch]);

  useEffect(() => {
    const handleSubscriptionRequired = (event: Event) => {
      const detail = (event as CustomEvent<Record<string, unknown>>).detail || {};
      const requiredPlan = detail.requiredPlan === 'pro' ? 'pro' : 'research';
      const feature = String(detail.feature || 'this capability').replace(/_/g, ' ');
      const maxDays = Number(detail.maxHistoryDays);
      openUpgradeDialog({
        feature,
        requiredPlan,
        message: Number.isFinite(maxDays) && maxDays > 0
          ? `This validation needs a longer historical window than your current ${maxDays}-day limit.`
          : 'This capability requires a paid membership. Choose a plan to continue.'
      });
    };
    window.addEventListener('ati:subscription-required', handleSubscriptionRequired);
    return () => window.removeEventListener('ati:subscription-required', handleSubscriptionRequired);
  }, [openUpgradeDialog]);

  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    const bindRequest = query.get('bindRequest');
    if (!bindRequest) return;
    setRuntimeBindToken(bindRequest);
    setRuntimeAuthorizationOpen(true);
    query.delete('bindRequest');
    const remaining = query.toString();
    window.history.replaceState({}, '', `${window.location.pathname}${remaining ? `?${remaining}` : ''}`);
  }, []);

  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    const requestedPlan = query.get('upgrade');
    if (requestedPlan !== 'research' && requestedPlan !== 'pro') return;
    openUpgradeDialog({
      requiredPlan: requestedPlan,
      feature: query.get('feature') || 'this capability',
      message: 'Choose a membership to unlock this capability in your local Strategy Runtime.'
    });
    query.delete('upgrade');
    query.delete('feature');
    const remaining = query.toString();
    window.history.replaceState({}, '', `${window.location.pathname}${remaining ? `?${remaining}` : ''}`);
  }, [openUpgradeDialog]);

  const openAccountPath = useCallback((path: string) => {
    setAccountMenuOpen(false);
    navigate(path);
  }, [navigate]);

  const handleOpenCheckout = useCallback((planCode: string) => {
    setCheckoutOpening(true);
    void createCloudSubscriptionCheckout(planCode)
      .then((response) => {
        if (response.checkoutUrl) {
          window.location.assign(response.checkoutUrl);
          return;
        }
        dispatch(addToast({ message: response.message || 'Checkout is not configured for this plan.', variant: 'warning' }));
      })
      .catch((checkoutError) => {
        dispatch(addToast({ message: checkoutError instanceof Error ? checkoutError.message : 'Unable to start checkout', variant: 'error' }));
      })
      .finally(() => setCheckoutOpening(false));
  }, [dispatch]);

  const handleChangePassword = useCallback((currentPassword: string, newPassword: string) => {
    setChangePasswordSubmitting(true);
    void changeCloudPassword(currentPassword, newPassword)
      .then(() => {
        setChangePasswordOpen(false);
        dispatch(addToast({ message: 'Password updated. Please sign in again.', variant: 'success' }));
        return logoutCloudSession().catch(() => undefined);
      })
      .then(() => {
        clearStoredAuthTokens();
        window.location.replace(cloudPlatformHomeUrl);
      })
      .catch((passwordError) => {
        dispatch(addToast({ message: passwordError instanceof Error ? passwordError.message : 'Unable to update password', variant: 'warning' }));
      })
      .finally(() => setChangePasswordSubmitting(false));
  }, [cloudPlatformHomeUrl, dispatch]);

  const openFeedbackModal = useCallback(() => {
    setAccountMenuOpen(false);
    setFeedbackModalOpen(true);
  }, []);

  const handleSubmitFeedback = useCallback(async () => {
    const message = feedbackMessage.trim();
    if (!message) {
      dispatch(addToast({ message: '请填写反馈内容', variant: 'warning' }));
      return;
    }
    setFeedbackSubmitting(true);
    try {
      await submitStudioIssueReport({
        source: 'studio',
        ticketType: 'feedback',
        feedbackTopic,
        origin: 'user_submitted',
        categorySystem: 'studio',
        categoryModule: 'user-feedback',
        categoryPage: typeof window !== 'undefined' ? window.location.pathname : '/studio/workflows',
        priority: 'normal',
        page: typeof window !== 'undefined' ? window.location.href : '/studio/workflows',
        action: 'Submit feedback',
        message,
        context: {
          user: accountUserName,
          version: versionLabel,
        }
      });
      setFeedbackMessage('');
      setFeedbackTopic('usage_problem');
      setFeedbackModalOpen(false);
      dispatch(addToast({ message: '反馈已提交到云平台', variant: 'success' }));
    } catch (error) {
      dispatch(addToast({ message: error instanceof Error ? error.message : '提交反馈失败', variant: 'error' }));
    } finally {
      setFeedbackSubmitting(false);
    }
  }, [accountUserName, dispatch, feedbackMessage, feedbackTopic, versionLabel]);

  const handleLogout = useCallback(async () => {
    setAccountMenuOpen(false);
    try {
      await logoutCloudSession();
    } catch (error) {
      if (!(error instanceof StudioApiError)) {
        dispatch(addToast({ message: error instanceof Error ? error.message : 'Logout failed', variant: 'error' }));
        return;
      }
      if (error.status !== 401 && error.status !== 403) {
        dispatch(addToast({ message: error.message || 'Logout failed', variant: 'error' }));
        return;
      }
    }
    clearStoredAuthTokens();
    window.location.replace(cloudPlatformHomeUrl);
  }, [cloudPlatformHomeUrl, dispatch]);

  const handleLanguageChange = useCallback((nextLanguage: 'zh' | 'en') => {
    if (nextLanguage === language) return;
    setLanguage(nextLanguage);
    setCloudOverview((current) => current ? {
      ...current,
      user: { ...current.user, language: nextLanguage }
    } : current);
    updateCloudUserPreferences({ language: nextLanguage })
      .then((response) => {
        setCloudOverview((current) => current ? {
          ...current,
          user: { ...current.user, language: response.preferences.language }
        } : current);
      })
      .catch((error) => {
        dispatch(addToast({ message: error instanceof Error ? error.message : 'Failed to save language', variant: 'error' }));
      });
  }, [dispatch, language, setLanguage]);

  return (
    <div className={styles.page}>
      <header className={styles.topBar}>
        <button
          type="button"
          className={styles.brandButton}
          onClick={() => switchRailView('workflows')}
          aria-label="Open workflows"
        >
          <img
            src="/brand/ATI_primary_horizontal_mono_white.svg"
            alt="ATI Strategy Studio"
            className={styles.brandLockup}
          />
        </button>

        <div className={styles.topBarRight}>
          <nav className={styles.topNav} aria-label="Studio navigation">
            {NAV_ITEMS.filter((item) => item.key !== 'agents' || canAccessAgents).map((item) => (
              <button
                key={item.key}
                type="button"
                className={clsx(styles.topNavButton, activeView === item.key && styles.topNavButtonActive)}
                onClick={() => switchRailView(item.key)}
              >
                {item.label}
              </button>
            ))}
          </nav>

          <NotificationCenter />

          <div className={styles.accountMenuWrap} ref={accountMenuRef}>
            <button
              type="button"
              className={styles.accountMenuButton}
              onClick={() => setAccountMenuOpen((current) => !current)}
              aria-expanded={accountMenuOpen}
              aria-haspopup="menu"
              title={`${accountDisplayName} ${accountDisplayRole}`.trim()}
            >
              <span className={styles.accountMenuInfo}>
                <span className={styles.accountMenuName}>{accountDisplayName}</span>
                <span className={styles.accountMenuVersion}>{accountDisplayRole}</span>
              </span>
              <span className={styles.accountMenuCaret}>▾</span>
            </button>
            {accountMenuOpen ? (
              <div className={styles.accountMenuDropdown} role="menu">
                <div className={styles.accountMenuIdentityRow}>
                  <span className={styles.accountMenuTitle}>{accountDisplayName}</span>
                  <span className={styles.accountMenuSubtitle}>{accountDisplayRole}</span>
                </div>
                <div className={styles.accountLanguageRow}>
                  <span>Language</span>
                  <div className={styles.accountLanguageControl} role="group" aria-label="Language">
                    <button
                      type="button"
                      className={clsx(styles.accountLanguageButton, language === 'zh' && styles.accountLanguageButtonActive)}
                      onClick={() => handleLanguageChange('zh')}
                    >
                      中
                    </button>
                    <button
                      type="button"
                      className={clsx(styles.accountLanguageButton, language === 'en' && styles.accountLanguageButtonActive)}
                      onClick={() => handleLanguageChange('en')}
                    >
                      En
                    </button>
                  </div>
                </div>
                <div className={styles.accountMenuDivider} />
                <div className={styles.accountSubscriptionPanel}>
                  <div className={styles.accountSubscriptionHeader}>
                    <span>Cloud subscription</span>
                    <span className={styles.accountSubscriptionBadge}>Bound</span>
                  </div>
                  <div className={styles.accountSubscriptionRows}>
                    <div>
                      <span className={styles.accountSubscriptionLabel}>Cloud user</span>
                      <span className={styles.accountSubscriptionValue}>{accountDisplayName}</span>
                    </div>
                    <div>
                      <span className={styles.accountSubscriptionLabel}>Credits</span>
                      <span className={styles.accountSubscriptionValue}>
                        {accountCreditsBalance == null ? '—' : accountCreditsBalance}
                      </span>
                    </div>
                    <div>
                      <span className={styles.accountSubscriptionLabel}>Plan</span>
                      <span className={styles.accountSubscriptionValue}>{accountPlanName}</span>
                    </div>
                    <div>
                      <span className={styles.accountSubscriptionLabel}>Valid until</span>
                      <span className={styles.accountSubscriptionValue}>
                        {accountSubscriptionExpiry ? formatBrowserDateTime(accountSubscriptionExpiry) : 'n/a'}
                      </span>
                    </div>
                  </div>
                  <div className={styles.accountMenuCloudActions}>
                    <button type="button" className={styles.accountActionButton} onClick={() => openUpgradeDialog()}>
                      Plan & upgrade
                    </button>
                    <button type="button" className={styles.accountActionButton} onClick={() => openAccountPath('/account/billing')}>
                      Billing history
                    </button>
                  </div>
                  <div className={styles.accountMenuCloudActions}>
                    <button type="button" className={styles.accountActionButton} onClick={() => openAccountPath('/account/credits')}>
                      Credits history
                    </button>
                    <button type="button" className={styles.accountActionButton} onClick={() => { setRuntimeBindToken(null); setRuntimeAuthorizationOpen(true); }}>
                      Local authorization
                    </button>
                  </div>
                  <div className={styles.accountMenuCloudActions}>
                    <button type="button" className={styles.accountActionButton} onClick={() => openAccountPath('/feedback')}>
                      Feedback
                    </button>
                    <button type="button" className={styles.accountActionButton} onClick={() => setChangePasswordOpen(true)}>
                      Reset password
                    </button>
                    <button type="button" className={styles.accountActionButton} onClick={openFeedbackModal}>
                      Quick feedback
                    </button>
                  </div>
                </div>
                {systemUpdatedAt ? (
                  <div className={styles.accountMenuVersionBlock}>
                    <span className={styles.accountMenuTitle}>{formatBrowserDateTime(systemUpdatedAt)}</span>
                    <span className={styles.accountMenuSubtitle}>Version</span>
                  </div>
                ) : null}
                {latestCreditEntry ? (
                  <div className={styles.accountMenuFootnote}>
                    Last credit change {latestCreditEntry.creditsDelta > 0 ? '+' : ''}{latestCreditEntry.creditsDelta}
                  </div>
                ) : null}
                <div className={styles.accountMenuDivider} />
                <div className={clsx(styles.accountMenuActions, styles.accountMenuLogoutActions)}>
                  <button
                    type="button"
                    className={clsx(styles.accountActionButton, styles.accountActionButtonDanger)}
                    onClick={() => void handleLogout()}
                  >
                    Logout
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </header>

      <main className={styles.main}>
        {loading ? <div className={styles.loadingState}>Loading studio workflows...</div> : null}
        {!loading && activeView === 'workflows' ? workflowsView : null}
        {!loading && activeView === 'research' ? (
          <Suspense fallback={<div className={styles.loadingState}>Loading research workspace...</div>}>
            <StudioResearchInboxPage
              isResearchAdmin={cloudOverview?.isAdmin === true}
              canUseResearchBatch={cloudOverview?.entitlements?.['studio.research_batch.enabled'] === true}
              onOpenAgentForIdea={openResearchAgentDialog}
              onOpenWorkflow={openWorkflowFromRun}
              studioCloudConfig={studioCloudConfig}
              onCreditAction={noteCreditConsumption}
            />
          </Suspense>
        ) : null}
        {!loading && activeView === 'agents' && canAccessAgents ? agentsView : null}
        {!loading && activeView === 'backtests' ? (
          <Suspense fallback={<div className={styles.loadingState}>Loading backtests...</div>}>
            <StudioBacktestsPage
              embedded
              initialWorkflowId={backtestWorkflowId}
              initialRunId={backtestRunId}
              autoOpenCreateKey={backtestCreateNonce}
              onAutoOpenCreateHandled={handleBacktestCreateAutoOpenHandled}
              onOpenWorkflow={openWorkflowFromRun}
              onOpenSimulation={openSimulationFromBacktest}
              onApplyAiAssessmentPatch={handleApplyBacktestAiAssessmentPatch}
              studioCloudConfig={studioCloudConfig}
              onCreditAction={noteCreditConsumption}
            />
          </Suspense>
        ) : null}
        {!loading && activeView === 'simulations' ? (
          <Suspense fallback={<div className={styles.loadingState}>Loading simulations...</div>}>
            <StudioSimulationsPage
              embedded
              initialWorkflowId={simulationWorkflowId}
              initialRunId={simulationRunId}
              initialWorkflowName={simulationPrefill?.workflowName ?? workflowDraft?.name ?? workflowDetail?.workflow?.name ?? null}
              initialWorkflowVersion={simulationWorkflowVersion ?? workflowDetail?.versionNumber ?? null}
              initialPrefill={simulationPrefill}
              autoOpenCreateKey={simulationCreateNonce}
              onAutoOpenCreateHandled={handleSimulationCreateAutoOpenHandled}
              onApplyRecommendationPatch={handleApplySimulationRecommendationPatch}
              onOpenWorkflow={openWorkflowFromRun}
              studioCloudConfig={studioCloudConfig}
              onCreditAction={noteCreditConsumption}
            />
          </Suspense>
        ) : null}
      </main>
      {feedbackModalOpen ? (
        <div className={styles.modalOverlay} role="presentation" onClick={feedbackModalDismiss.handleBackdropClick}>
          <div className={clsx(styles.modalCard, styles.compactModalCard)} role="dialog" aria-modal="true" aria-label="提交反馈">
            <div className={styles.panelHeading}>
              <h2>提交反馈</h2>
              <button type="button" className={styles.secondaryButton} onClick={() => !feedbackSubmitting && setFeedbackModalOpen(false)}>
                Close
              </button>
            </div>
            <div className={styles.feedbackForm}>
              <label>
                <span>相关主题类别</span>
                <select
                  value={feedbackTopic}
                  onChange={(event) => setFeedbackTopic(event.target.value as (typeof FEEDBACK_TOPIC_OPTIONS)[number]['value'])}
                  disabled={feedbackSubmitting}
                >
                  {FEEDBACK_TOPIC_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span>反馈内容</span>
                <textarea
                  value={feedbackMessage}
                  onChange={(event) => setFeedbackMessage(event.target.value)}
                  rows={6}
                  placeholder="请描述问题现象、操作路径或你的建议。"
                  disabled={feedbackSubmitting}
                />
              </label>
              <p className={styles.feedbackHint}>同一用户当前只能保留一个未关闭的反馈。</p>
              <div className={styles.feedbackActions}>
                <button type="button" className={styles.secondaryButton} onClick={() => !feedbackSubmitting && setFeedbackModalOpen(false)}>
                  取消
                </button>
                <button type="button" className={styles.primaryButton} onClick={() => void handleSubmitFeedback()} disabled={feedbackSubmitting}>
                  {feedbackSubmitting ? '发送中…' : '发送'}
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : null}
      <GuidedIntro
        open={workflowsGuide.open}
        title="Studio workflows layout"
        onClose={workflowsGuide.close}
        steps={[
          {
            title: 'Create a workflow manually',
            body: <p>Use the <strong>+</strong> button in the workflow rail to create a blank workflow, then build nodes directly on the canvas.</p>
          },
          {
            title: 'Create a workflow with AI',
            body: <p>Use the <strong>A</strong> button to describe a strategy in natural language and let AI generate the first workflow draft.</p>
          },
          {
            title: 'Research ideas',
            body: <p>The Ideas/Research page collects strategy ideas from YouTube, TradingView, GitHub, and Reddit, then evaluates which ones are worth turning into workflows.</p>
          }
        ]}
      />
      <GuidedIntro
        open={designerGuide.open}
        title="Workflow designer canvas"
        onClose={designerGuide.close}
        steps={[
          {
            title: 'Canvas nodes',
            body: <p>A runnable strategy normally needs at least three nodes: bar data, indicator/condition logic, and a signal generator.</p>
          },
          {
            title: 'Risk and exit specs',
            body: <p>Risk Spec and Exit Engine Spec can start from templates, so new workflows get default guardrails before deeper tuning.</p>
          },
          {
            title: 'RUN menu modes',
            body: <p>Run Workflow checks whether the graph executes, Backtest evaluates strategy performance, and Simulation tests how different market/runtime conditions change the result.</p>
          },
          {
            title: 'Fullscreen designer',
            body: <p>Use the fullscreen button near the canvas when you need more room to modify, debug, and inspect workflow nodes.</p>
          }
        ]}
      />
      <CreditIntro open={creditIntroOpen} estimates={studioCloudConfig?.creditEstimates} onClose={() => setCreditIntroOpen(false)} />
      {upgradeContext ? (
        <UpgradeDialog
          context={upgradeContext}
          plans={membershipPlans}
          loading={checkoutOpening}
          onClose={() => setUpgradeContext(null)}
          onCheckout={handleOpenCheckout}
        />
      ) : null}
      {changePasswordOpen ? (
        <ChangePasswordDialog
          loading={changePasswordSubmitting}
          onClose={() => setChangePasswordOpen(false)}
          onSubmit={handleChangePassword}
        />
      ) : null}
      {runtimeAuthorizationOpen ? (
        <StudioRuntimeAuthorizationDialog
          bindToken={runtimeBindToken}
          onClose={() => { setRuntimeAuthorizationOpen(false); setRuntimeBindToken(null); }}
        />
      ) : null}
      {createWorkflowModal}
      {workflowSourceModal}
      {workflowVersionsModal}
      {workflowSaveNotesModal}
      {workflowDeleteConfirmModal}
      {agentDialogModal}
      {workflowEvaluationReportModal}
      {agentHistoryDeleteConfirmModal}
      {workflowMetadataModal}
    </div>
  );
}

export default StudioWorkbenchPage;
