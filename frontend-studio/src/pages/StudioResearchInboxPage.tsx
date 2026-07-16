import { useCallback, useEffect, useMemo, useRef, useState, type ClipboardEvent, type ReactNode } from 'react';
import {
  applyResearchSourceAction,
  cancelResearchBatchRun,
  crawlResearchSource,
  createResearchCollectRun,
  deleteResearchSource,
  createResearchSourcesFromInput,
  evaluateResearchSource,
  fetchLatestResearchBatchRun,
  fetchResearchBatchRuns,
  fetchResearchBatchSnapshot,
  fetchResearchCollectRuns,
  fetchResearchRuns,
  fetchResearchSettings,
  fetchResearchSource,
  fetchResearchSources,
  fetchWorkflowDetail,
  generateResearchSubtitles,
  pauseResearchBatchRun,
  resumeResearchBatchRun,
  saveResearchSettings,
  startResearchBatchRun,
  StudioApiError,
  updateResearchSourceNotes,
  type StudioResearchBatchSnapshot,
  type StudioResearchBatchRun,
  type StudioResearchCollectRun,
  type StudioResearchRunHistoryItem,
  type StudioResearchSettings,
  type StudioResearchSource,
  type StudioCloudConfigResponse
} from '@services/studioApi';
import { subscribeWebSocket } from '@services/websocketHub';
import { useAppDispatch } from '@store/hooks';
import { addToast } from '@store/toastSlice';
import { useTopModalDismiss } from '../utils/modalDismiss';
import { CreditCostMark, GuidedIntro, useOnceGuidance } from '../components/StudioGuidance';
import styles from './StudioResearchInboxPage.module.css';

interface StudioResearchInboxPageProps {
  isResearchAdmin?: boolean;
  canUseResearchBatch?: boolean;
  onOpenAgentForIdea?: (source: StudioResearchSource, target: 'workflow') => void;
  onOpenWorkflow?: (workflowId: string) => void;
  studioCloudConfig?: StudioCloudConfigResponse | null;
  onCreditAction?: () => void;
}

type SubtitleJobStatus = 'queued' | 'running' | 'completed' | 'failed';
type EvaluationRunStatus = 'queued' | 'running' | 'completed' | 'failed';

interface SubtitleJobState {
  status: SubtitleJobStatus;
  message: string;
  language?: string;
  format?: string;
  source?: string;
  updatedAt: string;
}

interface EvaluationRunState {
  sourceId: string;
  title: string;
  status: EvaluationRunStatus;
  message: string;
  updatedAt: string;
  evaluation?: Record<string, unknown> | null;
  logs: string[];
}

const defaultSettings: StudioResearchSettings = {
  collectEnabled: false,
  allowedSources: ['manual', 'github', 'youtube', 'reddit', 'tradingview'],
  manualEntryAutoEvaluate: true,
  collectCron: '0 8 * * *',
  maxSourcesPerRun: 100,
  sourceUrls: {
    github: ['https://github.com/search?q=trading+strategy+language%3APython&type=repositories&s=updated&o=desc'],
    youtube: ['https://www.youtube.com/results?search_query=trading+strategy+indicator'],
    reddit: ['https://www.reddit.com/r/algotrading/.rss'],
    tradingview: ['https://www.tradingview.com/scripts/?script_type=indicators']
  },
  dedup: { enabled: true, titleSimilarityThreshold: 0.86, contentHashEnabled: true },
  llm: {
    enabled: true,
    summaryTemplateId: 'strategy-research-summary-default',
    evaluationTemplateId: 'strategy-research-evaluation-default'
  },
  thresholds: { rejectBelow: 40, watchBelow: 60, reviewBelow: 75 },
  researchDailyReportEnabled: true
};

const scoreValue = (evaluation: Record<string, unknown> | null | undefined, key: string): string => {
  const value = evaluation?.[key];
  return typeof value === 'number' ? value.toFixed(0) : 'n/a';
};

const evaluationText = (evaluation: Record<string, unknown> | null | undefined, key: string): string => {
  const value = evaluation?.[key];
  return typeof value === 'string' && value.trim() ? value.trim() : 'n/a';
};
const evaluationList = (evaluation: Record<string, unknown> | null | undefined, key: string): string[] => {
  const value = evaluation?.[key];
  if (!Array.isArray(value)) {
    return [];
  }
  return value.map((item) => String(item).trim()).filter(Boolean);
};
const researchSourceOptions = ['github', 'youtube', 'reddit', 'tradingview'];
const researchPageSize = 10;
const researchSearchHistoryLimit = 8;
const researchSearchHistoryStorageKey = 'strategy-studio.research.searchHistory';
const statusLabels: Record<string, string> = {
  review: 'RV',
  user_review: 'RV',
  reject: 'AR',
  user_reject: 'RJ',
  llm_parse_failed: 'LP',
  llm_request_failed: 'LF',
  llm_not_configured: 'NC',
  llm_disabled: 'LD'
};
const statusMenuLabels: Record<string, string> = {
  collected: 'Collected',
  evaluated: 'Evaluated',
  duplicate: 'Duplicate',
  llm_disabled: 'LLM disabled',
  llm_not_configured: 'LLM not configured',
  llm_parse_failed: 'LLM failed',
  llm_request_failed: 'LLM failed',
  user_watch: 'User watch',
  user_review: 'User review',
  user_reject: 'User reject',
  review: 'User review',
  // `reject` is set by the automated evaluation pipeline.  Keep it distinct
  // from `user_reject`, which is written only after a user selects Reject.
  reject: 'Auto reject'
};
const formatDateTime = (value: string | null | undefined): string => {
  if (!value) {
    return 'n/a';
  }
  const trimmed = value.trim();
  const hasExplicitTimezone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(trimmed);
  const utcValue = hasExplicitTimezone
    ? trimmed
    : trimmed.includes('T')
      ? `${trimmed}Z`
      : `${trimmed.replace(' ', 'T')}Z`;
  const parsed = new Date(utcValue);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
};
const formatOptionalDateTime = (value: string | null | undefined): string =>
  value?.trim() ? formatDateTime(value) : '-';
const youtubeEmbedUrl = (url: string | null | undefined): string | null => {
  if (!url) {
    return null;
  }
  try {
    const parsed = new URL(url);
    const videoId = parsed.hostname.endsWith('youtu.be')
      ? parsed.pathname.replace('/', '')
      : parsed.searchParams.get('v');
    return videoId ? `https://www.youtube.com/embed/${videoId}` : null;
  } catch {
    return null;
  }
};
const isHttpUrl = (value: string): boolean => {
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
};
const readResearchSearchHistory = (): string[] => {
  if (typeof window === 'undefined') {
    return [];
  }
  try {
    const parsed = JSON.parse(window.localStorage.getItem(researchSearchHistoryStorageKey) ?? '[]');
    if (!Array.isArray(parsed)) {
      return [];
    }
    return parsed
      .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
      .slice(0, researchSearchHistoryLimit);
  } catch {
    return [];
  }
};
const writeResearchSearchHistory = (history: string[]) => {
  if (typeof window === 'undefined') {
    return;
  }
  window.localStorage.setItem(
    researchSearchHistoryStorageKey,
    JSON.stringify(history.slice(0, researchSearchHistoryLimit))
  );
};
const addResearchSearchHistoryItem = (history: string[], value: string): string[] => {
  const normalized = value.trim();
  if (!normalized) {
    return history;
  }
  return [normalized, ...history.filter((item) => item !== normalized)].slice(0, researchSearchHistoryLimit);
};
const scoreNumber = (evaluation: Record<string, unknown> | null | undefined, key: string): string | null => {
  const value = evaluation?.[key];
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(0) : null;
};
const manualEvaluationNumberFields = [
  'overallScore',
  'researchValueScore',
  'clarityScore',
  'implementabilityScore',
  'riskScore',
  'overfittingRiskScore',
  'sourceReliabilityScore',
  'studioCompatibilityScore'
];
const manualEvaluationArrayFields = ['keyLogic', 'missingInformation', 'riskWarnings'];
type ParsedManualResearchInput = {
  evaluation: Record<string, unknown>;
  workflow?: Record<string, unknown>;
};
const stripJsonFence = (value: string): string => {
  const trimmed = value.trim();
  const match = trimmed.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i);
  return match ? match[1].trim() : trimmed;
};
const jsonSyntaxLocation = (value: string, position: number): string => {
  const before = value.slice(0, Math.max(position, 0));
  const line = before.split('\n').length;
  const lastBreak = before.lastIndexOf('\n');
  const column = before.length - lastBreak;
  return `line ${line}, column ${column}`;
};
const formatJsonParseError = (value: string, error: unknown): string => {
  const message = error instanceof Error ? error.message : String(error);
  const positionMatch = message.match(/position\s+(\d+)/i);
  const location = positionMatch ? ` at ${jsonSyntaxLocation(value, Number(positionMatch[1]))}` : '';
  return `AI evaluation must be valid JSON${location}: ${message}. JSON strings must escape inner double quotes, for example input.timeframe(\\\"\\\").`;
};
const parseManualEvaluationInput = (value: string): ParsedManualResearchInput => {
  const jsonText = stripJsonFence(value);
  let parsed: unknown;
  try {
    parsed = JSON.parse(jsonText);
  } catch (nextError) {
    throw new Error(formatJsonParseError(jsonText, nextError));
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('AI evaluation must be a JSON object.');
  }
  const payload = parsed as Record<string, unknown>;
  const nestedWorkflow = payload.workflow;
  const workflow = !payload.recommendedAction
    && nestedWorkflow
    && typeof nestedWorkflow === 'object'
    && !Array.isArray(nestedWorkflow)
    ? { ...(nestedWorkflow as Record<string, unknown>) }
    : undefined;
  const evaluation = workflow ? { ...workflow } : { ...payload };
  const recommendedAction = typeof evaluation.recommendedAction === 'string'
    ? evaluation.recommendedAction.trim()
    : '';
  if (!recommendedAction) {
    throw new Error('AI evaluation requires recommendedAction.');
  }
  evaluation.recommendedAction = recommendedAction;
  for (const field of manualEvaluationNumberFields) {
    const raw = evaluation[field];
    if (raw === undefined || raw === null || raw === '') {
      continue;
    }
    const numeric = typeof raw === 'number' ? raw : Number(raw);
    if (!Number.isFinite(numeric)) {
      throw new Error(`AI evaluation field ${field} must be numeric.`);
    }
    evaluation[field] = numeric;
  }
  for (const field of manualEvaluationArrayFields) {
    const raw = evaluation[field];
    if (raw === undefined || raw === null) {
      continue;
    }
    if (!Array.isArray(raw) || raw.some((item) => typeof item !== 'string')) {
      throw new Error(`AI evaluation field ${field} must be a string array.`);
    }
  }
  for (const field of ['strategySummary', 'reasoningSummary']) {
    const raw = evaluation[field];
    if (raw !== undefined && raw !== null && typeof raw !== 'string') {
      throw new Error(`AI evaluation field ${field} must be a string.`);
    }
  }
  return { evaluation, workflow };
};
const statusBadgeText = (status: string): string => {
  const normalized = status.trim().toLowerCase();
  if (statusLabels[normalized]) {
    return statusLabels[normalized];
  }
  const withoutUser = normalized.startsWith('user_') ? normalized.slice(5) : normalized;
  if (statusLabels[withoutUser]) {
    return statusLabels[withoutUser];
  }
  return withoutUser
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((part) => part[0]?.toUpperCase() ?? '')
    .join('');
};
const statusMenuText = (status: string): string => {
  const normalized = status.trim().toLowerCase();
  const withoutUser = normalized.startsWith('user_') ? normalized.slice(5) : normalized;
  return statusMenuLabels[normalized]
    ?? statusMenuLabels[withoutUser]
    ?? normalized.split(/[_\s-]+/).filter(Boolean).map((part) => part[0]?.toUpperCase() + part.slice(1)).join(' ');
};
const decodeHtmlEntities = (value: string): string =>
  value
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'");
const trimUrlPunctuation = (value: string): { url: string; trailing: string } => {
  let url = value;
  let trailing = '';
  while (/[),.;:!?]$/.test(url)) {
    if (url.endsWith(')') && url.includes('(')) {
      break;
    }
    trailing = `${url.slice(-1)}${trailing}`;
    url = url.slice(0, -1);
  }
  return { url, trailing };
};
type MediaKind = 'image' | 'video' | 'audio';
type MediaDescriptor = {
  kind: MediaKind;
  url: string;
  label: string;
};
const imageFormats = new Set(['avif', 'gif', 'jpeg', 'jpg', 'png', 'svg', 'webp']);
const videoFormats = new Set(['m4v', 'mov', 'mp4', 'ogg', 'ogv', 'webm']);
const audioFormats = new Set(['aac', 'flac', 'm4a', 'mp3', 'oga', 'wav']);
const mediaDescriptor = (rawUrl: string, label?: string): MediaDescriptor | null => {
  const decoded = decodeHtmlEntities(rawUrl.trim());
  if (decoded.startsWith('data:image/')) {
    return { kind: 'image', url: decoded, label: label?.trim() || 'Pasted image' };
  }
  if (!isHttpUrl(decoded)) {
    return null;
  }
  try {
    const parsed = new URL(decoded);
    const pathnameExtension = parsed.pathname.split('.').pop()?.toLowerCase() ?? '';
    const formatParam = (parsed.searchParams.get('format') ?? '').toLowerCase();
    const extension = formatParam || pathnameExtension;
    const descriptorLabel = label?.trim() || decoded;
    if (imageFormats.has(extension)) {
      return { kind: 'image', url: decoded, label: descriptorLabel };
    }
    if (videoFormats.has(extension)) {
      return { kind: 'video', url: decoded, label: descriptorLabel };
    }
    if (audioFormats.has(extension)) {
      return { kind: 'audio', url: decoded, label: descriptorLabel };
    }
  } catch {
    return null;
  }
  return null;
};
const runKindLabel = (run: StudioResearchCollectRun): string =>
  run.runId.startsWith('crawl_') || run.sourcesRequested.includes('crawl') ? 'Crawl' : 'Collect';
const runProgressText = (run: StudioResearchCollectRun): string => {
  if (runKindLabel(run) === 'Crawl') {
    const running = run.items.filter((item) => item.status === 'running').length;
    const queued = run.items.filter((item) => item.status === 'queued').length;
    const completed = run.items.filter((item) => item.status === 'completed').length;
    const failed = run.items.filter((item) => item.status === 'failed').length;
    return `${completed} completed · ${running} running · ${queued} queued · ${failed} failed`;
  }
  return `${run.totalCreated} created · ${run.totalDuplicates} dup · ${run.totalFailed} failed`;
};
const runOutcomeText = (run: StudioResearchCollectRun): string | null => {
  if (run.status === 'completed' || run.status === 'completed_with_errors') {
    const completed = run.items.filter((item) => item.status === 'completed').length;
    const failed = run.items.filter((item) => item.status === 'failed').length;
    return failed > 0
      ? `Finished with ${completed} completed and ${failed} failed.`
      : `Finished successfully with ${completed} completed.`;
  }
  if (run.status === 'failed') {
    return 'Crawl failed.';
  }
  const latestLog = run.logs[run.logs.length - 1]?.trim();
  return latestLog || null;
};
const batchNumber = (value: Record<string, unknown> | null | undefined, key: string): number => {
  const raw = value?.[key];
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : Number(raw || 0) || 0;
};
const batchText = (value: Record<string, unknown>, key: string): string => {
  const raw = value[key];
  return typeof raw === 'string' && raw.trim() ? raw.trim() : 'n/a';
};
const batchScoreLabels: Record<string, string> = {
  overallScore: 'Overall',
  researchValueScore: 'Research',
  clarityScore: 'Clarity',
  implementabilityScore: 'Implementability',
  riskScore: 'Risk',
  overfittingRiskScore: 'Overfitting risk',
  sourceReliabilityScore: 'Source reliability',
  studioCompatibilityScore: 'Studio compatibility'
};
const batchScoreText = (item: Record<string, unknown>): string => {
  const nested = item.scores;
  const scores = isRecord(nested) ? nested : item;
  return Object.entries(batchScoreLabels)
    .flatMap(([key, label]) => {
      const value = scores[key];
      return typeof value === 'number' && Number.isFinite(value) ? [`${label} ${value.toFixed(0)}`] : [];
    })
    .join(' · ') || 'No scores returned';
};
const batchStatusLabel = (status: string | null | undefined): string => {
  switch (status) {
    case 'idle':
      return 'not started';
    case 'queued':
      return 'queued';
    case 'running':
      return 'running';
    case 'paused':
      return 'paused';
    case 'completed':
      return 'completed';
    case 'completed_with_errors':
      return 'completed with errors';
    case 'failed':
      return 'failed';
    default:
      return status?.trim() || 'not started';
  }
};
const batchRemainingTaskCounts = (run: StudioResearchBatchRun): {
  crawl: number;
  evaluate: number;
  workflow: number;
  total: number;
} => {
  const crawl = Math.max(0, batchNumber(run.initial, 'needCrawl') - batchNumber(run.totals, 'crawled'));
  const evaluate = Math.max(0, batchNumber(run.initial, 'needEvaluate') - batchNumber(run.totals, 'evaluated'));
  const workflow = Math.max(0, batchNumber(run.initial, 'needWorkflow') - batchNumber(run.totals, 'workflowGenerated'));
  return { crawl, evaluate, workflow, total: crawl + evaluate + workflow };
};
const batchCurrentWorkText = (run: StudioResearchBatchRun): string =>
  run.currentSourceId ? `current idea ${run.currentSourceId}` : 'waiting for the next idea';
const batchResumeFeedback = (previousStatus: string | null | undefined, run: StudioResearchBatchRun): string => {
  const remaining = batchRemainingTaskCounts(run);
  return [
    `Idea batch resumed from ${batchStatusLabel(previousStatus)}.`,
    `Processing ${batchCurrentWorkText(run)}.`,
    `${remaining.total} tasks remaining: crawl ${remaining.crawl}, evaluate ${remaining.evaluate}, workflow ${remaining.workflow}.`
  ].join(' ');
};
const batchCurrentIdeaLabel = (run: StudioResearchBatchRun, sources: StudioResearchSource[]): string => {
  const title = run.currentSourceTitle?.trim()
    || sources.find((source) => source.sourceId === run.currentSourceId)?.title?.trim();
  return title || run.currentSourceId || '-';
};
const sourceString = (source: Record<string, unknown>, key: string): string | null => {
  const value = source[key];
  return typeof value === 'string' && value.trim() ? value.trim() : null;
};
const needsCrawl = (source: StudioResearchSource): boolean => {
  if (source.sourceType === 'tradingview' && !sourceString(source.source, 'pinescript')) {
    return true;
  }
  const crawlStatus = sourceString(source.source, 'crawlStatus');
  if (crawlStatus) {
    return crawlStatus !== 'completed';
  }
  return ['crawl_pending', 'crawl_failed'].includes(source.processingStatus);
};
const hasCompletedEvaluation = (source: StudioResearchSource): boolean => {
  if (!source.latestEvaluation) {
    return false;
  }
  return JSON.stringify(source.latestEvaluation).trim().length > 10;
};
const subtitleJobFromSource = (source: StudioResearchSource | null | undefined): SubtitleJobState | null => {
  if (!source || source.sourceType !== 'youtube') {
    return null;
  }
  const status = sourceString(source.source, 'subtitleStatus');
  if (!status || !['queued', 'running', 'completed', 'failed'].includes(status)) {
    return null;
  }
  const error = sourceString(source.source, 'subtitleError');
  const language = sourceString(source.source, 'subtitleLanguage') ?? undefined;
  const format = sourceString(source.source, 'subtitleFormat') ?? undefined;
  const subtitleSource = sourceString(source.source, 'subtitleSource') ?? undefined;
  const updatedAt = (
    sourceString(source.source, 'subtitleGeneratedAt')
    ?? sourceString(source.source, 'subtitleFailedAt')
    ?? sourceString(source.source, 'subtitleStartedAt')
    ?? sourceString(source.source, 'subtitleQueuedAt')
    ?? ''
  );
  return {
    status: status as SubtitleJobStatus,
    message: error || (
      status === 'completed'
        ? 'Subtitles saved.'
        : status === 'failed'
          ? 'Subtitle generation failed.'
          : status === 'running'
            ? 'Downloading subtitles...'
            : 'Subtitle generation queued.'
    ),
    language,
    format,
    source: subtitleSource,
    updatedAt
  };
};
const subtitleStatusLabel = (status: SubtitleJobStatus): string => {
  if (status === 'queued') {
    return 'Queued';
  }
  if (status === 'running') {
    return 'Running';
  }
  if (status === 'completed') {
    return 'Completed';
  }
  return 'Failed';
};
const subtitleStatusClass = (status: SubtitleJobStatus): string => {
  if (status === 'completed') {
    return styles.subtitleStatusCompleted;
  }
  if (status === 'failed') {
    return styles.subtitleStatusFailed;
  }
  return styles.subtitleStatusRunning;
};
const isRecord = (value: unknown): value is Record<string, unknown> =>
  Boolean(value && typeof value === 'object' && !Array.isArray(value));
const isResearchCollectRun = (value: unknown): value is StudioResearchCollectRun =>
  isRecord(value) && typeof value.runId === 'string' && typeof value.status === 'string' && Array.isArray(value.items);
const isResearchBatchRun = (value: unknown): value is StudioResearchBatchRun =>
  isRecord(value)
  && typeof value.runId === 'string'
  && typeof value.status === 'string'
  && Array.isArray(value.logs)
  && Array.isArray(value.errors);
const isResearchBatchSnapshot = (value: unknown): value is StudioResearchBatchSnapshot =>
  isRecord(value)
  && typeof value.status === 'string'
  && isRecord(value.initial)
  && isRecord(value.totals);
const isResearchSource = (value: unknown): value is StudioResearchSource =>
  isRecord(value) && typeof value.sourceId === 'string' && typeof value.sourceType === 'string' && typeof value.title === 'string';
const isResearchEventEnvelope = (envelope: Record<string, unknown>, topic: string): boolean => {
  const eventName = envelope.event ?? envelope.topic ?? envelope.channel;
  return eventName === topic;
};
const researchEventPayload = (envelope: Record<string, unknown>): Record<string, unknown> => {
  if (isRecord(envelope.payload)) {
    return envelope.payload;
  }
  return envelope;
};
const isBatchRouteNotFound = (error: unknown): boolean =>
  error instanceof StudioApiError
  && error.status === 404
  && typeof error.url === 'string'
  && error.url.includes('/strategy-studio/research/batch-runs');
const mergeCollectRun = (items: StudioResearchCollectRun[], run: StudioResearchCollectRun): StudioResearchCollectRun[] => {
  const existingIndex = items.findIndex((item) => item.runId === run.runId);
  if (existingIndex < 0) {
    return [run, ...items].slice(0, 5);
  }
  const next = [...items];
  next[existingIndex] = run;
  return next;
};
const mergeBatchRun = (items: StudioResearchBatchRun[], run: StudioResearchBatchRun): StudioResearchBatchRun[] => {
  const existingIndex = items.findIndex((item) => item.runId === run.runId);
  if (existingIndex < 0) {
    return [run, ...items].slice(0, 10);
  }
  const next = [...items];
  next[existingIndex] = run;
  return next;
};
const appendCollectRunLog = (run: StudioResearchCollectRun, message: string): StudioResearchCollectRun => {
  const normalized = message.trim();
  if (!normalized || run.logs[run.logs.length - 1] === normalized) {
    return run;
  }
  return { ...run, logs: [...run.logs, normalized] };
};
const appendEvaluationLog = (run: EvaluationRunState, message: string): EvaluationRunState => {
  const normalized = message.trim();
  if (!normalized || run.logs[run.logs.length - 1] === normalized) {
    return run;
  }
  return { ...run, logs: [...run.logs, normalized] };
};
const mergeSource = (items: StudioResearchSource[], source: StudioResearchSource): StudioResearchSource[] => {
  const existingIndex = items.findIndex((item) => item.sourceId === source.sourceId);
  if (existingIndex < 0) {
    return items;
  }
  const next = [...items];
  next[existingIndex] = source;
  return next;
};
type MarkdownBlock = {
  kind: 'heading' | 'list' | 'paragraph' | 'code';
  text: string;
  level?: number;
  ordered?: boolean;
  items?: string[];
};

const normalizeCompressedMarkdown = (markdown: string): string => {
  const normalized = markdown.replace(/\r\n/g, '\n');
  if (normalized.includes('\n')) {
    return normalized;
  }
  return normalized
    .replace(/\s+(#{1,4})\s+/g, '\n$1 ')
    .replace(/\s+(\d+\.)\s+(?=[A-Z0-9"'([])/g, '\n$1 ');
};

const splitCompressedHeading = (text: string): { title: string; rest: string } => {
  const trimmed = text.trim();
  const inlineEmphasis = /^(.+?)\s+(\*\*.+)$/.exec(trimmed);
  if (inlineEmphasis) {
    return { title: inlineEmphasis[1].trim(), rest: inlineEmphasis[2].trim() };
  }
  const sentenceStart = /^(.{3,80}?)\s+(This|The|It|Use|Uses|Open|Controls|Default|Lower|Higher|When|If|For)\b(.+)$/.exec(trimmed);
  if (sentenceStart) {
    return {
      title: sentenceStart[1].trim(),
      rest: `${sentenceStart[2]}${sentenceStart[3]}`.trim()
    };
  }
  return { title: trimmed, rest: '' };
};

const markdownBlocks = (markdown: string): MarkdownBlock[] => {
  const blocks: MarkdownBlock[] = [];
  const lines = normalizeCompressedMarkdown(markdown).split('\n');
  let paragraph: string[] = [];
  let list: string[] = [];
  let listOrdered = false;
  let code: string[] | null = null;
  const flushParagraph = () => {
    if (paragraph.length) {
      blocks.push({ kind: 'paragraph', text: paragraph.join(' ') });
      paragraph = [];
    }
  };
  const flushList = () => {
    if (list.length) {
      blocks.push({ kind: 'list', text: '', ordered: listOrdered, items: list });
      list = [];
      listOrdered = false;
    }
  };
  for (const rawLine of lines) {
    const line = rawLine.trimEnd();
    if (line.startsWith('```')) {
      flushParagraph();
      flushList();
      if (code) {
        blocks.push({ kind: 'code', text: code.join('\n') });
        code = null;
      } else {
        code = [];
      }
      continue;
    }
    if (code) {
      code.push(rawLine);
      continue;
    }
    if (!line.trim()) {
      flushParagraph();
      flushList();
      continue;
    }
    const heading = /^(#{1,4})\s+(.+)$/.exec(line);
    if (heading) {
      flushParagraph();
      flushList();
      const { title, rest } = splitCompressedHeading(heading[2]);
      blocks.push({ kind: 'heading', level: heading[1].length, text: title });
      if (rest) {
        paragraph.push(rest);
      }
      continue;
    }
    const listItem = /^([-*]|\d+\.)\s+(.+)$/.exec(line.trim());
    if (listItem) {
      flushParagraph();
      const ordered = /^\d+\.$/.test(listItem[1]);
      if (list.length && listOrdered !== ordered) {
        flushList();
      }
      listOrdered = ordered;
      list.push(listItem[2].trim());
      continue;
    }
    flushList();
    paragraph.push(line.trim());
  }
  flushParagraph();
  flushList();
  if (code) {
    blocks.push({ kind: 'code', text: code.join('\n') });
  }
  return blocks.slice(0, 80);
};

function StudioResearchInboxPage({
  isResearchAdmin = false,
  canUseResearchBatch = false,
  onOpenAgentForIdea,
  onOpenWorkflow,
  studioCloudConfig,
  onCreditAction
}: StudioResearchInboxPageProps = {}) {
  const dispatch = useAppDispatch();
  const [sources, setSources] = useState<StudioResearchSource[]>([]);
  const [sourcesPage, setSourcesPage] = useState(1);
  const [sourcesTotal, setSourcesTotal] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [settings, setSettings] = useState<StudioResearchSettings>(defaultSettings);
  const [mode, setMode] = useState<'inbox' | 'batch' | 'settings'>('inbox');
  const [feedback, setFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [settingsSaving, setSettingsSaving] = useState(false);
  const [generatingSubtitlesId, setGeneratingSubtitlesId] = useState<string | null>(null);
  const [subtitleJobs, setSubtitleJobs] = useState<Record<string, SubtitleJobState>>({});
  const [crawlingSourceId, setCrawlingSourceId] = useState<string | null>(null);
  const [evaluatingSourceId, setEvaluatingSourceId] = useState<string | null>(null);
  const [manualModalOpen, setManualModalOpen] = useState(false);
  const [manualInputTarget, setManualInputTarget] = useState<StudioResearchSource | null>(null);
  const [pinescriptModalOpen, setPinescriptModalOpen] = useState(false);
  const [subtitleModalOpen, setSubtitleModalOpen] = useState(false);
  const [subtitleProgressModalOpen, setSubtitleProgressModalOpen] = useState(false);
  const [jsonModalOpen, setJsonModalOpen] = useState(false);
  const [noteModalOpen, setNoteModalOpen] = useState(false);
  const [duplicateModalOpen, setDuplicateModalOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<StudioResearchSource | null>(null);
  const [deletingSourceId, setDeletingSourceId] = useState<string | null>(null);
  const [collectModalOpen, setCollectModalOpen] = useState(false);
  const [collecting, setCollecting] = useState(false);
  const [collectRuns, setCollectRuns] = useState<StudioResearchCollectRun[]>([]);
  const [runHistory, setRunHistory] = useState<StudioResearchRunHistoryItem[]>([]);
  const [activeCollectRun, setActiveCollectRun] = useState<StudioResearchCollectRun | null>(null);
  const [batchRuns, setBatchRuns] = useState<StudioResearchBatchRun[]>([]);
  const [activeBatchRun, setActiveBatchRun] = useState<StudioResearchBatchRun | null>(null);
  const [batchSnapshot, setBatchSnapshot] = useState<StudioResearchBatchSnapshot | null>(null);
  const [batchRunning, setBatchRunning] = useState(false);
  const [batchActionBusy, setBatchActionBusy] = useState<'pause' | 'resume' | 'cancel' | null>(null);
  const [evaluationModalOpen, setEvaluationModalOpen] = useState(false);
  const [activeEvaluationRun, setActiveEvaluationRun] = useState<EvaluationRunState | null>(null);
  const [sidebarTab, setSidebarTab] = useState<'ideas' | 'runs'>('ideas');
  const activeCollectRunIdRef = useRef<string | null>(null);
  const manualModalDismiss = useTopModalDismiss(manualModalOpen, () => setManualModalOpen(false));
  const sourceManualInputModalDismiss = useTopModalDismiss(Boolean(manualInputTarget), () => setManualInputTarget(null));
  const pinescriptModalDismiss = useTopModalDismiss(pinescriptModalOpen, () => setPinescriptModalOpen(false));
  const subtitleModalDismiss = useTopModalDismiss(subtitleModalOpen, () => setSubtitleModalOpen(false));
  const subtitleProgressModalDismiss = useTopModalDismiss(
    subtitleProgressModalOpen,
    () => setSubtitleProgressModalOpen(false)
  );
  const jsonModalDismiss = useTopModalDismiss(jsonModalOpen, () => setJsonModalOpen(false));
  const noteModalDismiss = useTopModalDismiss(noteModalOpen, () => setNoteModalOpen(false));
  const duplicateModalDismiss = useTopModalDismiss(duplicateModalOpen, () => setDuplicateModalOpen(false));
  const deleteConfirmModalDismiss = useTopModalDismiss(Boolean(deleteTarget), () => setDeleteTarget(null));
  const collectModalDismiss = useTopModalDismiss(collectModalOpen, () => setCollectModalOpen(false));
  const evaluationModalDismiss = useTopModalDismiss(evaluationModalOpen, () => setEvaluationModalOpen(false));
  const [manualInput, setManualInput] = useState('');
  const [sourceManualInput, setSourceManualInput] = useState('');
  const [sourceManualEvaluationInput, setSourceManualEvaluationInput] = useState('');
  const [sourceManualInputError, setSourceManualInputError] = useState<string | null>(null);
  const [sourceManualPinescriptInput, setSourceManualPinescriptInput] = useState('');
  const [sourceManualInputImages, setSourceManualInputImages] = useState<string[]>([]);
  const [savingManualInputSourceId, setSavingManualInputSourceId] = useState<string | null>(null);
  const [filters, setFilters] = useState({
    status: '',
    sourceType: '',
    query: ''
  });
  const [searchText, setSearchText] = useState('');
  const [searchHistory, setSearchHistory] = useState<string[]>(() => readResearchSearchHistory());
  const [missingWorkflowIds, setMissingWorkflowIds] = useState<Set<string>>(() => new Set());
  const [noteText, setNoteText] = useState('');
  const [duplicateOfSourceId, setDuplicateOfSourceId] = useState('');
  const researchGuide = useOnceGuidance('research-layout-v1', true);
  const ideaGuide = useOnceGuidance('research-idea-actions-v1', Boolean(selectedId));
  const listScrollRef = useRef<HTMLDivElement | null>(null);
  const ideaStatusMenuRef = useRef<HTMLDetailsElement | null>(null);

  const selectCollectRun = useCallback((run: StudioResearchCollectRun | null) => {
    activeCollectRunIdRef.current = run?.runId ?? null;
    setActiveCollectRun(run);
  }, []);

  const selected = useMemo(
    () => sources.find((item) => item.sourceId === selectedId) ?? sources[0] ?? null,
    [selectedId, sources]
  );

  useEffect(() => {
    const closeMenu = () => ideaStatusMenuRef.current?.removeAttribute('open');
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && ideaStatusMenuRef.current?.open) {
        event.preventDefault();
        closeMenu();
      }
    };
    const closeOnOutsidePointer = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Node && ideaStatusMenuRef.current?.contains(target)) {
        return;
      }
      closeMenu();
    };
    document.addEventListener('keydown', closeOnEscape);
    document.addEventListener('pointerdown', closeOnOutsidePointer);
    return () => {
      document.removeEventListener('keydown', closeOnEscape);
      document.removeEventListener('pointerdown', closeOnOutsidePointer);
    };
  }, [selected?.sourceId]);
  const sourceTitleById = useCallback((sourceId: string): string => (
    sources.find((item) => item.sourceId === sourceId)?.title ?? sourceId
  ), [sources]);
  const updateEvaluationRun = useCallback((
    sourceId: string,
    status: EvaluationRunStatus,
    message: string,
    options: { source?: StudioResearchSource | null; evaluation?: Record<string, unknown> | null; resetLogs?: boolean } = {}
  ) => {
    const updatedAt = new Date().toISOString();
    const title = options.source?.title ?? sourceTitleById(sourceId);
    setActiveEvaluationRun((current) => {
      const base: EvaluationRunState = current?.sourceId === sourceId && !options.resetLogs ? current : {
        sourceId,
        title,
        status,
        message,
        updatedAt,
        evaluation: null,
        logs: []
      };
      return appendEvaluationLog({
        ...base,
        title,
        status,
        message,
        updatedAt,
        evaluation: options.evaluation ?? options.source?.latestEvaluation ?? base.evaluation ?? null
      }, `${formatDateTime(updatedAt)} · ${status}: ${message}`);
    });
  }, [sourceTitleById]);
  const activeCollectRunOutcome = useMemo(
    () => activeCollectRun ? runOutcomeText(activeCollectRun) : null,
    [activeCollectRun]
  );
  const selectedMediaUrls = useMemo(() => {
    const raw = selected?.source?.mediaUrls;
    return Array.isArray(raw) ? raw.map((item) => String(item)).filter(Boolean) : [];
  }, [selected]);
  const selectedYoutubeEmbedUrl = useMemo(
    () => selected?.sourceType === 'youtube' ? youtubeEmbedUrl(selected.url) : null,
    [selected]
  );
  const selectedReadmeMarkdown = useMemo(() => {
    const raw = selected?.source?.githubReadmeMarkdown;
    return typeof raw === 'string' ? raw.trim() : '';
  }, [selected]);
  const selectedDescriptionMarkdown = useMemo(() => {
    const raw = selected?.source?.description;
    return typeof raw === 'string' ? raw.trim() : '';
  }, [selected]);
  const selectedDescriptionBlocks = useMemo(
    () => selectedDescriptionMarkdown ? markdownBlocks(selectedDescriptionMarkdown) : [],
    [selectedDescriptionMarkdown]
  );
  const selectedPinescript = useMemo(() => {
    const raw = selected?.source?.pinescript;
    return typeof raw === 'string' ? raw.trim() : '';
  }, [selected]);
  const selectedSubtitleText = useMemo(() => {
    const raw = selected?.source?.subtitleText;
    return typeof raw === 'string' ? raw.trim() : '';
  }, [selected]);
  const selectedSubtitleJob = useMemo(() => {
    if (!selected) {
      return null;
    }
    return subtitleJobs[selected.sourceId] ?? subtitleJobFromSource(selected);
  }, [selected, subtitleJobs]);
  const researchBatchEnabled = isResearchAdmin || canUseResearchBatch;
  const manualInputIsUrlBatch = useMemo(() => {
    const lines = manualInput.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    return researchBatchEnabled && lines.length > 0 && lines.every(isHttpUrl);
  }, [researchBatchEnabled, manualInput]);

  const loadSources = useCallback(async (page: number, append = false) => {
    if (append) {
      setLoadingMore(true);
    } else {
      setLoading(true);
    }
    setError(null);
    try {
      const sourcePayload = await fetchResearchSources({
        status: filters.status || undefined,
        sourceType: filters.sourceType || undefined,
        query: filters.query || undefined,
        page,
        pageSize: researchPageSize
      });
      setSources((current) => append ? [...current, ...sourcePayload.items] : sourcePayload.items);
      setSourcesPage(sourcePayload.page);
      setSourcesTotal(sourcePayload.total);
      if (!append && filters.query && sourcePayload.total > 0) {
        setSearchHistory((current) => {
          const nextHistory = addResearchSearchHistoryItem(current, filters.query);
          writeResearchSearchHistory(nextHistory);
          return nextHistory;
        });
      }
      setSelectedId((current) => {
        if (append) {
          return current;
        }
        return current && sourcePayload.items.some((item) => item.sourceId === current)
          ? current
          : sourcePayload.items[0]?.sourceId ?? null;
      });
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to load research ideas.');
    } finally {
      if (append) {
        setLoadingMore(false);
      } else {
        setLoading(false);
      }
    }
  }, [filters.query, filters.sourceType, filters.status]);

  const applySearch = () => {
    setFilters((current) => ({ ...current, query: searchText.trim() }));
  };

  const applySearchHistory = (value: string) => {
    const nextQuery = value.trim();
    setSearchText(nextQuery);
    setFilters((current) => ({ ...current, query: nextQuery }));
  };

  const removeSearchHistory = (value: string) => {
    setSearchHistory((current) => {
      const nextHistory = current.filter((item) => item !== value);
      writeResearchSearchHistory(nextHistory);
      return nextHistory;
    });
  };

  const loadSettingsAndRuns = useCallback(async () => {
    if (!researchBatchEnabled) {
      setSettings(defaultSettings);
      setCollectRuns([]);
      setRunHistory([]);
      setBatchRuns([]);
      setActiveBatchRun(null);
      setBatchSnapshot(null);
      selectCollectRun(null);
      return;
    }
    const [settingsPayload, collectRunsPayload, batchSnapshotPayload, runHistoryPayload] = await Promise.all([
      isResearchAdmin ? fetchResearchSettings() : Promise.resolve({ settings: defaultSettings }),
      fetchResearchCollectRuns({ pageSize: 5 }),
      fetchResearchBatchSnapshot(),
      fetchResearchRuns({ pageSize: 20 })
    ]);
    let batchRunsPayload: { items: StudioResearchBatchRun[]; total: number } = { items: [], total: 0 };
    try {
      batchRunsPayload = await fetchResearchBatchRuns({ pageSize: 10 });
    } catch (nextError) {
      if (!isBatchRouteNotFound(nextError)) {
        throw nextError;
      }
    }
    setSettings(settingsPayload.settings);
    setCollectRuns(collectRunsPayload.items);
    setRunHistory(runHistoryPayload.items);
    setBatchSnapshot(batchSnapshotPayload);
    setBatchRuns(batchRunsPayload.items);
    setActiveBatchRun((current) => current
      ? batchRunsPayload.items.find((run) => run.runId === current.runId) ?? current
      : batchRunsPayload.items[0] ?? null);
    setActiveCollectRun((current) => {
      if (!current) {
        return current;
      }
      const next = collectRunsPayload.items.find((run) => run.runId === current.runId) ?? current;
      activeCollectRunIdRef.current = next.runId;
      return next;
    });
  }, [isResearchAdmin, researchBatchEnabled, selectCollectRun]);

  const loadCollectRuns = useCallback(async () => {
    if (!researchBatchEnabled) {
      setCollectRuns([]);
      selectCollectRun(null);
      return [];
    }
    const collectRunsPayload = await fetchResearchCollectRuns({ pageSize: 5 });
    setCollectRuns(collectRunsPayload.items);
    setActiveCollectRun((current) => {
      if (!current) {
        return current;
      }
      const next = collectRunsPayload.items.find((run) => run.runId === current.runId) ?? current;
      activeCollectRunIdRef.current = next.runId;
      return next;
    });
    return collectRunsPayload.items;
  }, [researchBatchEnabled, selectCollectRun]);

  const loadBatchRuns = useCallback(async () => {
    if (!researchBatchEnabled) {
      setBatchSnapshot(null);
      setBatchRuns([]);
      setActiveBatchRun(null);
      return [];
    }
    let batchRunsPayload: { items: StudioResearchBatchRun[]; total: number } = { items: [], total: 0 };
    const batchSnapshotPayload = await fetchResearchBatchSnapshot();
    try {
      batchRunsPayload = await fetchResearchBatchRuns({ pageSize: 10 });
    } catch (nextError) {
      if (!isBatchRouteNotFound(nextError)) {
        throw nextError;
      }
    }
    setBatchSnapshot(batchSnapshotPayload);
    setBatchRuns(batchRunsPayload.items);
    setActiveBatchRun((current) => current
      ? batchRunsPayload.items.find((run) => run.runId === current.runId) ?? batchRunsPayload.items[0] ?? current
      : batchRunsPayload.items[0] ?? null);
    return batchRunsPayload.items;
  }, [researchBatchEnabled]);

  const refreshInitial = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      await loadSettingsAndRuns();
      await loadSources(1, false);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to load research inbox.');
    } finally {
      setLoading(false);
    }
  }, [loadSettingsAndRuns, loadSources]);

  useEffect(() => {
    void refreshInitial();
  }, [refreshInitial]);

  useEffect(() => {
    const topic = 'strategy_studio.research';
    let subscribed = false;
    const sendSubscribe = (handle: ReturnType<typeof subscribeWebSocket>) => {
      if (!subscribed && handle.send({ action: 'subscribe', topics: [topic] })) {
        subscribed = true;
      }
    };
    const subscription = subscribeWebSocket({
      name: 'strategy-studio-research-events',
      path: '/strategy-studio/ws/events',
      onOpen: () => {
        subscribed = false;
        sendSubscribe(subscription);
      },
      onMessage: (raw) => {
        let parsed: unknown;
        try {
          parsed = JSON.parse(raw);
        } catch {
          return;
        }
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          return;
        }
        const envelope = parsed as Record<string, unknown>;
        if (envelope.type === 'event' && isResearchEventEnvelope(envelope, topic)) {
          const payload = researchEventPayload(envelope);
          const run = payload.run;
          const batchSnapshotPayload = payload.batchSnapshot;
          const source = payload.source;
          const eventType = typeof payload.eventType === 'string' ? payload.eventType : '';
          if (isResearchBatchRun(run) || isResearchCollectRun(run)) {
            void fetchResearchRuns({ pageSize: 20 })
              .then((response) => setRunHistory(response.items))
              .catch(() => undefined);
          }
          if (isResearchBatchRun(run)) {
            setBatchRuns((current) => mergeBatchRun(current, run));
            setActiveBatchRun((current) => {
              if (!current || current.runId === run.runId || ['queued', 'running', 'paused'].includes(run.status)) {
                return run;
              }
              return current;
            });
            setBatchSnapshot({
              status: run.status,
              initial: run.initial,
              totals: run.totals
            });
            setBatchRunning(['queued', 'running', 'paused'].includes(run.status));
          } else if (isResearchBatchSnapshot(batchSnapshotPayload)) {
            setBatchSnapshot(batchSnapshotPayload);
          }
          const eventSourceId = typeof payload.sourceId === 'string'
            ? payload.sourceId
            : isResearchSource(source) ? source.sourceId : null;
          if (isResearchCollectRun(run)) {
            setCollectRuns((current) => mergeCollectRun(current, run));
            setActiveCollectRun((current) => {
              if (current?.runId === run.runId || activeCollectRunIdRef.current === run.runId) {
                activeCollectRunIdRef.current = run.runId;
                return run;
              }
              return current;
            });
          }
          if (isResearchSource(source)) {
            setSources((current) => mergeSource(current, source));
          }
          if (eventType === 'research.crawl.queued' || eventType === 'research.crawl.running' || eventType === 'research.crawl.started') {
            if (eventSourceId) {
              setCrawlingSourceId(eventSourceId);
            }
            if (eventType === 'research.crawl.running') {
              setFeedback('Crawl started.');
            }
          }
          if (eventType === 'research.crawl.progress') {
            const message = typeof payload.message === 'string' ? payload.message.trim() : '';
            const runId = typeof payload.runId === 'string'
              ? payload.runId
              : isResearchCollectRun(run) ? run.runId : activeCollectRunIdRef.current;
            if (message && runId) {
              setCollectRuns((current) => current.map((item) => (
                item.runId === runId ? appendCollectRunLog(item, message) : item
              )));
              setActiveCollectRun((current) => {
                if (current?.runId === runId || activeCollectRunIdRef.current === runId) {
                  activeCollectRunIdRef.current = runId;
                  return current ? appendCollectRunLog(current, message) : current;
                }
                return current;
              });
            }
          }
          if (eventType === 'research.crawl.completed') {
            if (eventSourceId) {
              setCrawlingSourceId((current) => current === eventSourceId ? null : current);
            }
            const title = typeof payload.title === 'string' && payload.title.trim() ? payload.title.trim() : '';
            setFeedback(title ? `Crawl completed: ${title}` : 'Crawl completed.');
          }
          if (eventType === 'research.crawl.failed') {
            if (eventSourceId) {
              setCrawlingSourceId((current) => current === eventSourceId ? null : current);
            }
            const message = typeof payload.error === 'string' && payload.error.trim()
              ? payload.error.trim()
              : 'Crawl failed.';
            dispatch(addToast({ message, variant: 'warning', duration: 5000 }));
          }
          if (eventType === 'research.evaluation.queued' || eventType === 'research.evaluation.started') {
            if (eventSourceId) {
              setEvaluatingSourceId(eventSourceId);
              setEvaluationModalOpen(true);
              updateEvaluationRun(
                eventSourceId,
                eventType === 'research.evaluation.started' ? 'running' : 'queued',
                eventType === 'research.evaluation.started' ? 'Evaluation request sent to LLM.' : 'Evaluation queued.',
                { source: isResearchSource(source) ? source : null }
              );
            }
            if (eventType === 'research.evaluation.started') {
              setFeedback('Evaluation started.');
            }
          }
          if (eventType === 'research.evaluation.completed') {
            if (eventSourceId) {
              setEvaluatingSourceId((current) => current === eventSourceId ? null : current);
              const evaluation = isRecord(payload.evaluation) ? payload.evaluation : isResearchSource(source) ? source.latestEvaluation ?? null : null;
              updateEvaluationRun(eventSourceId, 'completed', 'Evaluation saved to idea.', {
                source: isResearchSource(source) ? source : null,
                evaluation
              });
              if (evaluation) {
                setSources((current) => current.map((item) => (
                  item.sourceId === eventSourceId
                    ? { ...item, processingStatus: 'evaluated', latestEvaluation: evaluation }
                    : item
                )));
              }
            }
            setFeedback('Evaluation completed.');
          }
          if (eventType === 'research.evaluation.failed') {
            if (eventSourceId) {
              setEvaluatingSourceId((current) => current === eventSourceId ? null : current);
            }
            const message = typeof payload.error === 'string' && payload.error.trim()
              ? payload.error.trim()
              : 'Evaluation failed.';
            if (eventSourceId) {
              setEvaluationModalOpen(true);
              updateEvaluationRun(eventSourceId, 'failed', message, { source: isResearchSource(source) ? source : null });
            }
            dispatch(addToast({
              message,
              variant: 'warning',
              duration: 3000
            }));
          }
          if (eventType === 'research.subtitles.queued' || eventType === 'research.subtitles.started') {
            if (eventSourceId) {
              setGeneratingSubtitlesId(eventSourceId);
              const status = eventType === 'research.subtitles.started' ? 'running' : 'queued';
              setSubtitleJobs((current) => ({
                ...current,
                [eventSourceId]: {
                  status,
                  message: status === 'running' ? 'Downloading subtitles...' : 'Subtitle generation queued.',
                  updatedAt: new Date().toISOString()
                }
              }));
            }
            if (eventType === 'research.subtitles.started') {
              dispatch(addToast({
                message: 'Subtitle download started.',
                variant: 'success',
                duration: 3000
              }));
            }
          }
          if (eventType === 'research.subtitles.completed') {
            if (eventSourceId) {
              setGeneratingSubtitlesId((current) => current === eventSourceId ? null : current);
            }
            const language = typeof payload.subtitleLanguage === 'string' && payload.subtitleLanguage.trim()
              ? payload.subtitleLanguage.trim()
              : '';
            const format = typeof payload.subtitleFormat === 'string' && payload.subtitleFormat.trim()
              ? payload.subtitleFormat.trim()
              : '';
            const subtitleSource = typeof payload.subtitleSource === 'string' && payload.subtitleSource.trim()
              ? payload.subtitleSource.trim()
              : '';
            if (eventSourceId) {
              setSubtitleJobs((current) => ({
                ...current,
                [eventSourceId]: {
                  status: 'completed',
                  message: `Subtitles saved${language ? ` (${language})` : ''}.`,
                  language: language || undefined,
                  format: format || undefined,
                  source: subtitleSource || undefined,
                  updatedAt: new Date().toISOString()
                }
              }));
            }
            dispatch(addToast({
              message: `Subtitles saved${language ? ` (${language})` : ''}.`,
              variant: 'success',
              duration: 3000
            }));
          }
          if (eventType === 'research.subtitles.failed') {
            if (eventSourceId) {
              setGeneratingSubtitlesId((current) => current === eventSourceId ? null : current);
            }
            const message = typeof payload.error === 'string' && payload.error.trim()
              ? payload.error.trim()
              : 'Failed to generate subtitles.';
            if (eventSourceId) {
              setSubtitleJobs((current) => ({
                ...current,
                [eventSourceId]: {
                  status: 'failed',
                  message,
                  updatedAt: new Date().toISOString()
                }
              }));
            }
            dispatch(addToast({ message, variant: 'warning', duration: 5000 }));
          }
        } else if (envelope.type === 'error') {
          const message = typeof envelope.message === 'string' ? envelope.message : '';
          if (message.includes(topic)) {
            setError(`Research realtime update failed: ${message}`);
          }
        }
      },
      onClose: () => {
        subscribed = false;
      }
    });
    sendSubscribe(subscription);
    return () => {
      if (subscribed) {
        subscription.send({ action: 'unsubscribe', topics: [topic] });
      }
      subscription.dispose();
    };
  }, [dispatch, updateEvaluationRun]);

  useEffect(() => {
    if (!selected || selected.sourceType !== 'github' || selectedReadmeMarkdown) {
      return;
    }
    let cancelled = false;
    const loadSourceDetail = async () => {
      try {
        const result = await fetchResearchSource(selected.sourceId);
        if (cancelled) {
          return;
        }
        setSources((current) => current.map((item) => item.sourceId === result.source.sourceId ? result.source : item));
      } catch (nextError) {
        if (!cancelled) {
          setError(nextError instanceof Error ? nextError.message : 'Failed to load GitHub README.');
        }
      }
    };
    void loadSourceDetail();
    return () => {
      cancelled = true;
    };
  }, [selected, selectedReadmeMarkdown]);

  useEffect(() => {
    if (!feedback) {
      return;
    }
    dispatch(addToast({ message: feedback, variant: 'success', duration: 3000 }));
  }, [dispatch, feedback]);

  useEffect(() => {
    if (!error) {
      return;
    }
    dispatch(addToast({ message: error, variant: 'error', duration: 3000 }));
  }, [dispatch, error]);

  useEffect(() => {
    if (!researchBatchEnabled && mode !== 'inbox') {
      setMode('inbox');
    } else if (!isResearchAdmin && mode === 'settings') {
      setMode('batch');
    }
    if (!researchBatchEnabled && sidebarTab !== 'ideas') {
      setSidebarTab('ideas');
    }
  }, [isResearchAdmin, mode, researchBatchEnabled, sidebarTab]);

  const submitManualIdea = async () => {
    if (!manualInput.trim()) {
      dispatch(addToast({ message: 'Idea content or URLs are required.', variant: 'warning', duration: 5000 }));
      return;
    }
    const lines = manualInput.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    if (!researchBatchEnabled && lines.length > 1 && lines.every(isHttpUrl)) {
      dispatch(addToast({ message: 'Batch URL crawl requires Studio Pro.', variant: 'warning', duration: 5000 }));
      return;
    }
    setError(null);
    setFeedback(null);
    try {
      const response = await createResearchSourcesFromInput({ content: manualInput });
      setManualInput('');
      setManualModalOpen(false);
      setFeedback(
        manualInputIsUrlBatch
          ? `${response.sources.length} crawl ${response.sources.length === 1 ? 'job' : 'jobs'} queued.`
          : 'Idea saved.'
      );
      await loadSources(1, false);
      setSelectedId(response.sources[0]?.sourceId ?? null);
      const runId = response.sources.map((source) => sourceString(source.source, 'crawlRunId')).find(Boolean);
      if (researchBatchEnabled && manualInputIsUrlBatch && runId) {
        const runs = await fetchResearchCollectRuns({ pageSize: 5 });
        setCollectRuns(runs.items);
        selectCollectRun(runs.items.find((run) => run.runId === runId) ?? null);
        setSidebarTab('runs');
        setCollectModalOpen(true);
      }
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to save idea.');
    }
  };

  const runCollect = async () => {
    if (!researchBatchEnabled) {
      dispatch(addToast({ message: 'Batch idea collection requires Studio Pro.', variant: 'warning', duration: 5000 }));
      return;
    }
    onCreditAction?.();
    setError(null);
    setFeedback(null);
    setCollectModalOpen(true);
    setCollecting(true);
    selectCollectRun({
      runId: 'starting',
      status: 'running',
      sourcesRequested: settings.allowedSources.filter((source) => source !== 'manual'),
      totalFound: 0,
      totalCreated: 0,
      totalDuplicates: 0,
      totalFailed: 0,
      items: [],
      logs: ['starting collect run...']
    });
    try {
      const result = await createResearchCollectRun({
        sourceTypes: settings.allowedSources.filter((source) => source !== 'manual'),
        maxSources: settings.maxSourcesPerRun,
        sourceUrls: settings.sourceUrls
      });
      selectCollectRun(result.run);
      setFeedback(`Collect run ${result.run.status}.`);
      await loadSources(1, false);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to run research collection.');
      setActiveCollectRun((current) => current ? {
        ...current,
        status: 'failed',
        logs: [...current.logs, nextError instanceof Error ? nextError.message : 'Failed to run research collection.']
      } : current);
    } finally {
      setCollecting(false);
    }
  };

  const runBatchProcessing = async () => {
    if (!researchBatchEnabled) {
      dispatch(addToast({ message: 'Batch processing requires Studio Pro.', variant: 'warning', duration: 5000 }));
      return;
    }
    setError(null);
    setFeedback(null);
    setBatchRunning(true);
    try {
      const result = await startResearchBatchRun();
      setActiveBatchRun(result.run);
      setBatchSnapshot({ status: result.run.status, initial: result.run.initial, totals: result.run.totals });
      setBatchRuns((current) => mergeBatchRun(current, result.run));
      setFeedback('Idea batch processing started.');
      try {
        const latest = await fetchLatestResearchBatchRun();
        setActiveBatchRun(latest.run);
        setBatchSnapshot({ status: latest.run.status, initial: latest.run.initial, totals: latest.run.totals });
        setBatchRuns((current) => mergeBatchRun(current, latest.run));
      } catch {
        // The start response already contains the batch run.
      }
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to start idea batch processing.');
    } finally {
      setBatchRunning(false);
    }
  };

  const applyBatchRunUpdate = (run: StudioResearchBatchRun) => {
    setActiveBatchRun(run);
    setBatchRuns((current) => mergeBatchRun(current, run));
    setBatchSnapshot({ status: run.status, initial: run.initial, totals: run.totals });
    setBatchRunning(['queued', 'running', 'paused'].includes(run.status));
  };

  const pauseBatchProcessing = async () => {
    if (!activeBatchRun) {
      return;
    }
    setError(null);
    setBatchActionBusy('pause');
    try {
      const result = await pauseResearchBatchRun(activeBatchRun.runId);
      applyBatchRunUpdate(result.run);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to pause idea batch processing.');
    } finally {
      setBatchActionBusy(null);
    }
  };

  const resumeBatchProcessing = async () => {
    if (!activeBatchRun) {
      return;
    }
    setError(null);
    setFeedback(null);
    setBatchActionBusy('resume');
    const previousStatus = activeBatchRun.status;
    try {
      const result = await resumeResearchBatchRun(activeBatchRun.runId);
      applyBatchRunUpdate(result.run);
      setFeedback(batchResumeFeedback(previousStatus, result.run));
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to resume idea batch processing.');
    } finally {
      setBatchActionBusy(null);
    }
  };

  const cancelBatchProcessing = async () => {
    if (!activeBatchRun) {
      return;
    }
    setError(null);
    setBatchActionBusy('cancel');
    try {
      const result = await cancelResearchBatchRun(activeBatchRun.runId);
      applyBatchRunUpdate(result.run);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to cancel idea batch processing.');
    } finally {
      setBatchActionBusy(null);
    }
  };

  const runEvaluation = async (sourceId: string) => {
    onCreditAction?.();
    setError(null);
    setFeedback(null);
    setEvaluatingSourceId(sourceId);
    setEvaluationModalOpen(true);
    updateEvaluationRun(sourceId, 'queued', 'Queueing evaluation request.', { resetLogs: true });
    try {
      const result = await evaluateResearchSource(sourceId);
      if (!result.ok) {
        setEvaluatingSourceId((current) => current === sourceId ? null : current);
        const message = result.error || 'Evaluation failed.';
        updateEvaluationRun(sourceId, 'failed', message, { source: result.source ?? null });
        dispatch(addToast({ message, variant: 'warning', duration: 5000 }));
        return;
      }
      if (result.source) {
        setSources((current) => mergeSource(current, result.source as StudioResearchSource));
      }
      const message = result.status === 'queued' ? 'Evaluation queued.' : 'Evaluation started.';
      updateEvaluationRun(sourceId, result.status === 'queued' ? 'queued' : 'running', message, {
        source: result.source ?? null,
        evaluation: result.evaluation ?? null
      });
      setFeedback(message);
    } catch (nextError) {
      setEvaluatingSourceId((current) => current === sourceId ? null : current);
      const message = nextError instanceof Error ? nextError.message : 'Failed to queue evaluation.';
      updateEvaluationRun(sourceId, 'failed', message);
      dispatch(addToast({ message, variant: 'error', duration: 3000 }));
      setError(message);
    }
  };

  const openManualInputForSource = (source: StudioResearchSource) => {
    const currentText =
      typeof source.source.description === 'string'
        ? source.source.description
        : typeof source.source.manualInputText === 'string'
          ? source.source.manualInputText
          : '';
    setSourceManualInput(currentText);
    setSourceManualEvaluationInput('');
    setSourceManualInputError(null);
    setSourceManualPinescriptInput(
      typeof source.source.pinescript === 'string' ? source.source.pinescript : ''
    );
    setSourceManualInputImages([]);
    setManualInputTarget(source);
  };
  const openNotesForSource = (source: StudioResearchSource) => {
    setNoteText(sourceString(source.source, 'notes') ?? '');
    setNoteModalOpen(true);
  };

  const readPastedImage = (file: File): Promise<string> =>
    new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const value = typeof reader.result === 'string' ? reader.result : '';
        value ? resolve(value) : reject(new Error('Failed to read pasted image.'));
      };
      reader.onerror = () => reject(new Error('Failed to read pasted image.'));
      reader.readAsDataURL(file);
    });

  const handleSourceManualInputPaste = async (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const files = Array.from(event.clipboardData.files).filter((file) => file.type.startsWith('image/'));
    if (!files.length) {
      return;
    }
    try {
      const images = await Promise.all(files.map((file) => readPastedImage(file)));
      setSourceManualInputImages((current) => [...current, ...images]);
      setFeedback(`${files.length} pasted ${files.length === 1 ? 'image' : 'images'} attached.`);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to attach pasted image.');
    }
  };

  const saveSourceManualInput = async () => {
    if (!manualInputTarget) {
      return;
    }
    const text = sourceManualInput.trim();
    const evaluationText = sourceManualEvaluationInput.trim();
    const pinescript = sourceManualPinescriptInput.trim();
    let manualEvaluation: Record<string, unknown> | undefined;
    let manualWorkflow: Record<string, unknown> | undefined;
    if (evaluationText) {
      try {
        const parsed = parseManualEvaluationInput(evaluationText);
        manualEvaluation = parsed.evaluation;
        manualWorkflow = parsed.workflow;
      } catch (nextError) {
        setSourceManualInputError(nextError instanceof Error ? nextError.message : 'AI evaluation is invalid.');
        return;
      }
    }
    if (!text && !sourceManualInputImages.length && !manualEvaluation && !pinescript) {
      setSourceManualInputError('Manual input text, media, AI evaluation, or Pinescript is required.');
      return;
    }
    setSourceManualInputError(null);
    setError(null);
    setFeedback(null);
    setSavingManualInputSourceId(manualInputTarget.sourceId);
    try {
      const result = await applyResearchSourceAction(manualInputTarget.sourceId, {
        actionType: 'manual_input',
        note: 'Manual input saved',
        metadata: {
          ...(text ? { manualInputText: text } : {}),
          ...(sourceManualInputImages.length ? { manualInputMediaUrls: sourceManualInputImages } : {}),
          ...(pinescript ? { pinescript } : {}),
          ...(manualEvaluation ? { manualEvaluation } : {}),
          ...(manualWorkflow ? { manualWorkflow } : {})
        }
      });
      setSources((current) => mergeSource(current, result.source));
      setSelectedId(result.source.sourceId);
      setManualInputTarget(null);
      setSourceManualInput('');
      setSourceManualEvaluationInput('');
      setSourceManualInputError(null);
      setSourceManualPinescriptInput('');
      setSourceManualInputImages([]);
      setFeedback('Manual input saved.');
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to save manual input.');
    } finally {
      setSavingManualInputSourceId(null);
    }
  };

  const applyAction = async (sourceId: string, actionType: 'reject' | 'watch' | 'unwatch' | 'review') => {
    setError(null);
    const result = await applyResearchSourceAction(sourceId, { actionType });
    setSources((current) => mergeSource(current, result.source));
    setFeedback(`Marked ${actionType}.`);
  };

  const confirmDeleteSource = async () => {
    if (!deleteTarget) {
      return;
    }
    const targetId = deleteTarget.sourceId;
    setError(null);
    setDeletingSourceId(targetId);
    try {
      await deleteResearchSource(targetId);
      setDeleteTarget(null);
      setFeedback('Idea deleted.');
      await loadSources(1, false);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to delete idea.');
    } finally {
      setDeletingSourceId(null);
    }
  };

  const handleListScroll = () => {
    const element = listScrollRef.current;
    if (!element || loading || loadingMore || sources.length >= sourcesTotal) {
      return;
    }
    const remaining = element.scrollHeight - element.scrollTop - element.clientHeight;
    if (remaining < 80) {
      void loadSources(sourcesPage + 1, true);
    }
  };

  const saveNotes = async (sourceId: string) => {
    setError(null);
    const result = await updateResearchSourceNotes(sourceId, { notes: noteText });
    setSources((current) => mergeSource(current, result.source));
    setNoteModalOpen(false);
    setFeedback('Notes saved.');
  };

  const markDuplicate = async (sourceId: string) => {
    if (!duplicateOfSourceId.trim()) {
      setError('Duplicate source id is required.');
      return;
    }
    setError(null);
    const result = await applyResearchSourceAction(sourceId, {
      actionType: 'mark_duplicate',
      duplicateOfSourceId: duplicateOfSourceId.trim()
    });
    setSources((current) => mergeSource(current, result.source));
    setDuplicateOfSourceId('');
    setDuplicateModalOpen(false);
    setFeedback('Duplicate link saved.');
  };

  const linkedWorkflowId = (source: StudioResearchSource | null | undefined): string | null => {
    const sourcePayloadValue = isRecord(source?.source) ? source.source.linkedWorkflowId : null;
    const actionValue = source?.latestAction?.linkedWorkflowId;
    const value = typeof sourcePayloadValue === 'string' && sourcePayloadValue.trim()
      ? sourcePayloadValue
      : actionValue;
    const workflowId = typeof value === 'string' && value.trim() ? value.trim() : null;
    return workflowId && !missingWorkflowIds.has(workflowId) ? workflowId : null;
  };

  const generateWorkflow = (source: StudioResearchSource) => {
    onCreditAction?.();
    onOpenAgentForIdea?.(source, 'workflow');
    setError(null);
    setFeedback(null);
  };

  const openLinkedWorkflow = async (source: StudioResearchSource) => {
    const workflowId = linkedWorkflowId(source);
    if (!workflowId || !onOpenWorkflow) {
      return;
    }
    setError(null);
    try {
      await fetchWorkflowDetail(workflowId);
      onOpenWorkflow(workflowId);
    } catch (nextError) {
      if (nextError instanceof StudioApiError && nextError.status === 404) {
        setMissingWorkflowIds((current) => new Set(current).add(workflowId));
        setFeedback(null);
        dispatch(addToast({
          message: 'Linked workflow has been deleted.',
          variant: 'warning',
          duration: 5000
        }));
        return;
      }
      setError(nextError instanceof Error ? nextError.message : 'Failed to open linked workflow.');
    }
  };

  const generateSubtitles = async (source: StudioResearchSource) => {
    onCreditAction?.();
    setError(null);
    setFeedback(null);
    setSubtitleProgressModalOpen(true);
    setGeneratingSubtitlesId(source.sourceId);
    setSubtitleJobs((current) => ({
      ...current,
      [source.sourceId]: {
        status: 'queued',
        message: 'Subtitle generation request sent.',
        updatedAt: new Date().toISOString()
      }
    }));
    try {
      const result = await generateResearchSubtitles(source.sourceId);
      if (!result.ok) {
        setGeneratingSubtitlesId((current) => current === source.sourceId ? null : current);
        const message = result.error || 'Failed to generate subtitles.';
        setSubtitleJobs((current) => ({
          ...current,
          [source.sourceId]: {
            status: 'failed',
            message,
            updatedAt: new Date().toISOString()
          }
        }));
        dispatch(addToast({ message, variant: 'warning', duration: 5000 }));
        return;
      }
      setSources((current) => current.map((item) => item.sourceId === result.source.sourceId ? result.source : item));
      setSelectedId(result.source.sourceId);
      setSubtitleJobs((current) => ({
        ...current,
        [result.source.sourceId]: subtitleJobFromSource(result.source) ?? {
          status: result.status === 'queued' ? 'queued' : 'running',
          message: result.status === 'queued' ? 'Subtitle generation queued.' : 'Subtitle generation started.',
          updatedAt: new Date().toISOString()
        }
      }));
      dispatch(addToast({
        message: result.status === 'queued' ? 'Subtitle download queued.' : 'Subtitle download started.',
        variant: 'success',
        duration: 3000
      }));
    } catch (nextError) {
      setGeneratingSubtitlesId((current) => current === source.sourceId ? null : current);
      const message = nextError instanceof Error ? nextError.message : 'Failed to generate subtitles.';
      setSubtitleJobs((current) => ({
        ...current,
        [source.sourceId]: {
          status: 'failed',
          message,
          updatedAt: new Date().toISOString()
        }
      }));
      setError(message);
    }
  };

  const crawlSource = async (source: StudioResearchSource) => {
    onCreditAction?.();
    setError(null);
    setFeedback(null);
    setCrawlingSourceId(source.sourceId);
    try {
      const result = await crawlResearchSource(source.sourceId);
      setSources((current) => current.map((item) => item.sourceId === result.source.sourceId ? result.source : item));
      setSelectedId(result.source.sourceId);
      setFeedback('Crawl queued.');
      const runId = sourceString(result.source.source, 'crawlRunId');
      if (runId) {
        activeCollectRunIdRef.current = runId;
        const runs = await loadCollectRuns();
        selectCollectRun(runs.find((run) => run.runId === runId) ?? null);
        setSidebarTab('runs');
        setCollectModalOpen(true);
      }
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to queue crawl.');
    } finally {
      setCrawlingSourceId(null);
    }
  };

  const saveSettings = async () => {
    setError(null);
    setFeedback(null);
    setSettingsSaving(true);
    try {
      const result = await saveResearchSettings(settings);
      const refreshed = await fetchResearchSettings();
      setSettings(refreshed.settings ?? result.settings);
      setFeedback('Settings saved.');
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to save settings.');
    } finally {
      setSettingsSaving(false);
    }
  };

  const sourceUrlsText = (sourceType: string): string => (settings.sourceUrls?.[sourceType] ?? []).join('\n');

  const updateSourceUrls = (sourceType: string, value: string) => {
    setSettings((current) => ({
      ...current,
      sourceUrls: {
        ...(current.sourceUrls ?? {}),
        [sourceType]: value
          .split('\n')
          .map((item) => item.trim())
          .filter(Boolean)
      }
    }));
  };

  const toggleAllowedSource = (sourceType: string, enabled: boolean) => {
    setSettings((current) => ({
      ...current,
      allowedSources: enabled
        ? Array.from(new Set([...current.allowedSources, sourceType]))
        : current.allowedSources.filter((item) => item !== sourceType)
    }));
  };

  const activeBatchIsRunning = ['queued', 'running', 'paused'].includes(activeBatchRun?.status ?? '');
  const activeBatchCanPause = ['queued', 'running'].includes(activeBatchRun?.status ?? '');
  const activeBatchCanResume = activeBatchRun?.status === 'paused';
  const activeBatchCanCancel = ['queued', 'running', 'paused'].includes(activeBatchRun?.status ?? '');
  const batchSummaryStatus = activeBatchIsRunning ? activeBatchRun?.status : batchSnapshot?.status ?? activeBatchRun?.status;
  const batchSummaryInitial = activeBatchIsRunning
    ? activeBatchRun?.initial ?? {}
    : batchSnapshot?.initial ?? activeBatchRun?.initial ?? {};
  const batchSummaryTotals = activeBatchIsRunning
    ? activeBatchRun?.totals ?? {}
    : batchSnapshot?.totals ?? activeBatchRun?.totals ?? {};
  const batchEvaluationResults = activeBatchRun?.evaluationResults ?? [];
  const batchErrors = activeBatchRun?.errors ?? [];

  const openBatchIdea = async (sourceId: string) => {
    if (!sourceId) {
      return;
    }
    try {
      const response = await fetchResearchSource(sourceId);
      setSources((current) => mergeSource(current, response.source));
      setSelectedId(response.source.sourceId);
      setMode('inbox');
    } catch (nextError) {
      dispatch(addToast({
        message: nextError instanceof Error ? nextError.message : 'Failed to open the research idea.',
        variant: 'warning',
        duration: 5000
      }));
    }
  };

  return (
    <section className={styles.shell}>
      <div className={styles.header}>
        <div>
          <h2>Research Inbox</h2>
          <p>Manual Strategy Ideas and AI triage for the Strategy Studio flow.</p>
        </div>
        <div className={styles.segmented}>
          <button type="button" className={mode === 'inbox' ? styles.active : ''} onClick={() => setMode('inbox')}>Inbox</button>
          {researchBatchEnabled || isResearchAdmin ? (
            <>
              {researchBatchEnabled ? (
                <button
                  type="button"
                  className={mode === 'batch' ? styles.active : ''}
                  onClick={() => {
                    setMode('batch');
                    void loadBatchRuns();
                  }}
                >
                  Batch
                </button>
              ) : null}
              {isResearchAdmin ? (
                <button type="button" className={mode === 'settings' ? styles.active : ''} onClick={() => setMode('settings')}>Settings</button>
              ) : null}
            </>
          ) : null}
        </div>
      </div>
      {mode === 'settings' ? (
        <div className={styles.settingsPanel}>
          <div className={styles.settingsSection}>
            <h3>Automation</h3>
            <div className={styles.settingsGrid}>
              <label className={styles.checkField}>
                <input type="checkbox" checked={settings.collectEnabled} onChange={(event) => setSettings({ ...settings, collectEnabled: event.target.checked })} />
                <span>Collect enabled</span>
              </label>
              <label className={styles.checkField}>
                <input type="checkbox" checked={settings.manualEntryAutoEvaluate} onChange={(event) => setSettings({ ...settings, manualEntryAutoEvaluate: event.target.checked })} />
                <span>Auto-evaluate manual ideas</span>
              </label>
              <label className={styles.checkField}>
                <input type="checkbox" checked={settings.llm.enabled} onChange={(event) => setSettings({ ...settings, llm: { ...settings.llm, enabled: event.target.checked } })} />
                <span>LLM enabled</span>
              </label>
              <label>
                <span>Collect cron</span>
                <input value={settings.collectCron} onChange={(event) => setSettings({ ...settings, collectCron: event.target.value })} />
              </label>
              <label>
                <span>Max per run</span>
                <input type="number" value={settings.maxSourcesPerRun} onChange={(event) => setSettings({ ...settings, maxSourcesPerRun: Number(event.target.value) || 1 })} />
              </label>
              <label>
                <span>Reject below</span>
                <input type="number" value={settings.thresholds.rejectBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, rejectBelow: Number(event.target.value) } })} />
              </label>
              <label>
                <span>Watch below</span>
                <input type="number" value={settings.thresholds.watchBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, watchBelow: Number(event.target.value) } })} />
              </label>
              <label>
                <span>Review below</span>
                <input type="number" value={settings.thresholds.reviewBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, reviewBelow: Number(event.target.value) } })} />
              </label>
            </div>
          </div>
          <div className={styles.settingsSection}>
            <h3>Sources</h3>
            <div className={styles.sourceGrid}>
              {researchSourceOptions.map((sourceType) => (
                <label key={sourceType} className={styles.sourceField}>
                  <span className={styles.sourceFieldHeader}>
                    <span>{sourceType}</span>
                    <input
                      type="checkbox"
                      checked={settings.allowedSources.includes(sourceType)}
                      onChange={(event) => toggleAllowedSource(sourceType, event.target.checked)}
                    />
                  </span>
                  <textarea
                    value={sourceUrlsText(sourceType)}
                    onChange={(event) => updateSourceUrls(sourceType, event.target.value)}
                    placeholder="One URL per line"
                  />
                </label>
              ))}
            </div>
          </div>
          <div className={styles.settingsActions}>
            <button type="button" className={styles.primary} onClick={saveSettings} disabled={settingsSaving}>
              {settingsSaving ? 'Saving...' : 'Save settings'}
            </button>
          </div>
        </div>
      ) : mode === 'batch' ? (
        <div className={styles.batchPanel}>
          <div className={styles.batchHeader}>
            <div>
              <h3>Idea Batch Processing</h3>
              <p>Runs crawl, evaluation, workflow generation, and rejection decisions in the backend queue.</p>
            </div>
            <div className={styles.batchActions}>
              {activeBatchCanCancel ? (
                <button
                  type="button"
                  className={styles.dangerButton}
                  onClick={() => void cancelBatchProcessing()}
                  disabled={batchActionBusy !== null}
                >
                  {batchActionBusy === 'cancel' ? 'Canceling...' : 'Cancel'}
                </button>
              ) : null}
              {activeBatchCanPause ? (
                <button
                  type="button"
                  className={styles.secondaryButton}
                  onClick={() => void pauseBatchProcessing()}
                  disabled={batchActionBusy !== null}
                >
                  {batchActionBusy === 'pause' ? 'Pausing...' : 'Pause'}
                </button>
              ) : null}
              {activeBatchCanResume ? (
                <button
                  type="button"
                  className={styles.secondaryButton}
                  onClick={() => void resumeBatchProcessing()}
                  disabled={batchActionBusy !== null}
                >
                  {batchActionBusy === 'resume' ? 'Resuming...' : 'Resume'}
                </button>
              ) : null}
              {!activeBatchCanCancel ? (
                <button
                  type="button"
                  className={styles.primary}
                  onClick={() => void runBatchProcessing()}
                  disabled={batchRunning}
                >
                  Start Batch
                </button>
              ) : null}
            </div>
          </div>
          {batchSnapshot || activeBatchRun ? (
            <>
              <div className={styles.batchSummaryGrid}>
                <div><span>Status</span><strong>{batchStatusLabel(batchSummaryStatus)}</strong></div>
                <div><span>Total ideas</span><strong>{batchNumber(batchSummaryInitial, 'totalIdeas')}</strong></div>
                <div><span>Need crawl</span><strong>{batchNumber(batchSummaryInitial, 'needCrawl')}</strong></div>
                <div><span>Need evaluate</span><strong>{batchNumber(batchSummaryInitial, 'needEvaluate')}</strong></div>
                <div><span>Need workflow</span><strong>{batchNumber(batchSummaryInitial, 'needWorkflow')}</strong></div>
                <div><span>Workflow rate &gt; 4</span><strong>{batchNumber(batchSummaryTotals, 'workflowRateOver4') || batchNumber(batchSummaryInitial, 'workflowRateOver4')}</strong></div>
                <div><span>Success</span><strong>{batchNumber(activeBatchRun?.totals ?? {}, 'success')}</strong></div>
                <div><span>Failed</span><strong>{batchNumber(activeBatchRun?.totals ?? {}, 'failed')}</strong></div>
                <div><span>Crawled</span><strong>{batchNumber(activeBatchRun?.totals ?? {}, 'crawled')}</strong></div>
                <div><span>Evaluated</span><strong>{batchNumber(activeBatchRun?.totals ?? {}, 'evaluated')}</strong></div>
                <div><span>Workflow generated</span><strong>{batchNumber(activeBatchRun?.totals ?? {}, 'workflowGenerated')}</strong></div>
                <div><span>Rejected</span><strong>{batchNumber(activeBatchRun?.totals ?? {}, 'rejected')}</strong></div>
              </div>
              {activeBatchRun ? (
                <>
              <div className={styles.batchMeta}>
                <div>
                  <span>Run</span>
                  <strong>{activeBatchRun.runId}</strong>
                </div>
                <div>
                  <span>Started</span>
                  <strong>{formatOptionalDateTime(activeBatchRun.startedAt)}</strong>
                </div>
                <div>
                  <span>Resumed</span>
                  <strong>{formatOptionalDateTime(activeBatchRun.resumedAt)}</strong>
                </div>
                <div>
                  <span>Finished</span>
                  <strong>{formatOptionalDateTime(activeBatchRun.finishedAt)}</strong>
                </div>
                <div>
                  <span>Current idea</span>
                  <strong>{batchCurrentIdeaLabel(activeBatchRun, sources)}</strong>
                </div>
                <div>
                  <span>LLM paused until</span>
                  <strong>{formatOptionalDateTime(activeBatchRun.llmPausedUntil)}</strong>
                </div>
              </div>
              <div className={styles.batchColumns}>
                <div className={styles.batchSection}>
                  <h4>Evaluation Results ({batchEvaluationResults.length})</h4>
                  {batchEvaluationResults.length ? (
                    <div className={styles.batchResultList}>
                      {batchEvaluationResults.map((item, index) => (
                        <div key={`${batchText(item, 'sourceId')}-${index}`}>
                          <button
                            type="button"
                            className={styles.batchIdeaLink}
                            onClick={() => void openBatchIdea(batchText(item, 'sourceId') === 'n/a' ? '' : batchText(item, 'sourceId'))}
                          >
                            {batchText(item, 'title')}
                          </button>
                          <span>{batchText(item, 'sourceId')}</span>
                          <span>Processed at {formatOptionalDateTime(batchText(item, 'completedAt') !== 'n/a' ? batchText(item, 'completedAt') : null)}</span>
                          <span>Recommended action: {batchText(item, 'recommendedAction')}</span>
                          <span>{batchScoreText(item)}</span>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className={styles.empty}>No successful evaluation results yet. Failed evaluation attempts are listed in Errors.</div>
                  )}
                </div>
                <div className={styles.batchSection}>
                  <h4>Errors ({batchErrors.length})</h4>
                  {batchErrors.length ? (
                    <div className={styles.batchErrorList}>
                      {batchErrors.map((item, index) => (
                        <div key={`${batchText(item, 'sourceId')}-${batchText(item, 'stage')}-${index}`}>
                          <div className={styles.batchErrorHeader}>
                            <button
                              type="button"
                              className={styles.batchIdeaLink}
                              onClick={() => void openBatchIdea(batchText(item, 'sourceId') === 'n/a' ? '' : batchText(item, 'sourceId'))}
                            >
                              {batchText(item, 'sourceTitle') !== 'n/a' ? batchText(item, 'sourceTitle') : batchText(item, 'sourceId')}
                            </button>
                            <time>{formatOptionalDateTime(batchText(item, 'timestamp') !== 'n/a' ? batchText(item, 'timestamp') : null)}</time>
                          </div>
                          <span>
                            {[batchText(item, 'operation'), batchText(item, 'stage'), batchText(item, 'errorType')]
                              .filter((value) => value && value !== 'n/a')
                              .join(' / ') || 'n/a'}
                          </span>
                          {batchText(item, 'sourceTitle') !== 'n/a' || batchText(item, 'sourceType') !== 'n/a' ? (
                            <span>
                              {[batchText(item, 'sourceType'), batchText(item, 'sourceTitle')]
                                .filter((value) => value && value !== 'n/a')
                                .join(' / ')}
                            </span>
                          ) : null}
                          {batchText(item, 'httpStatus') !== 'n/a' || batchText(item, 'endpoint') !== 'n/a' ? (
                            <span>
                              {[batchText(item, 'httpStatus') !== 'n/a' ? `HTTP ${batchText(item, 'httpStatus')}` : '', batchText(item, 'endpoint')]
                                .filter(Boolean)
                                .join(' / ')}
                            </span>
                          ) : null}
                          {batchText(item, 'durationSeconds') !== 'n/a'
                            || batchText(item, 'timeoutSeconds') !== 'n/a'
                            || batchText(item, 'model') !== 'n/a'
                            || batchText(item, 'llmLogId') !== 'n/a' ? (
                            <span>
                              {[
                                batchText(item, 'durationSeconds') !== 'n/a' ? `waited ${batchText(item, 'durationSeconds')}s` : '',
                                batchText(item, 'timeoutSeconds') !== 'n/a' ? `timeout ${batchText(item, 'timeoutSeconds')}s` : '',
                                batchText(item, 'model') !== 'n/a' ? `model ${batchText(item, 'model')}` : '',
                                batchText(item, 'llmLogId') !== 'n/a' ? `LLM log ${batchText(item, 'llmLogId')}` : ''
                              ]
                                .filter(Boolean)
                                .join(' / ')}
                            </span>
                          ) : null}
                          {batchText(item, 'sourceUrl') !== 'n/a' ? <span>{batchText(item, 'sourceUrl')}</span> : null}
                          <p>{batchText(item, 'error')}</p>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className={styles.empty}>No errors recorded.</div>
                  )}
                </div>
              </div>
              <div className={styles.batchSection}>
                <h4>Logs</h4>
                <pre className={styles.batchLog}>{activeBatchRun.logs.join('\n') || 'No logs yet.'}</pre>
              </div>
                </>
              ) : (
                <div className={styles.empty}>No batch run yet.</div>
              )}
            </>
          ) : (
            <div className={styles.empty}>No batch run yet.</div>
          )}
        </div>
      ) : (
        <div className={styles.layout}>
          <div className={styles.list}>
            <div className={styles.sideTabs}>
              <button
                type="button"
                className={sidebarTab === 'ideas' ? styles.sideTabActive : undefined}
                onClick={() => setSidebarTab('ideas')}
              >
                Ideas {loading ? '...' : `(${sources.length}/${sourcesTotal})`}
              </button>
              {researchBatchEnabled ? (
                <button
                  type="button"
                  className={sidebarTab === 'runs' ? styles.sideTabActive : undefined}
                  onClick={() => setSidebarTab('runs')}
                >
                  Runs
                </button>
              ) : null}
            </div>
            {sidebarTab === 'ideas' ? (
              <>
                <div className={styles.filters}>
                  <form
                    className={styles.searchRow}
                    onSubmit={(event) => {
                      event.preventDefault();
                      applySearch();
                    }}
                  >
                    <input
                      placeholder="Search"
                      value={searchText}
                      onChange={(event) => setSearchText(event.target.value)}
                    />
                    <button type="submit" aria-label="Search ideas" title="Search ideas">⌕</button>
                    <button type="button" aria-label="New manual idea" title="New manual idea" onClick={() => setManualModalOpen(true)}>+</button>
                    {researchBatchEnabled ? (
                      <button type="button" aria-label="Collect strategy ideas" title="Collect strategy ideas" onClick={() => void runCollect()} disabled={collecting}>
                        <span className={styles.collectButtonContent}>
                          <span aria-hidden="true">↓</span>
                          <CreditCostMark estimateKey="research_collect" estimates={studioCloudConfig?.creditEstimates} />
                        </span>
                      </button>
                    ) : null}
                  </form>
                  {searchHistory.length ? (
                    <div className={styles.searchHistoryList} aria-label="Research search history">
                      {searchHistory.map((historyItem) => (
                        <div key={historyItem} className={styles.searchHistoryItem}>
                          <button type="button" onClick={() => applySearchHistory(historyItem)}>
                            {historyItem}
                          </button>
                          <button
                            type="button"
                            className={styles.searchHistoryRemove}
                            aria-label={`Delete search history ${historyItem}`}
                            title="Delete history"
                            onClick={() => removeSearchHistory(historyItem)}
                          >
                            x
                          </button>
                        </div>
                      ))}
                    </div>
                  ) : null}
                  <div className={styles.filterRow}>
                    <select value={filters.status} onChange={(event) => setFilters({ ...filters, status: event.target.value })}>
                      <option value="">All status</option>
                      <option value="collected">Collected</option>
                      <option value="evaluated">Evaluated</option>
                      <option value="duplicate">Duplicate</option>
                      <option value="llm_disabled">LLM disabled</option>
                      <option value="llm_not_configured">LLM not configured</option>
                      <option value="llm_request_failed">LLM failed</option>
                      <option value="reject">Auto reject</option>
                      <option value="user_watch">User watch</option>
                      <option value="user_review">User review</option>
                      <option value="user_reject">User reject</option>
                    </select>
                    <select value={filters.sourceType} onChange={(event) => setFilters({ ...filters, sourceType: event.target.value })}>
                      <option value="">All sources</option>
                      <option value="manual">Manual</option>
                      <option value="github">GitHub</option>
                      <option value="youtube">YouTube</option>
                      <option value="reddit">Reddit</option>
                      <option value="tradingview">TradingView</option>
                    </select>
                  </div>
                </div>
                <div className={styles.ideaScroll} ref={listScrollRef} onScroll={handleListScroll}>
                  {sources.map((source) => (
                    <div key={source.sourceId} className={source.sourceId === selected?.sourceId ? styles.selectedItem : styles.item}>
                      <button type="button" className={styles.itemMain} onClick={() => setSelectedId(source.sourceId)}>
                        <strong>{source.title}</strong>
                        <span>Imported {formatDateTime(source.collectedAt)}</span>
                        <span className={styles.sourcePill}>
                          <SourceIcon sourceType={source.sourceType} />
                          {source.sourceType}
                        </span>
                        <span className={styles.statusPill}>
                          {statusBadgeText(source.processingStatus)}
                          {scoreNumber(source.latestEvaluation, 'overallScore') ? <b>{scoreNumber(source.latestEvaluation, 'overallScore')}</b> : null}
                        </span>
                      </button>
                      <button
                        type="button"
                        className={styles.deleteIdeaButton}
                        aria-label={`Delete ${source.title}`}
                        onClick={(event) => {
                          event.stopPropagation();
                          setDeleteTarget(source);
                        }}
                      >
                        x
                      </button>
                    </div>
                  ))}
                  {loadingMore ? <div className={styles.loadingMore}>Loading more...</div> : null}
                  {!loading && !sources.length ? <div className={styles.empty}>No strategy ideas yet.</div> : null}
                </div>
              </>
            ) : (
              <div className={styles.runHistory}>
                {runHistory.length ? runHistory.map((run) => (
                  <button
                    key={run.runId}
                    type="button"
                    onClick={() => {
                      if (run.collectRun) {
                        selectCollectRun(run.collectRun);
                        setCollectModalOpen(true);
                      }
                    }}
                  >
                    <strong>{run.taskLabel} · {run.status}</strong>
                    <span>{formatOptionalDateTime(run.startedAt)}</span>
                    <span>{run.targetSummary}</span>
                    <span>{run.progressSummary}</span>
                  </button>
                )) : <div className={styles.empty}>No runs yet.</div>}
              </div>
            )}
          </div>
          <div className={styles.detail}>
            {selected ? (
              <>
                <div className={styles.detailHeader}>
                  <h3>{selected.title}</h3>
                  <div className={styles.detailTitleActions}>
                    {needsCrawl(selected) ? (
                      <button
                        type="button"
                        onClick={() => void crawlSource(selected)}
                        disabled={!selected.url || crawlingSourceId === selected.sourceId}
                      >
                        {crawlingSourceId === selected.sourceId ? 'Crawling...' : 'Crawl'} <CreditCostMark estimateKey="research_crawl" estimates={studioCloudConfig?.creditEstimates} />
                      </button>
                    ) : null}
                    {!hasCompletedEvaluation(selected) ? (
                      <button
                        type="button"
                        onClick={() => void runEvaluation(selected.sourceId)}
                        disabled={evaluatingSourceId === selected.sourceId}
                      >
                        {evaluatingSourceId === selected.sourceId ? 'Evaluating...' : 'Evaluate'} <CreditCostMark estimateKey="research_evaluate" estimates={studioCloudConfig?.creditEstimates} />
                      </button>
                    ) : null}
                    <button type="button" onClick={() => openManualInputForSource(selected)}>Manual Input</button>
                    <button type="button" onClick={() => openNotesForSource(selected)}>Notes</button>
                    {selectedPinescript ? (
                      <button type="button" onClick={() => setPinescriptModalOpen(true)}>Pinescript</button>
                    ) : null}
                    <button type="button" onClick={() => void generateWorkflow(selected)}>
                      {linkedWorkflowId(selected) ? 'Update Workflow' : 'Generate Workflow'} <CreditCostMark estimateKey="research_workflow" estimates={studioCloudConfig?.creditEstimates} />
                    </button>
                    {linkedWorkflowId(selected) && onOpenWorkflow ? (
                      <button type="button" onClick={() => void openLinkedWorkflow(selected)}>Open Workflow</button>
                    ) : null}
                    <details ref={ideaStatusMenuRef} className={styles.ideaStatusMenu}>
                      <summary>{statusMenuText(selected.processingStatus)}</summary>
                      <div className={styles.ideaStatusMenuPanel}>
                        {selected.processingStatus === 'user_watch' ? (
                          <button
                            type="button"
                            onClick={(event) => {
                              event.currentTarget.closest('details')?.removeAttribute('open');
                              void applyAction(selected.sourceId, 'unwatch');
                            }}
                          >
                            Unwatch
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={(event) => {
                              event.currentTarget.closest('details')?.removeAttribute('open');
                              void applyAction(selected.sourceId, 'watch');
                            }}
                          >
                            Watch
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={(event) => {
                            event.currentTarget.closest('details')?.removeAttribute('open');
                            void applyAction(selected.sourceId, 'review');
                          }}
                        >
                          Mark Review
                        </button>
                        <button
                          type="button"
                          onClick={(event) => {
                            event.currentTarget.closest('details')?.removeAttribute('open');
                            void applyAction(selected.sourceId, 'reject');
                          }}
                        >
                          Reject
                        </button>
                        <button
                          type="button"
                          onClick={(event) => {
                            event.currentTarget.closest('details')?.removeAttribute('open');
                            setDuplicateModalOpen(true);
                          }}
                        >
                          Mark Duplicate
                        </button>
                      </div>
                    </details>
                  </div>
                </div>
                {selectedDescriptionBlocks.length ? (
                  <div className={styles.markdownPanel}>
                    <MarkdownContent blocks={selectedDescriptionBlocks} />
                  </div>
                ) : (
                  <div className={styles.markdownParagraph}>
                    <InlineMediaContent text={String(selected.source.description || '')} />
                  </div>
                )}
                {selected.url ? (
                  <p className={styles.sourceLink}>
                    <a href={selected.url} target="_blank" rel="noreferrer">Open source</a>
                  </p>
                ) : null}
                {selectedYoutubeEmbedUrl ? (
                  <div className={styles.videoEmbed}>
                    <iframe
                      src={selectedYoutubeEmbedUrl}
                      title={selected.title}
                      allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share"
                      allowFullScreen
                    />
                  </div>
                ) : null}
                {selectedMediaUrls.length ? (
                  <div className={styles.mediaLinks}>
                    <span>Media</span>
                    {selectedMediaUrls.map((url) => (
                      <MediaLink key={url} url={url} />
                    ))}
                  </div>
                ) : null}
                <div className={styles.metaGrid}>
                  <div className={styles.metaGridItem}>
                    <span>Source ID</span>
                    <strong>{selected.sourceId}</strong>
                  </div>
                  <div className={styles.metaGridItem}>
                    <span>URL</span>
                    <strong>
                      {selected.url ? (
                        <a href={selected.url} target="_blank" rel="noreferrer">{selected.url}</a>
                      ) : 'n/a'}
                    </strong>
                  </div>
                  <div className={styles.metaGridItem}>
                    <span>Status</span>
                    <strong>{selected.processingStatus}</strong>
                  </div>
                  <div className={styles.metaGridItem}>
                    <span>Imported</span>
                    <strong>{formatDateTime(selected.collectedAt)}</strong>
                  </div>
                  <div className={styles.metaGridItem}>
                    <span>Recommended</span>
                    <strong>{String(selected.latestEvaluation?.recommendedAction || 'n/a')}</strong>
                  </div>
                </div>
                {selected.sourceType === 'youtube' ? (
                  <div className={styles.subtitleJobPanel}>
                    <div className={styles.subtitleJobHeader}>
                      <span>Subtitle job</span>
                      {selectedSubtitleJob ? (
                        <strong className={`${styles.subtitleStatusBadge} ${subtitleStatusClass(selectedSubtitleJob.status)}`}>
                          {subtitleStatusLabel(selectedSubtitleJob.status)}
                        </strong>
                      ) : null}
                    </div>
                    {selectedSubtitleJob && selectedSubtitleJob.status !== 'completed' ? <p>{selectedSubtitleJob.message}</p> : null}
                    {selectedSubtitleJob ? (
                      <div className={styles.subtitleJobMeta}>
                        <div className={styles.subtitleJobMetaItem}>
                          <span>Updated</span>
                          <strong>{formatDateTime(selectedSubtitleJob.updatedAt)}</strong>
                        </div>
                        {selectedSubtitleJob.language ? (
                          <div className={styles.subtitleJobMetaItem}>
                            <span>Language</span>
                            <strong>{selectedSubtitleJob.language}</strong>
                          </div>
                        ) : null}
                        {selectedSubtitleJob.format ? (
                          <div className={styles.subtitleJobMetaItem}>
                            <span>Format</span>
                            <strong>{selectedSubtitleJob.format}</strong>
                          </div>
                        ) : null}
                      </div>
                    ) : null}
                    <div className={styles.subtitleJobActions}>
                      {selectedSubtitleText ? (
                        <button type="button" onClick={() => setSubtitleModalOpen(true)}>Open Subtitles</button>
                      ) : null}
                      {!selectedSubtitleText ? (
                        <button
                          type="button"
                          onClick={() => void generateSubtitles(selected)}
                          disabled={generatingSubtitlesId === selected.sourceId}
                        >
                          Generate Sub <CreditCostMark estimateKey="research_subtitles" estimates={studioCloudConfig?.creditEstimates} />
                        </button>
                      ) : null}
                    </div>
                  </div>
                ) : null}
                <div className={styles.scoreGrid}>
                  <div><span>Overall</span><strong>{scoreValue(selected.latestEvaluation, 'overallScore')}</strong></div>
                  <div><span>Research</span><strong>{scoreValue(selected.latestEvaluation, 'researchValueScore')}</strong></div>
                  <div><span>Clarity</span><strong>{scoreValue(selected.latestEvaluation, 'clarityScore')}</strong></div>
                  <div><span>Risk</span><strong>{scoreValue(selected.latestEvaluation, 'riskScore')}</strong></div>
                </div>
                <div className={styles.tags}>
                  {selected.symbolsMentioned.map((item) => <span key={item}>{item}</span>)}
                  {selected.timeframesMentioned.map((item) => <span key={item}>{item}</span>)}
                </div>
                {selected.latestEvaluation ? (
                  <div className={styles.evaluationPanel}>
                    <div>
                      <span>Strategy summary</span>
                      <p>{evaluationText(selected.latestEvaluation, 'strategySummary')}</p>
                    </div>
                    <div>
                      <span>Reasoning</span>
                      <p>{evaluationText(selected.latestEvaluation, 'reasoningSummary')}</p>
                    </div>
                    <div>
                      <span>Key logic</span>
                      {evaluationList(selected.latestEvaluation, 'keyLogic').length ? (
                        <ul>
                          {evaluationList(selected.latestEvaluation, 'keyLogic').map((item) => <li key={item}>{item}</li>)}
                        </ul>
                      ) : (
                        <p>n/a</p>
                      )}
                    </div>
                    <div>
                      <span>Missing information</span>
                      {evaluationList(selected.latestEvaluation, 'missingInformation').length ? (
                        <ul>
                          {evaluationList(selected.latestEvaluation, 'missingInformation').map((item) => <li key={item}>{item}</li>)}
                        </ul>
                      ) : (
                        <p>n/a</p>
                      )}
                    </div>
                    <div>
                      <span>Risk warnings</span>
                      {evaluationList(selected.latestEvaluation, 'riskWarnings').length ? (
                        <ul>
                          {evaluationList(selected.latestEvaluation, 'riskWarnings').map((item) => <li key={item}>{item}</li>)}
                        </ul>
                      ) : (
                        <p>n/a</p>
                      )}
                    </div>
                  </div>
                ) : null}
              </>
            ) : (
              <div className={styles.empty}>No strategy ideas yet.</div>
            )}
          </div>
        </div>
      )}
      {manualModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={manualModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void submitManualIdea(); }}>
            <div className={styles.modalHeader}>
              <h3>New Manual Idea</h3>
              <button type="button" aria-label="Close" onClick={() => setManualModalOpen(false)}>×</button>
            </div>
            <textarea
              className={styles.manualInput}
              placeholder={researchBatchEnabled ? 'Paste a markdown idea, or paste one URL per line' : 'Paste a markdown idea or one URL'}
              value={manualInput}
              onChange={(event) => setManualInput(event.target.value)}
            />
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setManualModalOpen(false)}>Cancel</button>
              <button type="submit" className={styles.primary}>{manualInputIsUrlBatch ? 'Save Ideas' : 'Save idea'}</button>
            </div>
          </form>
        </div>
      ) : null}
      {manualInputTarget ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={sourceManualInputModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void saveSourceManualInput(); }}>
            <div className={styles.modalHeader}>
              <h3>Manual Input</h3>
              <button type="button" aria-label="Close" onClick={() => setManualInputTarget(null)}>×</button>
            </div>
            <div className={styles.modalHint}>
              Save text or AI evaluation to this idea. Paste images directly into the text box to attach them as media.
            </div>
            <textarea
              className={styles.manualInput}
              placeholder="Paste or type the full indicator/strategy text here"
              value={sourceManualInput}
              onChange={(event) => setSourceManualInput(event.target.value)}
              onPaste={(event) => {
                void handleSourceManualInputPaste(event);
              }}
            />
            <textarea
              className={styles.manualEvaluationInput}
              placeholder={'AI evaluation or workflow JSON, for example: {"recommendedAction":"watch","overallScore":70,"strategySummary":"..."}'}
              value={sourceManualEvaluationInput}
              onChange={(event) => {
                setSourceManualEvaluationInput(event.target.value);
                if (sourceManualInputError) {
                  setSourceManualInputError(null);
                }
              }}
            />
            {sourceManualInputError ? <div className={styles.error}>{sourceManualInputError}</div> : null}
            <textarea
              className={styles.pinescriptInput}
              placeholder="Paste Pinescript here"
              value={sourceManualPinescriptInput}
              onChange={(event) => setSourceManualPinescriptInput(event.target.value)}
            />
            {sourceManualInputImages.length ? (
              <div className={styles.pastedImageGrid}>
                {sourceManualInputImages.map((image, index) => (
                  <div key={`${image.slice(0, 48)}-${index}`} className={styles.pastedImageItem}>
                    <img src={image} alt={`Pasted ${index + 1}`} />
                    <button
                      type="button"
                      onClick={() => setSourceManualInputImages((current) => current.filter((_, itemIndex) => itemIndex !== index))}
                    >
                      Remove
                    </button>
                  </div>
                ))}
              </div>
            ) : null}
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setManualInputTarget(null)}>Cancel</button>
              <button
                type="submit"
                className={styles.primary}
                disabled={savingManualInputSourceId === manualInputTarget.sourceId}
              >
                {savingManualInputSourceId === manualInputTarget.sourceId ? 'Saving...' : 'Save'}
              </button>
            </div>
          </form>
        </div>
      ) : null}
      {selected && pinescriptModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={pinescriptModalDismiss.handleBackdropClick}>
          <div className={styles.modal}>
            <div className={styles.modalHeader}>
              <h3>Pinescript</h3>
              <button type="button" aria-label="Close" onClick={() => setPinescriptModalOpen(false)}>×</button>
            </div>
            <pre className={styles.pinescriptCode}>{selectedPinescript || 'No Pinescript saved.'}</pre>
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setPinescriptModalOpen(false)}>Close</button>
            </div>
          </div>
        </div>
      ) : null}
      {selected && subtitleModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={subtitleModalDismiss.handleBackdropClick}>
          <div className={styles.modal}>
            <div className={styles.modalHeader}>
              <h3>Subtitles</h3>
              <button type="button" aria-label="Close" onClick={() => setSubtitleModalOpen(false)}>×</button>
            </div>
            <pre className={styles.subtitleCode}>{selectedSubtitleText || 'No subtitles saved.'}</pre>
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setSubtitleModalOpen(false)}>Close</button>
            </div>
          </div>
        </div>
      ) : null}
      {selected && subtitleProgressModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={subtitleProgressModalDismiss.handleBackdropClick}>
          <div className={styles.modal}>
            <div className={styles.modalHeader}>
              <h3>Subtitle Generation Progress</h3>
              <button type="button" aria-label="Close" onClick={() => setSubtitleProgressModalOpen(false)}>×</button>
            </div>
            <div className={styles.metaGrid}>
              <span>Idea</span>
              <strong>{selected.title}</strong>
              <span>Source ID</span>
              <strong>{selected.sourceId}</strong>
              <span>Status</span>
              <strong>{selectedSubtitleJob ? subtitleStatusLabel(selectedSubtitleJob.status) : 'Preparing'}</strong>
              <span>Updated</span>
              <strong>{selectedSubtitleJob ? formatDateTime(selectedSubtitleJob.updatedAt) : '-'}</strong>
            </div>
            <div className={styles.evaluationProgressPanel}>
              <span className={selectedSubtitleJob ? subtitleStatusClass(selectedSubtitleJob.status) : styles.subtitleStatusRunning}>
                {selectedSubtitleJob ? subtitleStatusLabel(selectedSubtitleJob.status) : 'Preparing'}
              </span>
              <p>{selectedSubtitleJob?.message || 'Sending subtitle generation request...'}</p>
            </div>
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setSubtitleProgressModalOpen(false)}>Close</button>
            </div>
          </div>
        </div>
      ) : null}
      {selected && jsonModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={jsonModalDismiss.handleBackdropClick}>
          <div className={styles.modal}>
            <div className={styles.modalHeader}>
              <h3>Idea JSON</h3>
              <button type="button" aria-label="Close" onClick={() => setJsonModalOpen(false)}>×</button>
            </div>
            <pre className={styles.jsonCode}>{JSON.stringify(selected, null, 2)}</pre>
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setJsonModalOpen(false)}>Close</button>
            </div>
          </div>
        </div>
      ) : null}
      {selected && noteModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={noteModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void saveNotes(selected.sourceId); }}>
            <div className={styles.modalHeader}>
              <h3>Notes</h3>
              <button type="button" aria-label="Close" onClick={() => setNoteModalOpen(false)}>×</button>
            </div>
            <textarea placeholder="Edit notes" value={noteText} onChange={(event) => setNoteText(event.target.value)} />
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setNoteModalOpen(false)}>Cancel</button>
              <button type="submit" className={styles.primary}>Save notes</button>
            </div>
          </form>
        </div>
      ) : null}
      {selected && duplicateModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={duplicateModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void markDuplicate(selected.sourceId); }}>
            <div className={styles.modalHeader}>
              <h3>Mark Duplicate</h3>
              <button type="button" aria-label="Close" onClick={() => setDuplicateModalOpen(false)}>×</button>
            </div>
            <input placeholder="Duplicate of source id" value={duplicateOfSourceId} onChange={(event) => setDuplicateOfSourceId(event.target.value)} />
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setDuplicateModalOpen(false)}>Cancel</button>
              <button type="submit" className={styles.primary}>Mark duplicate</button>
            </div>
          </form>
        </div>
      ) : null}
      {deleteTarget ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={deleteConfirmModalDismiss.handleBackdropClick}>
          <form className={styles.confirmModal} onSubmit={(event) => { event.preventDefault(); void confirmDeleteSource(); }}>
            <div className={styles.modalHeader}>
              <h3>Delete Idea</h3>
              <button type="button" aria-label="Close" onClick={() => setDeleteTarget(null)}>×</button>
            </div>
            <p>Delete this idea?</p>
            <strong>{deleteTarget.title}</strong>
            <div className={styles.modalActions}>
              <button type="submit" className={styles.danger} autoFocus disabled={deletingSourceId === deleteTarget.sourceId}>
                {deletingSourceId === deleteTarget.sourceId ? 'Deleting...' : 'Delete'}
              </button>
              <button type="button" onClick={() => setDeleteTarget(null)} disabled={deletingSourceId === deleteTarget.sourceId}>
                Cancel
              </button>
            </div>
          </form>
        </div>
      ) : null}
      {collectModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={collectModalDismiss.handleBackdropClick}>
          <div className={styles.modal}>
            <div className={styles.modalHeader}>
              <h3>{activeCollectRun ? `${runKindLabel(activeCollectRun)} Progress` : 'Run Progress'}</h3>
              <button type="button" aria-label="Close" onClick={() => setCollectModalOpen(false)}>×</button>
            </div>
            {activeCollectRun ? (
              <>
                <div className={styles.metaGrid}>
                  <span>Run</span>
                  <strong>{activeCollectRun.runId}</strong>
                  <span>Status</span>
                  <strong>{activeCollectRun.status}</strong>
                  <span>Sources</span>
                  <strong>{activeCollectRun.sourcesRequested.join(', ') || 'none'}</strong>
                  <span>Results</span>
                  <strong>{runProgressText(activeCollectRun)}</strong>
                </div>
                {activeCollectRunOutcome ? (
                  <div className={styles.crawlOutcome}>{activeCollectRunOutcome}</div>
                ) : null}
                <div className={styles.collectItems}>
                  {activeCollectRun.items.length ? activeCollectRun.items.map((item, index) => (
                    <div key={item.sourceId || `${item.sourceType}-${item.url || 'missing'}-${index}`}>
                      <span>{item.sourceType} · {item.status}</span>
                      <strong>{item.title || item.url || 'untitled'}</strong>
                      {item.url ? <a href={item.url} target="_blank" rel="noreferrer">{item.url}</a> : null}
                      {item.textSummary ? <p>{item.textSummary}</p> : null}
                      {item.error ? <p className={styles.feedbackError}>{item.error}</p> : null}
                    </div>
                  )) : (
                    <div className={styles.empty}>{collecting ? 'Collecting...' : 'No collected items in this run.'}</div>
                  )}
                </div>
                <pre>{activeCollectRun.logs.join('\n')}</pre>
              </>
            ) : (
              <div className={styles.empty}>No collect run selected.</div>
            )}
          </div>
        </div>
      ) : null}
      {evaluationModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={evaluationModalDismiss.handleBackdropClick}>
          <div className={styles.modal}>
            <div className={styles.modalHeader}>
              <h3>Evaluation Progress</h3>
              <button type="button" aria-label="Close" onClick={() => setEvaluationModalOpen(false)}>×</button>
            </div>
            {activeEvaluationRun ? (
              <>
                <div className={styles.metaGrid}>
                  <span>Source</span>
                  <strong>{activeEvaluationRun.title}</strong>
                  <span>Source ID</span>
                  <strong>{activeEvaluationRun.sourceId}</strong>
                  <span>Status</span>
                  <strong>{activeEvaluationRun.status}</strong>
                  <span>Updated</span>
                  <strong>{formatDateTime(activeEvaluationRun.updatedAt)}</strong>
                </div>
                <div className={styles.evaluationProgressPanel}>
                  <span className={
                    activeEvaluationRun.status === 'completed'
                      ? styles.subtitleStatusCompleted
                      : activeEvaluationRun.status === 'failed'
                        ? styles.subtitleStatusFailed
                        : styles.subtitleStatusRunning
                  }>
                    {activeEvaluationRun.status}
                  </span>
                  <p>{activeEvaluationRun.message}</p>
                </div>
                {activeEvaluationRun.evaluation ? (
                  <div className={styles.evaluationPanel}>
                    <div>
                      <span>Recommended</span>
                      <p>{evaluationText(activeEvaluationRun.evaluation, 'recommendedAction')}</p>
                    </div>
                    <div>
                      <span>Strategy summary</span>
                      <p>{evaluationText(activeEvaluationRun.evaluation, 'strategySummary')}</p>
                    </div>
                    <div>
                      <span>Reasoning</span>
                      <p>{evaluationText(activeEvaluationRun.evaluation, 'reasoningSummary')}</p>
                    </div>
                  </div>
                ) : null}
                <pre>{activeEvaluationRun.logs.join('\n')}</pre>
              </>
            ) : (
              <div className={styles.empty}>No evaluation run selected.</div>
            )}
          </div>
        </div>
      ) : null}
      <GuidedIntro
        open={researchGuide.open}
        title="Research page layout"
        onClose={researchGuide.close}
        steps={[
          {
            title: 'New idea',
            body: <p>Use the <strong>+</strong> button to add your own idea text or URLs. Studio Pro can submit one URL per line for batch crawl.</p>
          },
          {
            title: 'Idea sources',
            body: <p>The inbox is designed for ideas collected from YouTube, TradingView, GitHub, and Reddit, with backend evaluation and filtering.</p>
          },
          {
            title: 'Review panel',
            body: <p>Select an idea on the left to inspect source metadata, evaluation scores, extracted text, subtitles, and workflow actions.</p>
          }
        ]}
      />
      <GuidedIntro
        open={ideaGuide.open}
        title="Idea action buttons"
        onClose={ideaGuide.close}
        steps={[
          {
            title: 'Source actions',
            body: <p>Crawl refreshes the URL, Manual Input adds your own context, Pinescript opens saved source payloads, and Evaluate runs AI scoring.</p>
          },
          {
            title: 'Curation actions',
            body: <p>Watch, Review, Reject, Notes, and Mark Duplicate help curate the inbox before you turn an idea into a workflow.</p>
          },
          {
            title: 'Workflow actions',
            body: <p>Generate Workflow sends the selected idea to the AI workflow flow; Open Workflow jumps to an existing linked workflow when one is available.</p>
          }
        ]}
      />
    </section>
  );
}

function MarkdownContent({ blocks }: { blocks: MarkdownBlock[] }) {
  return (
    <>
      {blocks.map((block, index) => {
        if (block.kind === 'heading') {
          const HeadingTag = (`h${Math.min(block.level ?? 3, 4)}` as 'h1' | 'h2' | 'h3' | 'h4');
          return <HeadingTag key={`${block.kind}-${index}`}>{block.text}</HeadingTag>;
        }
        if (block.kind === 'list') {
          const ListTag = block.ordered ? 'ol' : 'ul';
          return (
            <ListTag key={`${block.kind}-${index}`}>
              {(block.items ?? []).map((item, itemIndex) => (
                <li key={`${item}-${itemIndex}`}>
                  <InlineMediaContent text={item} />
                </li>
              ))}
            </ListTag>
          );
        }
        if (block.kind === 'code') {
          return <pre key={`${block.kind}-${index}`}>{block.text}</pre>;
        }
        return (
          <div className={styles.markdownParagraph} key={`${block.kind}-${index}`}>
            <InlineMediaContent text={block.text} />
          </div>
        );
      })}
    </>
  );
}

function InlineMediaContent({ text }: { text: string }) {
  const nodes: ReactNode[] = [];
  const pattern = /(\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\(([^)]+)\)|https?:\/\/[^\s<>\]]+)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const boldText = match[2];
    const codeText = match[3];
    if (boldText) {
      nodes.push(<strong key={`bold-${match.index}`}>{boldText}</strong>);
      lastIndex = pattern.lastIndex;
      continue;
    }
    if (codeText) {
      nodes.push(<code key={`code-${match.index}`}>{codeText}</code>);
      lastIndex = pattern.lastIndex;
      continue;
    }
    const markdownLabel = match[4];
    const markdownUrl = match[5];
    const rawToken = markdownUrl ?? match[0];
    const { url, trailing } = markdownUrl ? { url: rawToken, trailing: '' } : trimUrlPunctuation(rawToken);
    const decodedUrl = decodeHtmlEntities(url);
    const descriptor = mediaDescriptor(decodedUrl, markdownLabel);
    if (descriptor) {
      nodes.push(<MediaPreview key={`${decodedUrl}-${match.index}`} descriptor={descriptor} />);
    } else if (isHttpUrl(decodedUrl)) {
      nodes.push(
        <a key={`${decodedUrl}-${match.index}`} href={decodedUrl} target="_blank" rel="noreferrer">
          {markdownLabel || decodedUrl}
        </a>
      );
    } else {
      nodes.push(match[0]);
    }
    if (trailing) {
      nodes.push(trailing);
    }
    lastIndex = pattern.lastIndex;
  }
  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return <>{nodes}</>;
}

function MediaPreview({ descriptor }: { descriptor: MediaDescriptor }) {
  if (descriptor.kind === 'image') {
    return (
      <figure className={styles.mediaPreview}>
        <a href={descriptor.url} target="_blank" rel="noreferrer">
          <img src={descriptor.url} alt={descriptor.label} loading="lazy" decoding="async" referrerPolicy="no-referrer" />
        </a>
      </figure>
    );
  }
  if (descriptor.kind === 'video') {
    return (
      <figure className={styles.mediaPreview}>
        <video src={descriptor.url} controls preload="metadata" />
      </figure>
    );
  }
  return (
    <figure className={styles.mediaPreview}>
      <audio src={descriptor.url} controls preload="metadata" />
    </figure>
  );
}

function MediaLink({ url }: { url: string }) {
  const decodedUrl = decodeHtmlEntities(url);
  const descriptor = mediaDescriptor(decodedUrl);
  if (descriptor) {
    return <MediaPreview descriptor={descriptor} />;
  }
  return <a href={decodedUrl} target="_blank" rel="noreferrer">{decodedUrl}</a>;
}

function SourceIcon({ sourceType }: { sourceType: string }) {
  if (sourceType === 'github') {
    return (
      <svg viewBox="0 0 16 16" aria-hidden="true" focusable="false">
        <path
          fill="currentColor"
          d="M8 1.3a6.7 6.7 0 0 0-2.1 13c.3.1.4-.1.4-.3v-1.1c-1.8.4-2.1-.7-2.1-.7-.3-.7-.7-.9-.7-.9-.6-.4 0-.4 0-.4.6 0 1 .7 1 .7.6 1 1.6.7 1.9.5.1-.4.2-.7.4-.9-1.4-.2-2.9-.7-2.9-3.2 0-.7.2-1.3.7-1.8-.1-.2-.3-.9.1-1.8 0 0 .6-.2 1.9.7.5-.2 1.1-.2 1.7-.2s1.1.1 1.7.2c1.3-.9 1.9-.7 1.9-.7.4.9.2 1.6.1 1.8.4.5.7 1.1.7 1.8 0 2.5-1.5 3-2.9 3.2.2.2.4.6.4 1.2V14c0 .2.1.4.4.3A6.7 6.7 0 0 0 8 1.3Z"
        />
      </svg>
    );
  }
  return <span aria-hidden="true">{sourceType.slice(0, 1).toUpperCase()}</span>;
}

export default StudioResearchInboxPage;
