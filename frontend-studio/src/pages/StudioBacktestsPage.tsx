import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import clsx from 'clsx';
import {
  buildBacktestStreamUrl,
  buildMonteCarloStreamUrl,
  compareBacktests,
  createBacktestBatch,
  createBacktestRun,
  createMonteCarloAnalysis,
  deleteBacktestRuns,
  fetchBacktestChart,
  fetchBacktestAiEvaluation,
  fetchBacktestAiEvaluationPatch,
  fetchBacktestCurves,
  fetchBacktestLogs,
  fetchBacktestReportSummary,
  fetchBacktestRun,
  fetchBacktestRuns,
  fetchBacktestTrades,
  fetchMonteCarloAnalyses,
  fetchMonteCarloReport,
  fetchWorkflowDetail,
  fetchWorkflowVersions,
  fetchWorkflows,
  generateBacktestAiEvaluation,
  saveBacktestAiEvaluation,
  type StudioBacktestAiEvaluation,
  type StudioBacktestAiEvaluationPatch,
  type StudioBacktestCompareEntry,
  type StudioBacktestLogEntry,
  type StudioBacktestReportSummary,
  type StudioBacktestReport,
  type StudioBacktestRunSummary,
  type StudioBacktestTradeRecord,
  type StudioCloudConfigResponse,
  type StudioMonteCarloAnalysisSummary,
  type StudioWorkflowVersionSummary,
  type StudioWorkflowSummary
} from '@services/studioApi';
import {
  formatBrowserCompactDate,
  formatBrowserCompactTime,
  formatBrowserDateTime,
  formatBrowserLocalDateTime,
  parseUtcTimestamp
} from '../utils/time';
import { useTopModalDismiss } from '../utils/modalDismiss';
import { CreditCostMark, GuidedIntro, useOnceGuidance } from '../components/StudioGuidance';
import styles from './StudioBacktestsPage.module.css';

type SortField =
  | 'index'
  | 'side'
  | 'position'
  | 'entry_time'
  | 'entry_price'
  | 'exit_time'
  | 'exit_price'
  | 'holding'
  | 'pnl'
  | 'mae'
  | 'mfe'
  | 'reason';
type SortDirection = 'asc' | 'desc';
type CompareSortKey =
  | 'runId'
  | 'strategyName'
  | 'workflowVersion'
  | 'symbols'
  | 'eeVariantId'
  | 'annualizedReturn'
  | 'calmarRatio'
  | 'sharpeRatio'
  | 'sortinoRatio'
  | 'totalPnl'
  | 'commissionToPnlRatio'
  | 'maxDrawdownPct'
  | 'winRate'
  | 'profitFactor'
  | 'tradesPerYear'
  | 'expectancyPerTrade'
  | 'avgHoldingSeconds'
  | 'largestLossPct';
type CompareNumericKey = Extract<
  CompareSortKey,
  | 'annualizedReturn'
  | 'calmarRatio'
  | 'sharpeRatio'
  | 'sortinoRatio'
  | 'totalPnl'
  | 'commissionToPnlRatio'
  | 'maxDrawdownPct'
  | 'winRate'
  | 'profitFactor'
  | 'tradesPerYear'
  | 'expectancyPerTrade'
  | 'avgHoldingSeconds'
  | 'largestLossPct'
>;
type CompareColumn = {
  key: CompareSortKey;
  label: string;
  numeric?: boolean;
};
type ExitScenarioType = 'spec' | 'fixed' | 'atr' | 'trail_atr';
type InlineExitScenarioType = Exclude<ExitScenarioType, 'spec'>;
const BACKTEST_MARKET_TIMEZONE = 'America/New_York';
const BACKTEST_CHART_PAGE_SIZE = 20_000;
const BACKTEST_RUN_PAGE_SIZE = 10;
const EXIT_SCENARIO_TYPES: ExitScenarioType[] = ['spec', 'fixed', 'atr', 'trail_atr'];
const INLINE_EXIT_SCENARIO_TYPES: InlineExitScenarioType[] = ['fixed', 'atr', 'trail_atr'];
const COMPARE_COLUMNS: CompareColumn[] = [
  { key: 'runId', label: 'Run' },
  { key: 'strategyName', label: 'Strategy' },
  { key: 'workflowVersion', label: 'Version', numeric: true },
  { key: 'symbols', label: 'Symbol' },
  { key: 'eeVariantId', label: 'EE' },
  { key: 'annualizedReturn', label: 'Annual Return', numeric: true },
  { key: 'calmarRatio', label: 'Calmar', numeric: true },
  { key: 'sharpeRatio', label: 'Sharpe', numeric: true },
  { key: 'sortinoRatio', label: 'Sortino', numeric: true },
  { key: 'totalPnl', label: 'PnL', numeric: true },
  { key: 'commissionToPnlRatio', label: 'Commission / PnL', numeric: true },
  { key: 'maxDrawdownPct', label: 'Max DD %', numeric: true },
  { key: 'winRate', label: 'Win Rate', numeric: true },
  { key: 'profitFactor', label: 'Profit Factor', numeric: true },
  { key: 'tradesPerYear', label: 'Trades / Year', numeric: true },
  { key: 'expectancyPerTrade', label: 'Expectancy', numeric: true },
  { key: 'avgHoldingSeconds', label: 'Avg Hold', numeric: true },
  { key: 'largestLossPct', label: 'Largest Loss %', numeric: true }
];
const COMPARE_NUMERIC_KEYS = COMPARE_COLUMNS.filter((column): column is CompareColumn & { key: CompareNumericKey } => Boolean(column.numeric)).map((column) => column.key);
const COMPARE_BETTER_DIRECTION: Partial<Record<CompareNumericKey, 'higher' | 'lower' | 'neutral'>> = {
  annualizedReturn: 'higher',
  calmarRatio: 'higher',
  sharpeRatio: 'higher',
  sortinoRatio: 'higher',
  totalPnl: 'higher',
  commissionToPnlRatio: 'lower',
  maxDrawdownPct: 'lower',
  winRate: 'higher',
  profitFactor: 'higher',
  tradesPerYear: 'neutral',
  expectancyPerTrade: 'higher',
  avgHoldingSeconds: 'neutral',
  largestLossPct: 'higher'
};

const tradeSequenceNumber = (trade: StudioBacktestTradeRecord, fallback: number): number => {
  const match = String(trade.tradeId ?? '').match(/(\d+)$/);
  return match ? Number(match[1]) : fallback;
};

type BacktestStreamPayload = {
  run?: StudioBacktestRunSummary;
  recentLogs?: StudioBacktestLogEntry[];
  messages?: StudioBacktestLogEntry[];
};

type MonteCarloStreamPayload = {
  analysis?: StudioMonteCarloAnalysisSummary;
  report?: Record<string, unknown>;
  streamVersion?: number;
};

interface StudioBacktestsPageProps {
  embedded?: boolean;
  initialWorkflowId?: string | null;
  initialRunId?: string | null;
  autoOpenCreateKey?: number;
  onAutoOpenCreateHandled?: (requestKey: number) => void;
  onOpenWorkflow?: (workflowId: string) => void;
  onOpenSimulation?: (prefill: StudioSimulationPrefill) => void;
  onApplyAiAssessmentPatch?: (patch: StudioBacktestAiEvaluationPatch) => Promise<void> | void;
  studioCloudConfig?: StudioCloudConfigResponse | null;
  onCreditAction?: () => void;
}

export type StudioSimulationPrefill = {
  workflowId: string;
  workflowName?: string;
  workflowVersion?: number | null;
  symbols: string[];
  timeframe: string;
  timeframes: string[];
  startDate?: string;
  endDate?: string;
  initialCash?: string;
  defaultQuantity?: string;
  commissionModel?: string;
};

const numberFmt = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const pctFmt = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2, style: 'percent' });

const asNumber = (value: unknown, fallback = 0): number => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
};

const compareSortValue = (item: StudioBacktestCompareEntry, key: CompareSortKey): string | number => {
  if (key === 'symbols') return item.symbols.join(', ');
  if (key === 'eeVariantId') return item.eeVariantId ?? '';
  if (key === 'workflowVersion') return item.workflowVersion ?? -1;
  return item[key];
};

const compareNumericValue = (item: StudioBacktestCompareEntry, key: CompareNumericKey): number => asNumber(item[key]);

const clamp = (value: number, min: number, max: number): number => Math.min(Math.max(value, min), max);

const formatMoney = (value: unknown): string => {
  const parsed = asNumber(value);
  return `${parsed < 0 ? '-' : ''}$${numberFmt.format(Math.abs(parsed))}`;
};

const formatSignedPct = (value: number): string => {
  if (!Number.isFinite(value)) return '-';
  const sign = value > 0 ? '+' : '';
  return `${sign}${pctFmt.format(value)}`;
};

const formatMcSharpeCi = (item: StudioBacktestCompareEntry): string => {
  const low = item.mc?.sharpeCiLow;
  const high = item.mc?.sharpeCiHigh;
  return low == null || high == null ? '-' : `${numberFmt.format(low)}..${numberFmt.format(high)}`;
};

const formatCompactNumber = (value: unknown): string => {
  const parsed = asNumber(value);
  if (Math.abs(parsed) >= 1_000_000_000) return `${numberFmt.format(parsed / 1_000_000_000)}B`;
  if (Math.abs(parsed) >= 1_000_000) return `${numberFmt.format(parsed / 1_000_000)}M`;
  if (Math.abs(parsed) >= 1_000) return `${numberFmt.format(parsed / 1_000)}K`;
  return numberFmt.format(parsed);
};

const formatTime = (value?: string | null): string => {
  return formatBrowserDateTime(value, '-');
};

const formatLocalDateTime = (value?: string | number | null): string => {
  return formatBrowserLocalDateTime(value, '-');
};

const formatDuration = (seconds: number): string => {
  if (!Number.isFinite(seconds)) return '-';
  let remaining = Math.max(0, Math.floor(seconds));
  const days = Math.floor(remaining / 86400);
  remaining %= 86400;
  const hours = Math.floor(remaining / 3600);
  remaining %= 3600;
  const minutes = Math.floor(remaining / 60);
  const secs = remaining % 60;
  return [
    days ? `${days}d` : '',
    hours ? `${hours}h` : '',
    minutes ? `${minutes}m` : '',
    secs || (!days && !hours && !minutes) ? `${secs}s` : ''
  ]
    .filter(Boolean)
    .join(' ');
};

const compact = (value?: string | null): string => {
  if (!value) return '-';
  return value.length > 18 ? `${value.slice(0, 10)}...${value.slice(-5)}` : value;
};

const formatAxisTime = (value?: string | number | null): string => {
  return formatBrowserCompactTime(value, '-');
};

const formatAxisDate = (value?: string | number | null): string => {
  return formatBrowserCompactDate(value, '-');
};

const dayKey = (value?: string | number | null): string => {
  if (value == null) return '';
  const date = parseUtcTimestamp(value);
  if (!date) return String(value).slice(0, 10);
  return date.toISOString().slice(0, 10);
};

const formatRange = (start?: string | null, end?: string | null): string | null => {
  if (!start || !end) return null;
  return `${formatTime(start)} - ${formatTime(end)}`;
};

const formatReportWindowRange = (
  report: StudioBacktestReportSummary,
  run?: StudioBacktestRunSummary | null
): string => {
  const start = report.window.startTime ?? run?.startTime;
  const end = report.window.endTime ?? run?.endTime;
  return `${formatLocalDateTime(String(start ?? ''))} - ${formatLocalDateTime(String(end ?? ''))}`;
};

const formatWorkflowVersion = (value: unknown): string | null => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return `V${value}`;
  }
  if (typeof value === 'string' && value.trim()) {
    const text = value.trim();
    return /^v/i.test(text) ? text : `V${text}`;
  }
  return null;
};

const workflowVersionLabel = (workflow: Record<string, unknown>, fallback?: unknown): string | null => {
  const versionLabel = typeof workflow.versionLabel === 'string' ? workflow.versionLabel.trim() : '';
  if (versionLabel) {
    return /^v/i.test(versionLabel) ? versionLabel : `V${versionLabel}`;
  }
  const rawVersion = workflow.versionLabel ?? workflow.versionNumber ?? workflow.workflowVersion ?? workflow.version ?? fallback;
  return formatWorkflowVersion(rawVersion);
};

const workflowVersionCell = (value: unknown): string => formatWorkflowVersion(value) ?? '-';

const workflowVersionSuffix = (value: unknown): string => {
  const label = formatWorkflowVersion(value);
  return label ? ` - ${label}` : '';
};

interface BacktestReportDerivedMetrics {
  annualizedReturn: number;
  calmarRatio: number;
  sharpeRatio: number;
  sortinoRatio: number;
  commissionToPnlRatio: number;
  maxDrawdownPct: number;
  tradesPerYear: number;
  expectancyPerTrade: number;
  largestLossPct: number;
}

type CompareEntryLike = Partial<StudioBacktestCompareEntry> & Record<string, unknown>;

const finiteOrNull = (value: unknown): number | null => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
};

const reportDurationDays = (report: StudioBacktestReportSummary): number => {
  const start = Date.parse(String(report.window.startTime ?? ''));
  const end = Date.parse(String(report.window.endTime ?? ''));
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return 0;
  return (end - start) / 86400000;
};

const annualizedReturnFromReport = (report: StudioBacktestReportSummary): number => {
  const explicit = Number(report.execution.annualizedReturn);
  if (Number.isFinite(explicit)) return explicit;
  const initialCash = asNumber(report.execution.initialCash);
  const endingEquity = asNumber(report.execution.endingEquity);
  const totalReturn = asNumber(report.execution.totalReturn);
  const durationDays = reportDurationDays(report);
  if (initialCash <= 0 || endingEquity <= 0 || durationDays < 1) return totalReturn;
  return (endingEquity / initialCash) ** (365.25 / durationDays) - 1;
};

const dailyReturnsFromCurves = (
  curves: StudioBacktestReport['curves'] | null | undefined,
  initialCash: number
): number[] => {
  if (!curves || initialCash <= 0) return [];
  const rows = Array.isArray(curves.equity) ? curves.equity : [];
  const dailyEquity = new Map<string, number>();
  rows.forEach((row) => {
    const time = String(row.time ?? row.timestamp ?? '');
    const day = time.slice(0, 10);
    const value = Number(row.value);
    if (day && Number.isFinite(value)) dailyEquity.set(day, value);
  });
  let priorEquity = initialCash;
  const returns: number[] = [];
  Array.from(dailyEquity.keys()).sort().forEach((day) => {
    const equity = dailyEquity.get(day);
    if (equity == null || priorEquity <= 0) return;
    returns.push((equity - priorEquity) / priorEquity);
    priorEquity = equity;
  });
  return returns;
};

const riskAdjustedMetricsFromReturns = (dailyReturns: number[]): Pick<BacktestReportDerivedMetrics, 'sharpeRatio' | 'sortinoRatio'> => {
  if (dailyReturns.length < 2) return { sharpeRatio: 0, sortinoRatio: 0 };
  const mean = dailyReturns.reduce((sum, value) => sum + value, 0) / dailyReturns.length;
  const variance = dailyReturns.reduce((sum, value) => sum + (value - mean) ** 2, 0) / (dailyReturns.length - 1);
  const stdDev = Math.sqrt(Math.max(variance, 0));
  const sharpeRatio = stdDev > 1e-12 ? (mean / stdDev) * Math.sqrt(252) : 0;
  const downside = dailyReturns.filter((value) => value < 0);
  if (downside.length < 2) return { sharpeRatio, sortinoRatio: 0 };
  const downsideMean = downside.reduce((sum, value) => sum + value, 0) / downside.length;
  const downsideVariance = downside.reduce((sum, value) => sum + (value - downsideMean) ** 2, 0) / (downside.length - 1);
  const downsideDev = Math.sqrt(Math.max(downsideVariance, 0));
  return {
    sharpeRatio,
    sortinoRatio: downsideDev > 1e-12 ? (mean / downsideDev) * Math.sqrt(252) : 0
  };
};

const deriveReportMetrics = (
  report: StudioBacktestReportSummary,
  curves?: StudioBacktestReport['curves'] | null
): BacktestReportDerivedMetrics => {
  const initialCash = asNumber(report.execution.initialCash);
  const durationDays = reportDurationDays(report);
  const totalTrades = asNumber(report.trades.total);
  const annualizedReturn = annualizedReturnFromReport(report);
  const maxDrawdownPct = Number.isFinite(Number(report.execution.maxDrawdownPct))
    ? asNumber(report.execution.maxDrawdownPct)
    : initialCash > 0
      ? asNumber(report.execution.maxDrawdown) / initialCash
      : 0;
  const tradesPerYear = Number.isFinite(Number(report.trades.tradesPerYear))
    ? asNumber(report.trades.tradesPerYear)
    : durationDays > 0
      ? totalTrades * 365.25 / durationDays
      : 0;
  const expectancyPerTrade = Number.isFinite(Number(report.trades.expectancyPerTrade))
    ? asNumber(report.trades.expectancyPerTrade)
    : totalTrades > 0
      ? asNumber(report.execution.totalPnl) / totalTrades
      : 0;
  const commissionToPnlRatio = Number.isFinite(Number(report.execution.commissionToPnlRatio))
    ? asNumber(report.execution.commissionToPnlRatio)
    : Math.abs(asNumber(report.execution.totalPnl)) > 1e-9
      ? asNumber(report.execution.commission) / Math.abs(asNumber(report.execution.totalPnl))
      : 0;
  const explicitSharpe = finiteOrNull(report.execution.sharpeRatio);
  const explicitSortino = finiteOrNull(report.execution.sortinoRatio);
  const dailyReturns = curves ? dailyReturnsFromCurves(curves, initialCash) : [];
  const riskAdjusted = riskAdjustedMetricsFromReturns(dailyReturns);
  const sharpeRatio = explicitSharpe ?? riskAdjusted.sharpeRatio;
  const sortinoRatio = explicitSortino ?? riskAdjusted.sortinoRatio;
  const calmarRatio = Number.isFinite(Number(report.execution.calmarRatio))
    ? asNumber(report.execution.calmarRatio)
    : maxDrawdownPct > 1e-9
      ? annualizedReturn / maxDrawdownPct
      : 0;
  const largestLossPct = Number.isFinite(Number(report.trades.largestLossPct))
    ? asNumber(report.trades.largestLossPct)
    : initialCash > 0
      ? asNumber(report.trades.largestLoss) / initialCash
      : 0;
  return {
    annualizedReturn,
    calmarRatio,
    sharpeRatio,
    sortinoRatio,
    commissionToPnlRatio,
    maxDrawdownPct,
    tradesPerYear,
    expectancyPerTrade,
    largestLossPct
  };
};

const normalizeCompareEntry = (
  item: CompareEntryLike,
  report?: StudioBacktestReportSummary | null,
  curves?: StudioBacktestReport['curves'] | null
): StudioBacktestCompareEntry => {
  const workflow = asRecord(report?.workflow);
  const universe = asRecord(report?.universe);
  const execution = asRecord(report?.execution);
  const trades = asRecord(report?.trades);
  const exitEngine = asRecord(report?.exitEngine);
  const derived = report ? deriveReportMetrics(report, curves) : null;
  const triggerCounts = asRecord(item.eeTriggerCounts ?? exitEngine.triggerCounts);
  return {
    runId: String(item.runId ?? report?.runId ?? ''),
    workflowId: String(item.workflowId ?? workflow.workflowId ?? ''),
    workflowVersion: finiteOrNull(item.workflowVersion) ?? finiteOrNull(workflow.workflowVersion) ?? finiteOrNull(workflow.versionNumber),
    strategyName: String(item.strategyName ?? workflow.name ?? ''),
    symbols: Array.isArray(item.symbols)
      ? item.symbols.map(String)
      : Array.isArray(universe.symbols)
        ? universe.symbols.map(String)
        : [],
    timeframe: String(item.timeframe ?? universe.timeframe ?? ''),
    eeVariantId: item.eeVariantId == null ? String(exitEngine.variantId ?? '') || null : String(item.eeVariantId),
    annualizedReturn: finiteOrNull(item.annualizedReturn) ?? derived?.annualizedReturn ?? 0,
    calmarRatio: finiteOrNull(item.calmarRatio) ?? derived?.calmarRatio ?? 0,
    sharpeRatio: finiteOrNull(item.sharpeRatio) ?? derived?.sharpeRatio ?? 0,
    sortinoRatio: finiteOrNull(item.sortinoRatio) ?? derived?.sortinoRatio ?? 0,
    totalPnl: finiteOrNull(item.totalPnl) ?? asNumber(execution.totalPnl),
    commissionToPnlRatio: finiteOrNull(item.commissionToPnlRatio) ?? derived?.commissionToPnlRatio ?? 0,
    maxDrawdownPct: finiteOrNull(item.maxDrawdownPct) ?? derived?.maxDrawdownPct ?? 0,
    winRate: finiteOrNull(item.winRate) ?? asNumber(trades.winRate),
    profitFactor: finiteOrNull(item.profitFactor) ?? asNumber(trades.profitFactor),
    tradesPerYear: finiteOrNull(item.tradesPerYear) ?? derived?.tradesPerYear ?? 0,
    expectancyPerTrade: finiteOrNull(item.expectancyPerTrade) ?? derived?.expectancyPerTrade ?? 0,
    avgHoldingSeconds: finiteOrNull(item.avgHoldingSeconds) ?? asNumber(trades.avgHoldingSeconds),
    largestWin: finiteOrNull(item.largestWin) ?? asNumber(trades.largestWin),
    largestLossPct: finiteOrNull(item.largestLossPct) ?? derived?.largestLossPct ?? 0,
    eeTriggerCounts: Object.fromEntries(
      Object.entries(triggerCounts).map(([key, value]) => [key, asNumber(value)])
    ),
    mc: item.mc ?? null
  };
};

const zonedDateTimeToUtcIso = (dateText: string, timeText: string, timeZone: string): string => {
  const [year, month, day] = dateText.split('-').map(Number);
  const [hour, minute, second] = timeText.split(':').map(Number);
  const desiredUtcMs = Date.UTC(year, month - 1, day, hour, minute, second || 0);
  const formatter = new Intl.DateTimeFormat('en-US', {
    timeZone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23'
  });
  const parts = Object.fromEntries(formatter.formatToParts(new Date(desiredUtcMs)).map((part) => [part.type, part.value]));
  const renderedUtcMs = Date.UTC(
    Number(parts.year),
    Number(parts.month) - 1,
    Number(parts.day),
    Number(parts.hour),
    Number(parts.minute),
    Number(parts.second)
  );
  return new Date(desiredUtcMs + (desiredUtcMs - renderedUtcMs)).toISOString();
};

const backtestWindowFromDates = (startDate: string, endDate: string) => ({
  startTime: zonedDateTimeToUtcIso(startDate, '00:00:00', BACKTEST_MARKET_TIMEZONE),
  endTime: zonedDateTimeToUtcIso(endDate, '23:59:59', BACKTEST_MARKET_TIMEZONE)
});

type BacktestFormState = {
  workflowId: string;
  workflowVersion: string;
  symbols: string;
  timeframe: string;
  timeframes: string[];
  startTime: string;
  endTime: string;
  initialCash: string;
  defaultQuantity: string;
  commissionModel: string;
  offsetPrice: string;
  profitLossRatio: string;
  atrPeriod: string;
  atrMultiplier: string;
  activateAtRR: string;
  maxHoldingMinutes: string;
  selectedExitTypes: ExitScenarioType[];
};

const asRecord = (value: unknown): Record<string, unknown> => (
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
);

const MANUAL_AI_EVALUATION_TEMPLATE = JSON.stringify({
  recommendation: 'paper_test',
  confidenceScore: 0.72,
  summary: 'Short human-reviewed assessment of the backtest report.',
  strengths: [],
  weaknesses: [],
  riskWarnings: [],
  nextActions: []
}, null, 2);

const asArray = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);

const dateInputInZone = (value: unknown, timeZone = BACKTEST_MARKET_TIMEZONE): string => {
  if (!value) return '';
  const date = value instanceof Date
    ? value
    : parseUtcTimestamp(typeof value === 'number' ? value : String(value));
  if (!date) return String(value).slice(0, 10);
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat('en-CA', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit'
    }).formatToParts(date).map((part) => [part.type, part.value])
  );
  return `${parts.year}-${parts.month}-${parts.day}`;
};

const numberString = (value: unknown, fallback: string): string => (
  Number.isFinite(Number(value)) ? String(value) : fallback
);

const scenarioFromExitEngine = (exitEngine: Record<string, unknown>): ExitScenarioType => {
  const source = String(exitEngine.source || '').trim().toLowerCase();
  const overrideId = exitEngine.overrideId;
  if (source === 'spec' || overrideId === 'spec') return 'spec';
  return EXIT_SCENARIO_TYPES.includes(overrideId as ExitScenarioType) ? overrideId as ExitScenarioType : 'fixed';
};

const applyExitSpecToForm = (form: BacktestFormState, exitType: ExitScenarioType, spec: Record<string, unknown>): BacktestFormState => {
  if (exitType === 'spec') {
    return {
      ...form,
      selectedExitTypes: ['spec']
    };
  }
  const layers = asRecord(asRecord(spec.strategyEESpec).layers);
  const riskRules = Array.isArray(layers.risk) ? layers.risk.map(asRecord) : [];
  const profitRules = Array.isArray(layers.profit) ? layers.profit.map(asRecord) : [];
  const hardStop = riskRules.find((rule) => rule.type === 'hardStop');
  const timeStop = riskRules.find((rule) => rule.type === 'timeStop');
  const takeProfit = profitRules.find((rule) => rule.type === 'takeProfit');
  const trailingStop = profitRules.find((rule) => rule.type === 'trailingStop');
  const hardStopParams = asRecord(hardStop?.params);
  const timeStopParams = asRecord(timeStop?.params);
  const takeProfitParams = asRecord(takeProfit?.params);
  const trailingStopParams = asRecord(trailingStop?.params);
  return {
    ...form,
    selectedExitTypes: [exitType],
    offsetPrice: numberString(hardStopParams.value, form.offsetPrice),
    profitLossRatio: numberString(takeProfitParams.rr, form.profitLossRatio),
    atrPeriod: numberString(hardStopParams.atrPeriod ?? trailingStopParams.atrPeriod, form.atrPeriod),
    atrMultiplier: numberString(hardStopParams.atrMultiplier ?? hardStopParams.multiplier ?? trailingStopParams.atrMultiplier ?? trailingStopParams.multiplier, form.atrMultiplier),
    activateAtRR: numberString(trailingStopParams.activateAtRR, form.activateAtRR),
    maxHoldingMinutes: numberString(timeStopParams.maxHoldingMinutes, form.maxHoldingMinutes)
  };
};

const formFromBacktestRequest = (
  request: Record<string, unknown>,
  current: BacktestFormState
): BacktestFormState => {
  const execution = asRecord(request.execution);
  const exitEngine = asRecord(request.exitEngine);
  const overrideSpec = asRecord(exitEngine.overrideSpec);
  const symbols = Array.isArray(request.symbols) ? request.symbols.map(String).filter(Boolean).join(',') : current.symbols;
  const timeframe = String(request.timeframe || current.timeframe);
  const timeframes = Array.isArray(request.timeframes)
    ? request.timeframes.map(String).filter(Boolean)
    : [timeframe];
  const exitType = scenarioFromExitEngine(exitEngine);
  return applyExitSpecToForm(
    {
      ...current,
      workflowId: String(request.workflowId || current.workflowId),
      workflowVersion: request.workflowVersion == null ? current.workflowVersion : String(request.workflowVersion),
      symbols,
      timeframe,
      timeframes: timeframes.length ? timeframes : [timeframe],
      startTime: dateInputInZone(request.startTime),
      endTime: dateInputInZone(request.endTime),
      initialCash: numberString(execution.initialCash, current.initialCash),
      defaultQuantity: numberString(execution.defaultQuantity, current.defaultQuantity),
      commissionModel: String(execution.commissionModel || current.commissionModel)
    },
    exitType,
    overrideSpec
  );
};

function useLazyVisible<T extends HTMLElement>(active: boolean, resetKey: string | null) {
  const ref = useRef<T | null>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    setVisible(false);
  }, [resetKey]);
  useEffect(() => {
    if (!active || visible) return undefined;
    const node = ref.current;
    if (!node) return undefined;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setVisible(true);
          observer.disconnect();
        }
      },
      { rootMargin: '360px 0px' }
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [active, visible]);
  return [ref, visible] as const;
}

const formatRunProgressText = (run: StudioBacktestRunSummary): string => {
  if (run.status === 'failed') {
    return run.error ?? run.statusMessage ?? 'Backtest failed.';
  }
  const message = run.statusMessage ?? 'Backtest running.';
  const barsText = `${run.processedBars}/${run.totalBars} bars`;
  return message.includes(barsText) ? message : `${message} ${barsText}`;
};

const backtestBatchProgress = (run: StudioBacktestRunSummary) => {
  const match = /(?:internal )?(?:batch|chunk)\s+(\d+)\s*\/\s*(\d+)/i.exec(run.statusMessage ?? '');
  return {
    current: match?.[1] ?? '1',
    total: match?.[2] ?? '1',
    processedBars: numberFmt.format(run.processedBars),
    totalBars: numberFmt.format(run.totalBars),
    percent: numberFmt.format(Math.round(run.progress * 100)),
  };
};

const BacktestProgressMeta = ({ run }: { run: StudioBacktestRunSummary }) => {
  const progress = backtestBatchProgress(run);
  return (
    <div className={styles.backtestProgressMeta} aria-label="Backtest progress">
      <span>Batch <strong>{progress.current}</strong> / <strong>{progress.total}</strong></span>
      <span>Replayed <strong>{progress.processedBars}</strong> / <strong>{progress.totalBars}</strong> bars</span>
      <span>Complete <strong>{progress.percent}%</strong></span>
    </div>
  );
};

const defaultDateRange = () => {
  const end = new Date();
  const start = new Date(end);
  start.setFullYear(start.getFullYear() - 1);
  return { start: dateInputInZone(start), end: dateInputInZone(end) };
};

const workflowTimeframe = (workflow?: StudioWorkflowSummary | null): string => {
  const raw = workflow as unknown as { executionProfile?: { timeframe?: string | null }; primaryTimeframe?: string | null };
  return raw?.executionProfile?.timeframe || raw?.primaryTimeframe || '1m';
};

const uniqueTimeframes = (items: Array<string | null | undefined>): string[] =>
  Array.from(new Set(items.map((item) => String(item || '').trim()).filter(Boolean)));

const runTimeframeLabel = (run: { timeframe: string; timeframes?: string[] }): string =>
  (run.timeframes?.length ? run.timeframes : [run.timeframe]).join(', ');

const workflowTimeframes = (workflow: {
  executionProfile?: { timeframe?: string | null; subscriptionTargets?: Array<{ stream?: string; timeframe?: string | null }> };
  universeSpec?: { primaryTimeframe?: string | null };
  dataSubscriptionSpec?: { subscriptions?: Array<{ stream?: string; timeframe?: string | null }> };
  nodes?: Array<{ type?: string; config?: Record<string, unknown> }>;
}): string[] => {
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

const timeframeMinutes = (timeframe: string): number => {
  const match = timeframe.trim().toLowerCase().match(/^(\d+)(m|h|d)$/);
  if (!match) return 1;
  const value = Number(match[1] || 1);
  const unit = match[2];
  if (unit === 'h') return value * 60;
  if (unit === 'd') return value * 1440;
  return value;
};

const buildExitEngineSpec = (type: InlineExitScenarioType, params: Record<string, unknown>, workflowId: string, timeframe: string) => {
  const offsetPrice = Number(params.offsetPrice || 8);
  const profitLossRatio = Number(params.profitLossRatio || 2);
  const atrPeriod = Number(params.atrPeriod || 14);
  const atrMultiplier = Number(params.atrMultiplier || 2);
  const maxHoldingMinutes = Number(params.maxHoldingMinutes || 0);
  const maxHoldingBars = maxHoldingMinutes > 0 ? Math.max(1, Math.ceil(maxHoldingMinutes / timeframeMinutes(timeframe))) : 0;
  const riskRules: Array<Record<string, unknown>> =
    type === 'fixed'
      ? [
          {
            ruleId: 'hard_stop.fixed_points',
            layer: 'risk',
            type: 'hardStop',
            enabled: true,
            params: { value: offsetPrice, orderType: 'stop' }
          }
        ]
      : [
          {
            ruleId: 'hard_stop.atr_multiple',
            layer: 'risk',
            type: 'hardStop',
            enabled: true,
            params: { atrPeriod, atrMultiplier, orderType: 'stop' }
          }
        ];
  if (maxHoldingBars > 0) {
    riskRules.push({
      ruleId: 'time_stop.not_profitable',
      layer: 'risk',
      type: 'timeStop',
      enabled: true,
      params: { maxHoldingBars, maxHoldingMinutes }
    });
  }
  const profitRules =
    type === 'trail_atr'
      ? [
          {
            ruleId: 'take_profit.rr',
            layer: 'profit',
            type: 'takeProfit',
            enabled: true,
            params: { rr: profitLossRatio, action: 'exit_position', orderType: 'limit' }
          },
          {
            ruleId: 'trailing_stop.atr',
            layer: 'profit',
            type: 'trailingStop',
            enabled: true,
            params: { atrPeriod, atrMultiplier, activateAtRR: Number(params.activateAtRR || 1), monotonic: true }
          }
        ]
      : [
          {
            ruleId: 'take_profit.rr',
            layer: 'profit',
            type: 'takeProfit',
            enabled: true,
            params: { rr: profitLossRatio, action: 'exit_position', orderType: 'limit' }
          }
        ];
  return {
    schemaVersion: 'ee.v2',
    eeSpecId: `ee.${workflowId}.${type}`,
    enabled: true,
    mode: 'strategy_first',
    fallbackPolicy: { whenStrategyEEMissing: 'fail', whenRuleUnsupported: 'fail' },
    strategyEESpec: {
      scope: 'strategy_position',
      runtime: { evaluationFrequency: 'on_bar_close', timeframe, priceSource: 'close' },
      layers: { risk: riskRules, profit: profitRules, state: [] },
      arbitration: { profitLayerMayOnlyTightenRisk: true }
    }
  };
};

const buildExitEnginePayload = (type: ExitScenarioType, params: Record<string, unknown>, workflowId: string, timeframe: string) => {
  if (type === 'spec') {
    return {
      id: 'spec',
      source: 'spec',
      overrideId: 'spec'
    };
  }
  return {
    id: type,
    source: 'inline',
    overrideId: type,
    overrideSpec: buildExitEngineSpec(type, params, workflowId, timeframe)
  };
};

type LineChartValue = {
  index: number;
  y: number;
  label: string;
  dayChangePct: number;
};

function LineChart({
  points,
  benchmarkPoints,
  color = '#1667d9',
  benchmarkColor = '#d97706',
  focusTime
}: {
  points: Array<Record<string, unknown>>;
  benchmarkPoints?: Array<Record<string, unknown>>;
  color?: string;
  benchmarkColor?: string;
  focusTime?: string | null;
}) {
  const [zoom, setZoom] = useState(1);
  const [scrollLeft, setScrollLeft] = useState(0);
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [viewportWidth, setViewportWidth] = useState(980);
  useEffect(() => {
    const node = scrollRef.current;
    if (!node) return undefined;
    const update = () => setViewportWidth(Math.max(320, node.clientWidth));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  const buildDailyValues = (rows: Array<Record<string, unknown>>): LineChartValue[] =>
    Array.from(
      rows
      .reduce((map, item) => {
        const label = String(item.time ?? item.timestamp ?? '');
        const key = dayKey(label);
        const y = asNumber(item.value, Number.NaN);
        if (key && Number.isFinite(y)) {
          map.set(key, { y, label: key });
        }
        return map;
      }, new Map<string, { y: number; label: string }>())
      .entries()
    )
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([, item], index, all) => {
        const previous = all[index - 1]?.[1]?.y;
        return {
          index,
          y: item.y,
          label: item.label,
          dayChangePct: previous && previous !== 0 ? (item.y - previous) / Math.abs(previous) : 0
        };
      });
  const values = buildDailyValues(points);
  const benchmarkByDay = new Map(buildDailyValues(benchmarkPoints ?? []).map((item) => [item.label, item]));
  const benchmarkValues = values
    .map((item) => {
      const benchmark = benchmarkByDay.get(item.label);
      return benchmark ? { ...benchmark, index: item.index } : null;
    })
    .filter((item): item is LineChartValue => item != null);
  useEffect(() => {
    if (!values.length) return;
    setZoom(Math.max(1, (viewportWidth - 28 - 4) / Math.max(values.length - 1, 1)));
    setScrollLeft(0);
  }, [values.length, viewportWidth]);
  useEffect(() => {
    if (!focusTime || !scrollRef.current || !values.length) return;
    const targetDay = dayKey(focusTime);
    const target = values.find((item) => item.label === targetDay);
    if (!target) return;
    scrollRef.current.scrollLeft = Math.max(0, leftPad + target.index * zoom - viewportWidth / 2);
  }, [focusTime, values, viewportWidth, zoom]);
  if (!values.length) {
    return <div className={styles.empty}>No curve data.</div>;
  }
  const height = 340;
  const chartHeight = height - 60;
  const axisWidth = 112;
  const leftPad = 0;
  const rightPad = 28;
  const topPad = 20;
  const width = Math.max(viewportWidth, (values.length - 1) * zoom + leftPad + rightPad + 4);
  const visibleStart = Math.max(0, Math.floor(Math.max(scrollLeft - leftPad, 0) / zoom) - 2);
  const visibleEnd = Math.min(values.length - 1, Math.ceil((scrollLeft + viewportWidth) / zoom) + 2);
  const visibleValues = values.slice(visibleStart, visibleEnd + 1);
  const visibleBenchmarkValues = benchmarkValues.filter((item) => item.index >= visibleStart && item.index <= visibleEnd);
  const visibleYAxisValues = [...visibleValues, ...visibleBenchmarkValues];
  const rawMin = Math.min(...visibleYAxisValues.map((item) => item.y));
  const rawMax = Math.max(...visibleYAxisValues.map((item) => item.y));
  const pad = Math.max((rawMax - rawMin) * 0.08, Math.abs(rawMax || rawMin) * 0.002, 1);
  const min = rawMin - pad;
  const max = rawMax + pad;
  const span = max - min || 1;
  const buildPath = (rows: LineChartValue[]) => rows
    .map((item) => {
      const x = leftPad + item.index * zoom;
      const y = topPad + chartHeight - ((item.y - min) / span) * chartHeight;
      return `${item.index === rows[0]?.index ? 'M' : 'L'} ${x.toFixed(2)} ${y.toFixed(2)}`;
    })
    .join(' ');
  const path = buildPath(visibleValues);
  const benchmarkPath = buildPath(visibleBenchmarkValues);
  const yTicks = Array.from({ length: 5 }, (_, index) => min + (span * index) / 4);
  const xStep = Math.max(1, Math.ceil(110 / zoom));
  const xTicks = visibleValues.filter((item) => item.index % xStep === 0);
  const hover = hoverIndex == null ? null : values[hoverIndex] ?? null;
  const hoverBenchmark = hover ? benchmarkByDay.get(hover.label) ?? null : null;
  const hoverX = hover ? leftPad + hover.index * zoom : 0;
  const hoverY = hover ? topPad + chartHeight - ((hover.y - min) / span) * chartHeight : 0;
  return (
    <div className={styles.interactiveChart}>
      <div className={styles.chartToolbar}>
        <span>{formatAxisDate(values[visibleStart]?.label)} - {formatAxisDate(values[visibleEnd]?.label)}</span>
        <div className={styles.chartLegend}>
          <span><i style={{ background: color }} />Equity</span>
          {benchmarkValues.length ? <span><i style={{ background: benchmarkColor }} />Buy and Hold</span> : null}
        </div>
        <div className={styles.chartButtons}>
          <button type="button" onClick={() => setZoom((current) => Math.max(1, current - 8))}>-</button>
          <button type="button" onClick={() => setZoom(Math.max(1, (viewportWidth - rightPad - 4) / Math.max(values.length - 1, 1)))}>Fit</button>
          <button type="button" onClick={() => setZoom((current) => Math.min(120, current + 8))}>+</button>
        </div>
      </div>
      <div className={styles.chartPlotRow}>
        <svg className={styles.chartYAxis} width={axisWidth} height={height} viewBox={`0 0 ${axisWidth} ${height}`} aria-hidden="true">
          <rect x="0" y="0" width={axisWidth} height={height} fill="#fbfdff" />
          {yTicks.map((tick) => {
            const y = topPad + chartHeight - ((tick - min) / span) * chartHeight;
            return (
              <g key={tick}>
                <line x1={axisWidth - 1} x2={axisWidth} y1={y} y2={y} stroke="#e2e8f0" />
                <text x={axisWidth - 12} y={y + 4} textAnchor="end" fontSize="11" fill="#52657a">{formatMoney(tick)}</text>
              </g>
            );
          })}
          {hover ? (
            <g>
              <line x1={0} x2={axisWidth} y1={hoverY} y2={hoverY} stroke="#64748b" strokeDasharray="3 4" />
              <rect x="4" y={clamp(hoverY - 11, 2, height - 24)} width={axisWidth - 10} height="22" rx="4" fill="#ffffff" stroke="#cbd8e6" />
              <text x={axisWidth - 12} y={clamp(hoverY + 4, 16, height - 8)} textAnchor="end" fontSize="11" fill="#172033" fontWeight="800">
                {formatMoney(hover.y)}
              </text>
            </g>
          ) : null}
        </svg>
        <div ref={scrollRef} className={styles.chartScroll} onScroll={(event) => setScrollLeft(event.currentTarget.scrollLeft)}>
        <svg
          className={styles.chartSvg}
          width={width}
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label="equity curve"
          onMouseLeave={() => setHoverIndex(null)}
          onMouseMove={(event) => {
            const rect = event.currentTarget.getBoundingClientRect();
            const x = event.clientX - rect.left;
            const index = Math.max(0, Math.min(values.length - 1, Math.round((x - leftPad) / zoom)));
            setHoverIndex(index);
          }}
        >
          <rect x="0" y="0" width={width} height={height} fill="#fbfdff" />
          {yTicks.map((tick) => {
            const y = topPad + chartHeight - ((tick - min) / span) * chartHeight;
            return (
              <g key={tick}>
                <line x1={leftPad} x2={width - rightPad} y1={y} y2={y} stroke="#e2e8f0" />
              </g>
            );
          })}
          {xTicks.map((tick) => {
            const x = leftPad + tick.index * zoom;
            return (
              <g key={`${tick.index}-${tick.label}`}>
                <line x1={x} x2={x} y1={topPad} y2={topPad + chartHeight} stroke="#f1f5f9" />
                <text x={x} y={height - 14} textAnchor="middle" fontSize="11" fill="#52657a">{formatAxisDate(tick.label)}</text>
              </g>
            );
          })}
          <path d={path} fill="none" stroke={color} strokeWidth="2.5" />
          {benchmarkPath ? <path d={benchmarkPath} fill="none" stroke={benchmarkColor} strokeWidth="2.5" strokeDasharray="6 4" /> : null}
          {hover ? (
            <g>
              <circle cx={hoverX} cy={hoverY} r="5" fill="#ffffff" stroke={color} strokeWidth="2" />
              <line x1={hoverX} x2={hoverX} y1={topPad} y2={topPad + chartHeight} stroke="#94a3b8" strokeDasharray="4 4" />
              <line x1={leftPad} x2={width - rightPad} y1={hoverY} y2={hoverY} stroke="#94a3b8" strokeDasharray="4 4" />
              <g transform={`translate(${clamp(hoverX - 34, 0, width - 76)}, ${height - 40})`}>
                <rect width="76" height="22" rx="4" fill="#ffffff" stroke="#cbd8e6" />
                <text x="38" y="15" textAnchor="middle" fontSize="11" fill="#172033" fontWeight="800">{formatAxisDate(hover.label)}</text>
              </g>
              <g transform={`translate(${Math.min(Math.max(hoverX + 12, leftPad), width - 210)}, ${Math.max(8, hoverY - 48)})`}>
                <rect width="198" height="58" rx="5" fill="#0f172a" opacity="0.94" />
                <text x="10" y="19" fontSize="11" fill="#dbeafe">{hover.label}</text>
                <text x="10" y="37" fontSize="11" fill="#ffffff">Equity {formatMoney(hover.y)}</text>
                <text x="10" y="51" fontSize="11" fill={hoverBenchmark ? '#fed7aa' : hover.dayChangePct >= 0 ? '#86efac' : '#fecaca'}>
                  {hoverBenchmark ? `Buy Hold ${formatMoney(hoverBenchmark.y)}` : `Daily ${formatSignedPct(hover.dayChangePct)}`}
                </text>
              </g>
            </g>
          ) : null}
        </svg>
        </div>
      </div>
    </div>
  );
}

function CandleChart({
  chart,
  trades,
  focusTime,
  loadingMore = false,
  onLoadEarlier,
  onLoadLater
}: {
  chart: StudioBacktestReport['chart'];
  trades: StudioBacktestTradeRecord[];
  focusTime?: string | null;
  loadingMore?: boolean;
  onLoadEarlier?: () => void;
  onLoadLater?: () => void;
}) {
  const [zoom, setZoom] = useState(10);
  const [scrollLeft, setScrollLeft] = useState(0);
  const [hover, setHover] = useState<{ index: number; y: number } | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const edgeLoadRef = useRef<{ left: number; right: number }>({ left: 0, right: 0 });
  const [viewportWidth, setViewportWidth] = useState(980);
  useEffect(() => {
    const node = scrollRef.current;
    if (!node) return undefined;
    const update = () => setViewportWidth(Math.max(320, node.clientWidth));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  const bars = chart?.bars ?? [];
  const height = 380;
  const chartHeight = height - 66;
  const axisWidth = 112;
  const leftPad = 0;
  const rightPad = 30;
  const topPad = 20;
  const candleGap = zoom;
  const candleWidth = Math.max(3, Math.min(14, zoom * 0.72));
  const barTimes = bars.map((bar) => new Date(bar.timestamp).getTime());
  const nearestBarIndex = (timeValue: string): number => {
    const target = new Date(timeValue).getTime();
    if (!Number.isFinite(target) || !barTimes.length) return -1;
    let bestIndex = 0;
    let bestDistance = Number.POSITIVE_INFINITY;
    barTimes.forEach((time, index) => {
      const distance = Math.abs(time - target);
      if (distance < bestDistance) {
        bestDistance = distance;
        bestIndex = index;
      }
    });
    return bestIndex;
  };
  useEffect(() => {
    if (!focusTime || !scrollRef.current) return;
    const targetIndex = nearestBarIndex(focusTime);
    if (targetIndex < 0) return;
    scrollRef.current.scrollLeft = Math.max(0, leftPad + targetIndex * candleGap - viewportWidth / 2);
  }, [focusTime, barTimes, candleGap, viewportWidth]);
  if (!bars.length) {
    return <div className={styles.empty}>No K-line data.</div>;
  }
  const width = Math.max(viewportWidth, bars.length * candleGap + leftPad + rightPad);
  const visibleStart = Math.max(0, Math.floor(Math.max(scrollLeft - leftPad, 0) / candleGap) - 3);
  const visibleEnd = Math.min(bars.length - 1, Math.ceil((scrollLeft + viewportWidth) / candleGap) + 3);
  const visibleBars = bars.slice(visibleStart, visibleEnd + 1);
  const rawMin = Math.min(...visibleBars.map((bar) => asNumber(bar.low)));
  const rawMax = Math.max(...visibleBars.map((bar) => asNumber(bar.high)));
  const pad = Math.max((rawMax - rawMin) * 0.08, Math.abs(rawMax || rawMin) * 0.001, 1);
  const min = rawMin - pad;
  const max = rawMax + pad;
  const span = max - min || 1;
  const priceHeight = Math.round(chartHeight * 0.72);
  const volumeTop = topPad + priceHeight + 24;
  const volumeHeight = Math.max(48, chartHeight - priceHeight - 22);
  const xFor = (index: number) => leftPad + index * candleGap;
  const yFor = (price: number) => topPad + priceHeight - ((price - min) / span) * priceHeight;
  const priceForY = (y: number): number => {
    const ratio = clamp(y - topPad, 0, priceHeight) / priceHeight;
    return max - span * ratio;
  };
  const markerByIndex = new Map<number, Array<Record<string, unknown>>>();
  trades.forEach((trade) => {
    const entryIndex = nearestBarIndex(trade.entryTime);
    if (entryIndex >= 0) {
      const marker = {
        price: trade.entryPrice,
        color: trade.side === 'LONG' ? '#16a34a' : '#dc2626',
        text: `${trade.side} entry`,
        isExit: false
      };
      markerByIndex.set(entryIndex, [...(markerByIndex.get(entryIndex) ?? []), marker]);
    }
    const exitIndex = nearestBarIndex(trade.exitTime);
    if (exitIndex >= 0) {
      const marker = {
        price: trade.exitPrice,
        color: trade.side === 'LONG' ? '#dc2626' : '#16a34a',
        text: `exit ${formatMoney(trade.pnl)}`,
        isExit: true
      };
      markerByIndex.set(exitIndex, [...(markerByIndex.get(exitIndex) ?? []), marker]);
    }
  });
  const yTicks = Array.from({ length: 6 }, (_, index) => min + (span * index) / 5);
  const xStep = Math.max(1, Math.ceil(150 / candleGap));
  const maxVolume = Math.max(1, ...visibleBars.map((bar) => asNumber(bar.volume, 0)));
  const hoverBar = hover ? bars[hover.index] : null;
  const hoverX = hover ? xFor(hover.index) : 0;
  const hoverY = hover ? clamp(hover.y, topPad, volumeTop + volumeHeight) : 0;
  const hoverPrice = hover ? priceForY(hoverY) : 0;
  const hoverUp = hoverBar ? asNumber(hoverBar.close) >= asNumber(hoverBar.open) : true;
  const hoverColor = hoverUp ? '#16a34a' : '#dc2626';
  return (
    <div className={styles.interactiveChart}>
      <div className={styles.chartToolbar}>
        <span>
          {formatAxisTime(bars[visibleStart]?.timestamp)} - {formatAxisTime(bars[visibleEnd]?.timestamp)}
          {loadingMore ? ' · Loading more...' : ''}
        </span>
        <div className={styles.chartButtons}>
          <button type="button" onClick={() => setZoom((current) => Math.max(1, current - 2))}>-</button>
          <button type="button" onClick={() => setZoom(Math.max(1, (viewportWidth - rightPad - 4) / Math.max(bars.length - 1, 1)))}>Fit</button>
          <button type="button" onClick={() => setZoom((current) => Math.min(34, current + 2))}>+</button>
        </div>
      </div>
      <div className={styles.chartPlotRow}>
        <svg className={styles.chartYAxis} width={axisWidth} height={height} viewBox={`0 0 ${axisWidth} ${height}`} aria-hidden="true">
          <rect x="0" y="0" width={axisWidth} height={height} fill="#fbfdff" />
          {yTicks.map((tick) => {
            const y = yFor(tick);
            return (
              <g key={tick}>
                <line x1={axisWidth - 1} x2={axisWidth} y1={y} y2={y} stroke="#e2e8f0" />
                <text x={axisWidth - 12} y={y + 4} textAnchor="end" fontSize="11" fill="#52657a">{numberFmt.format(tick)}</text>
              </g>
            );
          })}
          {hover ? (
            <g>
              <line x1={0} x2={axisWidth} y1={clamp(hoverY, topPad, topPad + priceHeight)} y2={clamp(hoverY, topPad, topPad + priceHeight)} stroke="#64748b" strokeDasharray="3 4" />
              <rect x="4" y={clamp(hoverY - 11, 2, height - 24)} width={axisWidth - 10} height="22" rx="4" fill="#ffffff" stroke="#cbd8e6" />
              <text x={axisWidth - 12} y={clamp(hoverY + 4, 16, height - 8)} textAnchor="end" fontSize="11" fill="#172033" fontWeight="800">
                {numberFmt.format(hoverPrice)}
              </text>
            </g>
          ) : null}
          <line x1={0} x2={axisWidth} y1={volumeTop} y2={volumeTop} stroke="#e2e8f0" />
          <text x={axisWidth - 12} y={volumeTop + 16} textAnchor="end" fontSize="10" fill="#64748b" fontWeight="700">Vol</text>
        </svg>
        <div
          ref={scrollRef}
          className={styles.chartScroll}
          onScroll={(event) => {
            const node = event.currentTarget;
            setScrollLeft(node.scrollLeft);
            if (loadingMore) return;
            const now = Date.now();
            if (node.scrollLeft <= 80 && onLoadEarlier && now - edgeLoadRef.current.left > 800) {
              edgeLoadRef.current.left = now;
              onLoadEarlier();
            }
            if (
              node.scrollWidth - node.clientWidth - node.scrollLeft <= 80 &&
              onLoadLater &&
              now - edgeLoadRef.current.right > 800
            ) {
              edgeLoadRef.current.right = now;
              onLoadLater();
            }
          }}
        >
        <svg
          className={styles.chartSvg}
          width={width}
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label="candlestick chart"
          onMouseLeave={() => setHover(null)}
          onMouseMove={(event) => {
            const rect = event.currentTarget.getBoundingClientRect();
            const x = event.clientX - rect.left;
            const y = event.clientY - rect.top;
            const index = clamp(Math.round((x - leftPad) / candleGap), 0, bars.length - 1);
            setHover({ index, y });
          }}
        >
          <rect x="0" y="0" width={width} height={height} fill="#fbfdff" />
          {yTicks.map((tick) => {
            const y = yFor(tick);
            return (
              <g key={tick}>
                <line x1={leftPad} x2={width - rightPad} y1={y} y2={y} stroke="#e2e8f0" />
              </g>
            );
          })}
          <line x1={leftPad} x2={width - rightPad} y1={volumeTop} y2={volumeTop} stroke="#e2e8f0" />
          {visibleBars.map((bar, offset) => {
            const index = visibleStart + offset;
            const x = xFor(index);
            if (index % xStep === 0) {
              return (
                <g key={`tick-${bar.timestamp}-${index}`}>
                  <line x1={x} x2={x} y1={topPad} y2={volumeTop + volumeHeight} stroke="#f1f5f9" />
                  <text x={x} y={height - 14} textAnchor="middle" fontSize="11" fill="#52657a">{formatAxisTime(bar.timestamp)}</text>
                </g>
              );
            }
            return null;
          })}
          {visibleBars.map((bar, offset) => {
            const index = visibleStart + offset;
            const x = xFor(index);
            const open = asNumber(bar.open);
            const close = asNumber(bar.close);
            const high = asNumber(bar.high);
            const low = asNumber(bar.low);
            const up = close >= open;
            const bodyY = Math.min(yFor(open), yFor(close));
            const bodyHeight = Math.max(Math.abs(yFor(open) - yFor(close)), 2);
            const ownMarkers = markerByIndex.get(index) ?? [];
            const volume = asNumber(bar.volume, 0);
            const volumeBarHeight = maxVolume > 0 ? (volume / maxVolume) * (volumeHeight - 8) : 0;
            const volumeY = volumeTop + volumeHeight - volumeBarHeight;
            return (
              <g key={`${bar.timestamp}-${index}`}>
                <line x1={x} x2={x} y1={yFor(high)} y2={yFor(low)} stroke={up ? '#16803c' : '#c02626'} />
                <rect x={x - candleWidth / 2} y={bodyY} width={candleWidth} height={bodyHeight} fill={up ? '#16a34a' : '#dc2626'} />
                <rect
                  x={x - candleWidth / 2}
                  y={volumeY}
                  width={candleWidth}
                  height={Math.max(volumeBarHeight, 1)}
                  fill={up ? 'rgba(22,163,74,0.34)' : 'rgba(220,38,38,0.34)'}
                />
                {ownMarkers.map((marker, markerIndex) => {
                  const price = asNumber(marker.price ?? close, close);
                  const isExit = marker.isExit === true;
                  const markerY = yFor(price) + (isExit ? -12 : 12);
                  const points = isExit
                    ? `${x - 7},${markerY - 6} ${x + 7},${markerY - 6} ${x},${markerY + 7}`
                    : `${x - 7},${markerY + 6} ${x + 7},${markerY + 6} ${x},${markerY - 7}`;
                  return (
                    <g key={markerIndex}>
                      <polygon points={points} fill={String(marker.color ?? '#2563eb')} stroke="#ffffff" strokeWidth="1" />
                      <text x={x + 8} y={markerY + 4} fontSize="10" fill="#172033">
                        {String(marker.text ?? '')}
                      </text>
                    </g>
                  );
                })}
              </g>
            );
          })}
          {hover ? (
            <g>
              <line x1={hoverX} x2={hoverX} y1={topPad} y2={volumeTop + volumeHeight} stroke="#94a3b8" strokeDasharray="4 4" />
              <line x1={leftPad} x2={width - rightPad} y1={clamp(hoverY, topPad, topPad + priceHeight)} y2={clamp(hoverY, topPad, topPad + priceHeight)} stroke="#94a3b8" strokeDasharray="4 4" />
              <g transform={`translate(${clamp(hoverX - 56, 0, width - 112)}, ${height - 40})`}>
                <rect width="112" height="22" rx="4" fill="#ffffff" stroke="#cbd8e6" />
                <text x="56" y="15" textAnchor="middle" fontSize="11" fill="#172033" fontWeight="800">{formatAxisTime(hoverBar?.timestamp)}</text>
              </g>
              {hoverBar ? (
                <g>
                  <rect x="8" y="8" width="382" height="25" rx="5" fill="rgba(255,255,255,0.94)" stroke="#e2e8f0" />
                  <text x="18" y="25" fontSize="11" fill="#52657a">O</text>
                  <text x="32" y="25" fontSize="11" fill={hoverColor} fontWeight="800">{numberFmt.format(asNumber(hoverBar.open))}</text>
                  <text x="88" y="25" fontSize="11" fill="#52657a">H</text>
                  <text x="102" y="25" fontSize="11" fill={hoverColor} fontWeight="800">{numberFmt.format(asNumber(hoverBar.high))}</text>
                  <text x="158" y="25" fontSize="11" fill="#52657a">L</text>
                  <text x="172" y="25" fontSize="11" fill={hoverColor} fontWeight="800">{numberFmt.format(asNumber(hoverBar.low))}</text>
                  <text x="228" y="25" fontSize="11" fill="#52657a">C</text>
                  <text x="242" y="25" fontSize="11" fill={hoverColor} fontWeight="800">{numberFmt.format(asNumber(hoverBar.close))}</text>
                  <text x="298" y="25" fontSize="11" fill="#52657a">Vol</text>
                  <text x="324" y="25" fontSize="11" fill={hoverColor} fontWeight="800">{formatCompactNumber(hoverBar.volume ?? 0)}</text>
                </g>
              ) : null}
            </g>
          ) : null}
        </svg>
        </div>
      </div>
    </div>
  );
}

function Metric({ label, value, tone }: { label: string; value: string; tone?: 'positive' | 'negative' }) {
  return (
    <div className={styles.metric}>
      <div className={styles.metricLabel}>{label}</div>
      <div className={clsx(styles.metricValue, tone === 'positive' && styles.positive, tone === 'negative' && styles.negative)}>{value}</div>
    </div>
  );
}

function EvaluationList({ title, items }: { title: string; items?: string[] }) {
  const visibleItems = Array.isArray(items) ? items.filter(Boolean) : [];
  return (
    <div>
      <div className={styles.aiEvalSectionTitle}>{title}</div>
      {visibleItems.length ? (
        <ul className={styles.aiEvalList}>
          {visibleItems.map((item) => <li key={item}>{item}</li>)}
        </ul>
      ) : (
        <div className={styles.empty}>No items.</div>
      )}
    </div>
  );
}

const MemoLineChart = memo(LineChart);
const MemoCandleChart = memo(CandleChart);

function runStatusClass(status: StudioBacktestRunSummary['status']) {
  if (status === 'failed' || status === 'cancelled') return styles.statusFailed;
  if (status === 'running' || status === 'queued') return styles.statusRunning;
  return undefined;
}

function isCompletedBacktestStatus(status?: StudioBacktestRunSummary['status'] | null) {
  return status === 'completed' || status === 'passed';
}

export default function StudioBacktestsPage({
  embedded = false,
  initialWorkflowId = null,
  initialRunId = null,
  autoOpenCreateKey = 0,
  onAutoOpenCreateHandled,
  onOpenWorkflow,
  onOpenSimulation,
  onApplyAiAssessmentPatch,
  studioCloudConfig,
  onCreditAction
}: StudioBacktestsPageProps) {
  const [searchParams] = useSearchParams();
  const lastAutoOpenCreateKey = useRef(0);
  const suppressWorkflowDefaultsRef = useRef(false);
  const loadedAiEvaluationRunRef = useRef<string | null>(null);
  const loadedMonteCarloRunRef = useRef<string | null>(null);
  const loadedBatchMonteCarloBatchRef = useRef<string | null>(null);
  const autoBatchMonteCarloBatchRef = useRef<string | null>(null);
  const initialDates = useMemo(() => defaultDateRange(), []);
  const [runs, setRuns] = useState<StudioBacktestRunSummary[]>([]);
  const [runsPage, setRunsPage] = useState(1);
  const [runsTotal, setRunsTotal] = useState(0);
  const [runsLoading, setRunsLoading] = useState(false);
  const [runsLoadingMore, setRunsLoadingMore] = useState(false);
  const [workflows, setWorkflows] = useState<StudioWorkflowSummary[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [report, setReport] = useState<StudioBacktestReportSummary | null>(null);
  const [curves, setCurves] = useState<StudioBacktestReport['curves'] | null>(null);
  const [chart, setChart] = useState<StudioBacktestReport['chart'] | null>(null);
  const [detailTrades, setDetailTrades] = useState<StudioBacktestTradeRecord[]>([]);
  const [tradeTotal, setTradeTotal] = useState(0);
  const [loadedTradePage, setLoadedTradePage] = useState<string | null>(null);
  const [selectedLogs, setSelectedLogs] = useState<StudioBacktestLogEntry[]>([]);
  const [aiEvaluation, setAiEvaluation] = useState<StudioBacktestAiEvaluation | null>(null);
  const [aiAssessmentPatch, setAiAssessmentPatch] = useState<StudioBacktestAiEvaluationPatch | null>(null);
  const [applyingAiAssessmentPatch, setApplyingAiAssessmentPatch] = useState(false);
  const [aiEvaluationLoading, setAiEvaluationLoading] = useState(false);
  const [manualAiEvaluationOpen, setManualAiEvaluationOpen] = useState(false);
  const [manualAiEvaluationText, setManualAiEvaluationText] = useState(MANUAL_AI_EVALUATION_TEMPLATE);
  const [manualAiEvaluationSaving, setManualAiEvaluationSaving] = useState(false);
  const [manualAiEvaluationError, setManualAiEvaluationError] = useState<string | null>(null);
  const [mcAnalyses, setMcAnalyses] = useState<StudioMonteCarloAnalysisSummary[]>([]);
  const [mcReport, setMcReport] = useState<Record<string, unknown> | null>(null);
  const [mcLoading, setMcLoading] = useState(false);
  const [mcSubmitting, setMcSubmitting] = useState(false);
  const [batchMcAnalyses, setBatchMcAnalyses] = useState<StudioMonteCarloAnalysisSummary[]>([]);
  const [batchMcReport, setBatchMcReport] = useState<Record<string, unknown> | null>(null);
  const [batchMcLoading, setBatchMcLoading] = useState(false);
  const [batchMcSubmitting, setBatchMcSubmitting] = useState(false);
  const [compare, setCompare] = useState<StudioBacktestCompareEntry[] | null>(null);
  const [compareExpanded, setCompareExpanded] = useState(false);
  const [backtestDetailExpanded, setBacktestDetailExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [curvesLoading, setCurvesLoading] = useState(false);
  const [chartLoading, setChartLoading] = useState(false);
  const [tradesLoading, setTradesLoading] = useState(false);
  const [logsLoading, setLogsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [workflowFilter, setWorkflowFilter] = useState(initialWorkflowId ?? '');
  const [statusFilter, setStatusFilter] = useState('');
  const [symbolFilter, setSymbolFilter] = useState('');
  const [workflowVersions, setWorkflowVersions] = useState<StudioWorkflowVersionSummary[]>([]);
  const [sortField, setSortField] = useState<SortField>('index');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc');
  const [compareSort, setCompareSort] = useState<{ key: CompareSortKey; direction: SortDirection } | null>(null);
  const [chartOffset, setChartOffset] = useState(0);
  const [loadedChartWindow, setLoadedChartWindow] = useState<string | null>(null);
  const [tradePage, setTradePage] = useState(1);
  const [focusedTradeTime, setFocusedTradeTime] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [openingSimulation, setOpeningSimulation] = useState(false);
  const runListRef = useRef<HTMLUListElement | null>(null);
  const selectedRunIdRef = useRef<string | null>(null);
  const backtestStreamRef = useRef<{ runId: string; source: EventSource } | null>(null);
  const createBacktestModalDismiss = useTopModalDismiss(modalOpen, () => setModalOpen(false));
  const manualAiEvaluationDismiss = useTopModalDismiss(manualAiEvaluationOpen, () => setManualAiEvaluationOpen(false));
  const createBacktestGuide = useOnceGuidance('backtest-create-v1', modalOpen);
  const closeBacktestStream = useCallback((runId?: string) => {
    const current = backtestStreamRef.current;
    if (!current || (runId && current.runId !== runId)) {
      return;
    }
    current.source.close();
    backtestStreamRef.current = null;
  }, []);
  const upsertMonteCarloAnalysis = useCallback((analysis: StudioMonteCarloAnalysisSummary) => {
    setMcAnalyses((current) => [analysis, ...current.filter((item) => item.analysisId !== analysis.analysisId)]);
  }, []);
  const upsertBatchMonteCarloAnalysis = useCallback((analysis: StudioMonteCarloAnalysisSummary) => {
    setBatchMcAnalyses((current) => [analysis, ...current.filter((item) => item.analysisId !== analysis.analysisId)]);
  }, []);
  const [form, setForm] = useState<BacktestFormState>({
    workflowId: initialWorkflowId ?? searchParams.get('workflowId') ?? '',
    workflowVersion: '',
    symbols: 'MNQ',
    timeframe: '1m',
    timeframes: ['1m'],
    startTime: initialDates.start,
    endTime: initialDates.end,
    initialCash: '100000',
    defaultQuantity: '1',
    commissionModel: 'IBKR_DEFAULT',
    offsetPrice: '40',
    profitLossRatio: '2',
    atrPeriod: '14',
    atrMultiplier: '2',
    activateAtRR: '1',
    maxHoldingMinutes: '0',
    selectedExitTypes: ['spec']
  });
  const [batchPreview, setBatchPreview] = useState<Array<Record<string, unknown>>>([]);
  const [equitySectionRef, equityVisible] = useLazyVisible<HTMLDivElement>(Boolean(report), selectedRunId);
  const [chartSectionRef, chartVisible] = useLazyVisible<HTMLDivElement>(Boolean(report), selectedRunId);
  const [tradesSectionRef, tradesVisible] = useLazyVisible<HTMLDivElement>(Boolean(report), selectedRunId);
  const [logsSectionRef, logsVisible] = useLazyVisible<HTMLDivElement>(Boolean(report), selectedRunId);
  const chartLoadKey = `${chartOffset}`;
  const tradeLoadKey = `${tradePage}:${sortField}:${sortDir}`;

  useEffect(() => {
    if (!backtestDetailExpanded) return undefined;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setBacktestDetailExpanded(false);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [backtestDetailExpanded]);

  useEffect(() => {
    selectedRunIdRef.current = selectedRunId;
  }, [selectedRunId]);

  const loadRuns = useCallback(async (page = 1, append = false) => {
    if (append) {
      setRunsLoadingMore(true);
    } else {
      setRunsLoading(true);
    }
    try {
      const response = await fetchBacktestRuns({
        workflowId: workflowFilter || undefined,
        status: statusFilter ? statusFilter as StudioBacktestRunSummary['status'] : undefined,
        symbol: symbolFilter.trim() || undefined,
        page,
        pageSize: BACKTEST_RUN_PAGE_SIZE
      });
      const selectedBeforeLoad = selectedRunIdRef.current;
      setRuns((current) => {
        if (append) {
          return [...current, ...response.items];
        }
        if (!selectedBeforeLoad || response.items.some((item) => item.runId === selectedBeforeLoad)) {
          return response.items;
        }
        const selected = current.find((item) => item.runId === selectedBeforeLoad);
        return selected ? [selected, ...response.items] : response.items;
      });
      setRunsPage(response.page ?? page);
      setRunsTotal(response.total);
      if (!append) {
        setSelectedRunId((current) => {
          if (initialRunId && response.items.some((item) => item.runId === initialRunId)) {
            return initialRunId;
          }
          if (current) {
            return current;
          }
          return response.items[0]?.runId ?? null;
        });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (append) {
        setRunsLoadingMore(false);
      } else {
        setRunsLoading(false);
      }
    }
  }, [initialRunId, statusFilter, symbolFilter, workflowFilter]);

  useEffect(() => {
    void fetchWorkflows().then((response) => setWorkflows(response.items)).catch((err: unknown) => {
      setError(err instanceof Error ? err.message : String(err));
    });
  }, []);

  useEffect(() => {
    void loadRuns();
  }, [loadRuns]);

  useEffect(() => {
    const workflowId = searchParams.get('workflowId');
    if (workflowId) {
      setForm((current) => ({ ...current, workflowId }));
    }
  }, [searchParams]);

  useEffect(() => {
    setWorkflowFilter(initialWorkflowId ?? '');
    if (initialWorkflowId) {
      setForm((current) => ({ ...current, workflowId: initialWorkflowId }));
    }
  }, [initialWorkflowId]);

  useEffect(() => {
    if (initialRunId && runs.some((item) => item.runId === initialRunId)) {
      setSelectedRunId(initialRunId);
    }
  }, [initialRunId, runs]);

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

  const openCreateModal = useCallback(() => {
    const dates = defaultDateRange();
    setBatchPreview([]);
    setForm((current) => ({
      ...current,
      startTime: dates.start,
      endTime: dates.end
    }));
    setModalOpen(true);
  }, []);

  useEffect(() => {
    if (autoOpenCreateKey > lastAutoOpenCreateKey.current) {
      lastAutoOpenCreateKey.current = autoOpenCreateKey;
      openCreateModal();
      onAutoOpenCreateHandled?.(autoOpenCreateKey);
    } else {
      lastAutoOpenCreateKey.current = autoOpenCreateKey;
    }
  }, [autoOpenCreateKey, onAutoOpenCreateHandled, openCreateModal]);

  const applyWorkflowDefaults = useCallback(async (workflowId: string) => {
    if (!workflowId) return;
    try {
      const detail = await fetchWorkflowDetail(workflowId);
      const timeframe =
        detail.workflow.executionProfile?.timeframe ||
        detail.workflow.universeSpec?.primaryTimeframe ||
        '1m';
      const timeframes = workflowTimeframes(detail.workflow);
      const symbols =
        detail.workflow.universeSpec?.symbols?.length
          ? detail.workflow.universeSpec.symbols.join(',')
          : detail.workflow.executionProfile?.symbol || 'MNQ';
      const workflowVersion = detail.versionNumber == null ? '' : String(detail.versionNumber);
      setForm((current) => ({ ...current, workflowId, workflowVersion, timeframe, timeframes: timeframes.length ? timeframes : [timeframe], symbols }));
      void loadWorkflowVersions(workflowId, workflowVersion);
    } catch {
      const workflow = workflows.find((item) => item.workflowId === workflowId);
      const timeframe = workflowTimeframe(workflow);
      setForm((current) => ({ ...current, workflowId, timeframe, timeframes: [timeframe], symbols: current.symbols || 'MNQ' }));
      void loadWorkflowVersions(workflowId, undefined);
    }
  }, [loadWorkflowVersions, workflows]);

  useEffect(() => {
    if (form.workflowId) {
      if (suppressWorkflowDefaultsRef.current) {
        suppressWorkflowDefaultsRef.current = false;
        return;
      }
      void applyWorkflowDefaults(form.workflowId);
    }
  }, [applyWorkflowDefaults, form.workflowId]);

  useEffect(() => {
    setBatchPreview([]);
  }, [
    form.workflowId,
    form.workflowVersion,
    form.symbols,
    form.timeframe,
    form.timeframes,
    form.startTime,
    form.endTime,
    form.initialCash,
    form.defaultQuantity,
    form.commissionModel,
    form.offsetPrice,
    form.profitLossRatio,
    form.atrPeriod,
    form.atrMultiplier,
    form.activateAtRR,
    form.maxHoldingMinutes,
    form.selectedExitTypes
  ]);

  const selectedRunStreamStatus = useMemo(
    () => runs.find((item) => item.runId === selectedRunId)?.status,
    [runs, selectedRunId]
  );

  useEffect(() => {
    if (!selectedRunId) {
      closeBacktestStream();
      return undefined;
    }
    if (selectedRunStreamStatus === 'running' || selectedRunStreamStatus === 'queued') {
      const currentStream = backtestStreamRef.current;
      if (currentStream?.runId === selectedRunId && currentStream.source.readyState !== EventSource.CLOSED) {
        return undefined;
      }
      closeBacktestStream();
      setReport(null);
      setCurves(null);
      setChart(null);
      setChartOffset(0);
      setLoadedChartWindow(null);
      setDetailTrades([]);
      setTradeTotal(0);
      setLoadedTradePage(null);
      setSelectedLogs([]);
      setAiEvaluation(null);
      setMcAnalyses([]);
      setMcReport(null);
      const source = new EventSource(buildBacktestStreamUrl(selectedRunId));
      backtestStreamRef.current = { runId: selectedRunId, source };
      const applyPayload = (payload: BacktestStreamPayload) => {
        if (payload.run) {
          setRuns((current) => current.map((item) => (item.runId === payload.run?.runId ? payload.run : item)));
        }
        const logs = payload.recentLogs ?? payload.messages ?? [];
        if (logs.length) {
          setSelectedLogs(logs);
        }
      };
      source.addEventListener('progress', (event) => {
        applyPayload(JSON.parse((event as MessageEvent).data) as BacktestStreamPayload);
      });
      source.addEventListener('done', (event) => {
        const payload = JSON.parse((event as MessageEvent).data) as BacktestStreamPayload;
        applyPayload(payload);
        closeBacktestStream(selectedRunId);
        setReport(null);
      });
      source.onerror = () => closeBacktestStream(selectedRunId);
      return () => {
        if (backtestStreamRef.current?.source === source) {
          closeBacktestStream(selectedRunId);
        }
      };
    }
    closeBacktestStream();
    return undefined;
  }, [closeBacktestStream, selectedRunId, selectedRunStreamStatus]);

  useEffect(() => {
    if (!selectedRunId) {
      setReport(null);
      setCurves(null);
      setChart(null);
      setChartOffset(0);
      setLoadedChartWindow(null);
      setDetailTrades([]);
      setTradeTotal(0);
      setLoadedTradePage(null);
      setSelectedLogs([]);
      setAiEvaluation(null);
      setMcAnalyses([]);
      setMcReport(null);
      return;
    }
    const selected = runs.find((item) => item.runId === selectedRunId);
    if (selected?.status === 'running' || selected?.status === 'queued') {
      setReport(null);
      setCurves(null);
      setChart(null);
      setChartOffset(0);
      setLoadedChartWindow(null);
      setDetailTrades([]);
      setTradeTotal(0);
      setLoadedTradePage(null);
      setAiEvaluation(null);
      setMcAnalyses([]);
      setMcReport(null);
      setLoading(false);
      setCompare(null);
      return;
    }
    setLoading(true);
    setCompare(null);
    setCurves(null);
    setChart(null);
    setChartOffset(0);
    setLoadedChartWindow(null);
    setDetailTrades([]);
    setTradeTotal(0);
    setLoadedTradePage(null);
    setSelectedLogs([]);
    setAiEvaluation(null);
    setMcAnalyses([]);
    setMcReport(null);
    if (selected?.status === 'failed' || selected?.status === 'cancelled' || selected?.reportAvailable === false) {
      setReport(null);
      setLoading(false);
      return;
    }
    fetchBacktestReportSummary(selectedRunId)
      .then(setReport)
      .catch(() => setReport(null))
      .finally(() => setLoading(false));
  }, [runs, selectedRunId]);

  useEffect(() => {
    if (!selectedRunId) {
      setMcAnalyses([]);
      setMcReport(null);
      setBatchMcAnalyses([]);
      setBatchMcReport(null);
      loadedMonteCarloRunRef.current = null;
      loadedBatchMonteCarloBatchRef.current = null;
      return;
    }
    const selected = runs.find((item) => item.runId === selectedRunId);
    if (!isCompletedBacktestStatus(selected?.status)) {
      setMcAnalyses([]);
      setMcReport(null);
      setBatchMcAnalyses([]);
      setBatchMcReport(null);
      loadedMonteCarloRunRef.current = null;
      loadedBatchMonteCarloBatchRef.current = null;
      return;
    }
    const loadKey = `${selectedRunId}:${selected.batchId ?? ''}`;
    if (loadedMonteCarloRunRef.current === loadKey) {
      return;
    }
    loadedMonteCarloRunRef.current = loadKey;
    setMcLoading(true);
    fetchMonteCarloAnalyses({ sourceType: 'backtest', sourceRunId: selectedRunId })
      .then(async (response) => {
        setMcAnalyses(response.items);
        const latestCompleted = response.items.find((item) => ['completed', 'blocked'].includes(item.status));
        if (latestCompleted) {
          const reportResponse = await fetchMonteCarloReport(latestCompleted.analysisId);
          setMcReport(reportResponse.report);
        } else {
          setMcReport(null);
        }
      })
      .catch(() => {
        setMcAnalyses([]);
        setMcReport(null);
      })
      .finally(() => setMcLoading(false));
    if (selected.batchId) {
      setBatchMcLoading(true);
      loadedBatchMonteCarloBatchRef.current = null;
      fetchMonteCarloAnalyses({ sourceType: 'backtest_batch', sourceRunId: selected.batchId })
        .then(async (response) => {
          setBatchMcAnalyses(response.items);
          loadedBatchMonteCarloBatchRef.current = selected.batchId ?? null;
          const latestCompleted = response.items.find((item) => ['completed', 'blocked'].includes(item.status));
          if (latestCompleted) {
            const reportResponse = await fetchMonteCarloReport(latestCompleted.analysisId);
            setBatchMcReport(reportResponse.report);
          } else {
            setBatchMcReport(null);
          }
        })
        .catch(() => {
          setBatchMcAnalyses([]);
          setBatchMcReport(null);
          loadedBatchMonteCarloBatchRef.current = null;
        })
        .finally(() => setBatchMcLoading(false));
    } else {
      setBatchMcAnalyses([]);
      setBatchMcReport(null);
      loadedBatchMonteCarloBatchRef.current = null;
    }
  }, [runs, selectedRunId]);

  const latestMonteCarloAnalysisId = mcAnalyses[0]?.analysisId;
  const latestMonteCarloAnalysisStatus = mcAnalyses[0]?.status;
  const latestBatchMonteCarloAnalysisId = batchMcAnalyses[0]?.analysisId;
  const latestBatchMonteCarloAnalysisStatus = batchMcAnalyses[0]?.status;

  useEffect(() => {
    const latest = mcAnalyses[0];
    if (!latest || !['queued', 'running'].includes(latest.status)) {
      return undefined;
    }
    const source = new EventSource(buildMonteCarloStreamUrl(latest.analysisId));
    const applyPayload = (payload: MonteCarloStreamPayload) => {
      if (payload.analysis) {
        upsertMonteCarloAnalysis(payload.analysis);
        if (payload.analysis.status === 'failed' && payload.analysis.error) {
          setError(payload.analysis.error);
        }
      }
      if (payload.report) {
        setMcReport(payload.report);
      }
    };
    source.addEventListener('progress', (event) => {
      applyPayload(JSON.parse((event as MessageEvent).data) as MonteCarloStreamPayload);
    });
    source.addEventListener('done', (event) => {
      const payload = JSON.parse((event as MessageEvent).data) as MonteCarloStreamPayload;
      applyPayload(payload);
      const analysis = payload.analysis;
      if (!payload.report && analysis && ['completed', 'blocked'].includes(analysis.status)) {
        void fetchMonteCarloReport(analysis.analysisId)
          .then((response) => setMcReport(response.report))
          .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
      }
      source.close();
    });
    source.onerror = () => source.close();
    return () => source.close();
  }, [latestMonteCarloAnalysisId, latestMonteCarloAnalysisStatus, upsertMonteCarloAnalysis]);

  useEffect(() => {
    const latest = batchMcAnalyses[0];
    if (!latest || !['queued', 'running'].includes(latest.status)) {
      return undefined;
    }
    const source = new EventSource(buildMonteCarloStreamUrl(latest.analysisId));
    const applyPayload = (payload: MonteCarloStreamPayload) => {
      if (payload.analysis) {
        upsertBatchMonteCarloAnalysis(payload.analysis);
        if (payload.analysis.status === 'failed' && payload.analysis.error) {
          setError(payload.analysis.error);
        }
      }
      if (payload.report) {
        setBatchMcReport(payload.report);
      }
    };
    source.addEventListener('progress', (event) => {
      applyPayload(JSON.parse((event as MessageEvent).data) as MonteCarloStreamPayload);
    });
    source.addEventListener('done', (event) => {
      const payload = JSON.parse((event as MessageEvent).data) as MonteCarloStreamPayload;
      applyPayload(payload);
      const analysis = payload.analysis;
      if (!payload.report && analysis && ['completed', 'blocked'].includes(analysis.status)) {
        void fetchMonteCarloReport(analysis.analysisId)
          .then((response) => setBatchMcReport(response.report))
          .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
      }
      source.close();
    });
    source.onerror = () => source.close();
    return () => source.close();
  }, [latestBatchMonteCarloAnalysisId, latestBatchMonteCarloAnalysisStatus, upsertBatchMonteCarloAnalysis]);

  useEffect(() => {
    if (!selectedRunId) {
      setAiEvaluation(null);
      loadedAiEvaluationRunRef.current = null;
      return;
    }
    const selected = runs.find((item) => item.runId === selectedRunId);
    if (!isCompletedBacktestStatus(selected?.status)) {
      setAiEvaluation(null);
      loadedAiEvaluationRunRef.current = null;
      return;
    }
    if (loadedAiEvaluationRunRef.current === selectedRunId) {
      return;
    }
    loadedAiEvaluationRunRef.current = selectedRunId;
    setAiEvaluationLoading(true);
    fetchBacktestAiEvaluation(selectedRunId)
      .then((response) => setAiEvaluation(response.evaluation))
      .catch(() => setAiEvaluation(null))
      .finally(() => setAiEvaluationLoading(false));
  }, [runs, selectedRunId]);

  useEffect(() => {
    if (!selectedRunId || !equityVisible || curves || curvesLoading) return;
    setCurvesLoading(true);
    fetchBacktestCurves(selectedRunId)
      .then((response) => setCurves(response.curves))
      .catch(() => setCurves({}))
      .finally(() => setCurvesLoading(false));
  }, [curves, curvesLoading, equityVisible, selectedRunId]);

  useEffect(() => {
    if (!selectedRunId || !chartVisible || chartLoading || loadedChartWindow === chartLoadKey) return;
    setChartLoading(true);
    fetchBacktestChart(selectedRunId, { offset: chartOffset, limit: BACKTEST_CHART_PAGE_SIZE })
      .then((response) => {
        setChart(response.chart);
        setLoadedChartWindow(chartLoadKey);
      })
      .catch(() => {
        setChart({});
        setLoadedChartWindow(chartLoadKey);
      })
      .finally(() => setChartLoading(false));
  }, [chartLoadKey, chartLoading, chartOffset, chartVisible, loadedChartWindow, selectedRunId]);

  useEffect(() => {
    if (!selectedRunId || !tradesVisible || tradesLoading || loadedTradePage === tradeLoadKey) return;
    setTradesLoading(true);
    fetchBacktestTrades(selectedRunId, { offset: (tradePage - 1) * 12, limit: 12, sortBy: sortField, sortOrder: sortDir })
      .then((response) => {
        setDetailTrades(response.items);
        setTradeTotal(response.total);
        setLoadedTradePage(tradeLoadKey);
      })
      .catch(() => {
        setDetailTrades([]);
        setTradeTotal(0);
      })
      .finally(() => setTradesLoading(false));
  }, [loadedTradePage, selectedRunId, sortDir, sortField, tradeLoadKey, tradePage, tradesLoading, tradesVisible]);

  useEffect(() => {
    if (!selectedRunId || !logsVisible || selectedLogs.length || logsLoading) return;
    setLogsLoading(true);
    fetchBacktestLogs(selectedRunId)
      .then((response) => setSelectedLogs(response.items))
      .catch(() => setSelectedLogs([]))
      .finally(() => setLogsLoading(false));
  }, [logsLoading, logsVisible, selectedLogs.length, selectedRunId]);

  const groupedRuns = useMemo(() => {
    const groups = new Map<string, StudioBacktestRunSummary[]>();
    runs.forEach((run) => {
      const key = run.strategyName || run.workflowId;
      groups.set(key, [...(groups.get(key) ?? []), run]);
    });
    return Array.from(groups.entries());
  }, [runs]);
  const allVisibleSelected = runs.length > 0 && runs.every((run) => selectedIds.has(run.runId));
  const selectedRuns = useMemo(
    () => runs.filter((run) => selectedIds.has(run.runId)),
    [runs, selectedIds]
  );
  const compareEligible = selectedRuns.length > 0 && selectedRuns.every((run) => isCompletedBacktestStatus(run.status));

  const selectedRun = runs.find((item) => item.runId === selectedRunId) ?? null;
  const selectedRunRange = selectedRun ? formatRange(selectedRun.startTime, selectedRun.endTime) : null;
  const selectedRunVersionLabel = workflowVersionCell(selectedRun?.workflowVersion);
  const selectedRunTitle = selectedRun
    ? `${selectedRun.strategyName}${workflowVersionSuffix(selectedRun.workflowVersion)}`
    : 'Backtest';
  const reportWorkflow = report ? asRecord(report.workflow) : null;
  const reportWorkflowVersion = reportWorkflow ? workflowVersionLabel(reportWorkflow, selectedRun?.workflowVersion) : null;
  const reportWorkflowId = String(reportWorkflow?.workflowId ?? selectedRun?.workflowId ?? '');
  const reportTitle = `${String(reportWorkflow?.name ?? selectedRun?.strategyName ?? 'Backtest')}${reportWorkflowVersion ? ` - ${reportWorkflowVersion}` : ''}`;
  const createBatchMonteCarlo = useCallback(async (batchId: string) => {
    const response = await createMonteCarloAnalysis({
      sourceType: 'backtest_batch',
      sourceRunId: batchId,
      profile: 'overfit_analysis',
      seed: 20260613,
      iterationCount: 1000,
      methods: ['parameter_plateau', 'rolling_window', 'combined_verdict']
    });
    upsertBatchMonteCarloAnalysis(response.analysis);
    setBatchMcReport(null);
    if (response.analysis.status === 'failed' && response.analysis.error) {
      setError(response.analysis.error);
    }
  }, [upsertBatchMonteCarloAnalysis]);

  useEffect(() => {
    const batchId = selectedRun?.batchId ?? null;
    if (!selectedRunId || !batchId || !isCompletedBacktestStatus(selectedRun?.status)) return;
    if (batchMcLoading || batchMcSubmitting || batchMcAnalyses.length > 0) return;
    if (loadedBatchMonteCarloBatchRef.current !== batchId) return;
    if (autoBatchMonteCarloBatchRef.current === batchId) return;
    autoBatchMonteCarloBatchRef.current = batchId;
    setBatchMcSubmitting(true);
    void createBatchMonteCarlo(batchId)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
      .finally(() => setBatchMcSubmitting(false));
  }, [
    batchMcAnalyses.length,
    batchMcLoading,
    batchMcSubmitting,
    createBatchMonteCarlo,
    selectedRun?.batchId,
    selectedRun?.status,
    selectedRunId
  ]);

  useEffect(() => {
    if (compare) return;
    setCompareExpanded(false);
  }, [compare]);
  useEffect(() => {
    if (!compareExpanded) return undefined;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setCompareExpanded(false);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [compareExpanded]);
  const derivedReportMetrics = useMemo(
    () => (report ? deriveReportMetrics(report, curves) : null),
    [curves, report]
  );
  const trades = detailTrades;
  const pageTrades = useMemo(
    () => trades.map((trade, index) => ({ trade, index })),
    [trades]
  );
  const chartWindowOffset = asNumber(chart?.offset, chartOffset);
  const chartBarsCount = chart?.bars?.length ?? 0;
  const chartTotal = asNumber(chart?.total, 0);
  const canLoadEarlierChart = chartWindowOffset > 0;
  const canLoadLaterChart = chartTotal <= 0 || chartWindowOffset + chartBarsCount < chartTotal;
  const pageCount = Math.max(1, Math.ceil((tradeTotal || pageTrades.length) / 12));
  const sortedCompare = useMemo(() => {
    if (!compareSort || !compare) return compare;
    const direction = compareSort.direction === 'asc' ? 1 : -1;
    return compare
      .map((item, index) => ({ item, index }))
      .sort((left, right) => {
        const leftValue = compareSortValue(left.item, compareSort.key);
        const rightValue = compareSortValue(right.item, compareSort.key);
        if (typeof leftValue === 'number' && typeof rightValue === 'number') {
          const numericDiff = leftValue - rightValue;
          return numericDiff === 0 ? left.index - right.index : numericDiff * direction;
        }
        const textDiff = String(leftValue).localeCompare(String(rightValue), undefined, { numeric: true, sensitivity: 'base' });
        return textDiff === 0 ? left.index - right.index : textDiff * direction;
      })
      .map(({ item }) => item);
  }, [compare, compareSort]);
  const compareExtremes = useMemo(() => {
    if (!compare?.length) return new Map<CompareNumericKey, { min: number; max: number }>();
    const extremes = new Map<CompareNumericKey, { min: number; max: number }>();
    COMPARE_NUMERIC_KEYS.forEach((key) => {
      const values = compare.map((item) => compareNumericValue(item, key)).filter((value) => Number.isFinite(value));
      if (values.length < 2) return;
      const min = Math.min(...values);
      const max = Math.max(...values);
      if (min !== max) {
        extremes.set(key, { min, max });
      }
    });
    return extremes;
  }, [compare]);

  const toggleSort = (field: SortField) => {
    setTradePage(1);
    setLoadedTradePage(null);
    if (sortField === field) {
      setSortDir((current) => (current === 'asc' ? 'desc' : 'asc'));
    } else {
      setSortField(field);
      setSortDir('asc');
    }
  };

  const tradeSortLabel = (field: SortField) => (sortField === field ? (sortDir === 'asc' ? ' ↑' : ' ↓') : '');

  const toggleCompareSort = (key: CompareSortKey) => {
    setCompareSort((current) => {
      if (!current || current.key !== key) return { key, direction: 'desc' };
      if (current.direction === 'desc') return { key, direction: 'asc' };
      return null;
    });
  };

  const compareValueClass = (item: StudioBacktestCompareEntry, key: CompareNumericKey) => {
    const extremes = compareExtremes.get(key);
    if (!extremes) return undefined;
    const direction = COMPARE_BETTER_DIRECTION[key] ?? 'higher';
    if (direction === 'neutral') return undefined;
    const value = compareNumericValue(item, key);
    if (direction === 'higher') {
      if (value === extremes.max) return styles.positive;
      if (value === extremes.min) return styles.negative;
      return undefined;
    }
    if (value === extremes.min) return styles.positive;
    if (value === extremes.max) return styles.negative;
    return undefined;
  };

  const selectRun = (runId: string) => {
    if (selectedRunIdRef.current === runId) {
      return;
    }
    setSelectedRunId(runId);
    setTradePage(1);
    setLoadedTradePage(null);
    setFocusedTradeTime(null);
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

  const buildCurrentBatchItems = useCallback(() => {
    const symbols = form.symbols.split(',').map((item) => item.trim()).filter(Boolean);
    const { startTime, endTime } = backtestWindowFromDates(form.startTime, form.endTime);
    return form.selectedExitTypes.map((exitType, index) => ({
      candidateId: `cand_${String(index + 1).padStart(4, '0')}`,
      workflowId: form.workflowId,
      workflowVersion: form.workflowVersion ? Number(form.workflowVersion) : undefined,
      symbols,
      timeframe: form.timeframe,
      timeframes: form.timeframes,
      startTime,
      endTime,
      exitEngine: {
        ...buildExitEnginePayload(exitType, form, form.workflowId, form.timeframe)
      },
      parameters: { workflowVariables: {} },
      dataSource: { type: 'studio_cache', rootPath: 'data/market-data', requireCompleteCoverage: true },
      execution: { initialCash: Number(form.initialCash), defaultQuantity: Number(form.defaultQuantity || 1), commissionModel: form.commissionModel, flattenAtEnd: true },
      risk: { enabled: false }
    }));
  }, [form]);

  const submitRun = async () => {
    onCreditAction?.();
    setError(null);
    const exitTypes = form.selectedExitTypes;
    if (!exitTypes.length) {
      setError('Select at least one EE rule.');
      return;
    }
    if (exitTypes.length > 1) {
      await createBacktestBatch({ workflowId: form.workflowId, items: buildCurrentBatchItems(), startImmediately: true });
      setModalOpen(false);
      setBatchPreview([]);
      await loadRuns();
      return;
    }
    const exitType = exitTypes[0];
    const payload = {
      workflowId: form.workflowId,
      workflowVersion: form.workflowVersion ? Number(form.workflowVersion) : undefined,
      name: workflows.find((item) => item.workflowId === form.workflowId)?.name,
      symbols: form.symbols.split(',').map((item) => item.trim()).filter(Boolean),
      timeframe: form.timeframe,
      timeframes: form.timeframes,
      ...backtestWindowFromDates(form.startTime, form.endTime),
      dataSource: { type: 'studio_cache', rootPath: 'data/market-data', requireCompleteCoverage: true },
      execution: { initialCash: Number(form.initialCash), defaultQuantity: Number(form.defaultQuantity || 1), commissionModel: form.commissionModel, flattenAtEnd: true },
      risk: { enabled: false },
      exitEngine: buildExitEnginePayload(exitType, form, form.workflowId, form.timeframe)
    };
    const response = await createBacktestRun(payload);
    setModalOpen(false);
    await loadRuns();
    selectRun(response.run.runId);
  };

  const previewBatch = async () => {
    const items = buildCurrentBatchItems();
    setBatchPreview(items.map(({ dataSource: _dataSource, execution: _execution, risk: _risk, ...candidate }) => candidate));
  };

  const backtestAgain = async () => {
    let request = asRecord(report?.request);
    if (!Object.keys(request).length && selectedRunId) {
      try {
        const latestRun = await fetchBacktestRun(selectedRunId);
        request = asRecord(latestRun.request);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return;
      }
    }
    if (!Object.keys(request).length) {
      setError('Current backtest request is not available for prefill.');
      return;
    }
    setError(null);
    suppressWorkflowDefaultsRef.current = true;
    setBatchPreview([]);
    setForm((current) => formFromBacktestRequest(request, current));
    void loadWorkflowVersions(
      String(request.workflowId || ''),
      request.workflowVersion == null ? undefined : String(request.workflowVersion)
    );
    setModalOpen(true);
  };

  const openSimulationFromBacktest = async () => {
    if (!selectedRun?.workflowId || !onOpenSimulation) return;
    setOpeningSimulation(true);
    setError(null);
    try {
      const response = await fetchBacktestRun(selectedRun.runId);
      const request = asRecord(response.request);
      const execution = asRecord(request.execution);
      const symbols = Array.isArray(request.symbols)
        ? request.symbols.map(String).filter(Boolean)
        : selectedRun.symbols;
      const timeframe = String(request.timeframe || selectedRun.timeframe);
      const timeframes = Array.isArray(request.timeframes)
        ? request.timeframes.map(String).filter(Boolean)
        : selectedRun.timeframes?.length ? selectedRun.timeframes : [timeframe];
      onOpenSimulation({
        workflowId: String(request.workflowId || selectedRun.workflowId),
        workflowName: selectedRun.strategyName,
        workflowVersion: request.workflowVersion == null ? selectedRun.workflowVersion : Number(request.workflowVersion),
        symbols,
        timeframe,
        timeframes: timeframes.length ? timeframes : [timeframe],
        startDate: dateInputInZone(request.startTime || selectedRun.startTime),
        endDate: dateInputInZone(request.endTime || selectedRun.endTime),
        initialCash: numberString(execution.initialCash, ''),
        defaultQuantity: numberString(execution.defaultQuantity, ''),
        commissionModel: execution.commissionModel == null ? undefined : String(execution.commissionModel)
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setOpeningSimulation(false);
    }
  };

  const runCompare = async () => {
    if (!selectedRuns.length) return;
    if (!compareEligible) {
      setError('Compare only supports completed backtest runs.');
      return;
    }
    const ids = selectedRuns.map((run) => run.runId);
    const response = await compareBacktests(ids);
    const rawItems = response.items as CompareEntryLike[];
    const compareInputs = await Promise.all(
      ids.map(async (runId) => ({
        runId,
        report: await fetchBacktestReportSummary(runId).catch(() => null),
        curves: await fetchBacktestCurves(runId).then((payload) => payload.curves).catch(() => null)
      }))
    );
    const compareInputByRunId = new Map(compareInputs.map((item) => [item.runId, item]));
    setCompareSort(null);
    setCompare(
      rawItems.map((item) => {
        const input = compareInputByRunId.get(String(item.runId ?? ''));
        return normalizeCompareEntry(item, input?.report, input?.curves);
      })
    );
    setReport(null);
  };

  const runAiEvaluation = async () => {
    onCreditAction?.();
    if (!selectedRunId) return;
    setError(null);
    setAiEvaluationLoading(true);
    try {
      const latestRun = await fetchBacktestRun(selectedRunId);
      setRuns((current) => current.map((item) => (item.runId === latestRun.run.runId ? latestRun.run : item)));
      if (!isCompletedBacktestStatus(latestRun.run.status)) {
        setError('Backtest AI evaluation requires a completed run.');
        return;
      }
      const response = await generateBacktestAiEvaluation(selectedRunId, {
        templateId: 'strategy-backtest-evaluation-default',
        includeTrades: 40,
        includeCurves: true
      });
      setAiEvaluation(response.evaluation);
      setAiAssessmentPatch(null);
      if (!response.ok && response.error) {
        setError(response.error);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setAiEvaluationLoading(false);
    }
  };

  const applyAiAssessmentPatch = async () => {
    if (!selectedRunId || !onApplyAiAssessmentPatch) return;
    setApplyingAiAssessmentPatch(true);
    setError(null);
    try {
      const patch = await fetchBacktestAiEvaluationPatch(selectedRunId);
      setAiAssessmentPatch(patch);
      if (!patch.applicable) {
        setError(patch.reason);
        return;
      }
      await onApplyAiAssessmentPatch(patch);
    } catch (patchError) {
      setError(patchError instanceof Error ? patchError.message : 'Unable to apply the AI assessment patch.');
    } finally {
      setApplyingAiAssessmentPatch(false);
    }
  };

  const openManualAiEvaluation = () => {
    setManualAiEvaluationError(null);
    const existingEvaluation = asRecord(aiEvaluation?.evaluation);
    setManualAiEvaluationText(
      Object.keys(existingEvaluation).length
        ? JSON.stringify(existingEvaluation, null, 2)
        : MANUAL_AI_EVALUATION_TEMPLATE
    );
    setManualAiEvaluationOpen(true);
  };

  const saveManualAiEvaluation = async () => {
    if (!selectedRunId) return;
    setManualAiEvaluationError(null);
    setManualAiEvaluationSaving(true);
    try {
      const parsed = JSON.parse(manualAiEvaluationText || '{}') as unknown;
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('Manual AI evaluation must be a JSON object.');
      }
      const response = await saveBacktestAiEvaluation(selectedRunId, {
        templateId: 'manual',
        evaluation: parsed as Record<string, unknown>
      });
      if (!response.ok) {
        throw new Error(response.error || 'Failed to save manual AI evaluation.');
      }
      setAiEvaluation(response.evaluation);
      setError(null);
      setManualAiEvaluationOpen(false);
    } catch (err) {
      setManualAiEvaluationError(err instanceof Error ? err.message : String(err));
    } finally {
      setManualAiEvaluationSaving(false);
    }
  };

  const runMonteCarlo = async () => {
    onCreditAction?.();
    if (!selectedRunId) return;
    setError(null);
    setMcSubmitting(true);
    try {
      const response = await createMonteCarloAnalysis({
        sourceType: 'backtest',
        sourceRunId: selectedRunId,
        profile: 'deployment_readiness',
        seed: 20260613,
        iterationCount: 2000,
        methods: [
          'trade_reshuffle',
          'trade_bootstrap',
          'daily_block_bootstrap',
          'cost_stress',
          'risk_of_ruin',
          'position_sizing',
          'intraday_stop_rules'
        ],
        constraints: {
          maxRuinProbability: 0.01,
          maxP95DrawdownPct: 0.2,
          minTrades: 30
        },
        stress: {
          slippageTicks: [0, 1, 2, 4],
          commissionMultipliers: [1, 1.5, 2],
          fillFailureRates: [0, 0.02, 0.05],
          latencySeconds: [0, 5, 30]
        }
      });
      upsertMonteCarloAnalysis(response.analysis);
      setMcReport(null);
      if (response.analysis.status === 'failed' && response.analysis.error) {
        setError(response.analysis.error);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setMcSubmitting(false);
    }
  };

  const runBatchMonteCarlo = async () => {
    onCreditAction?.();
    if (!selectedRun?.batchId) return;
    setError(null);
    setBatchMcSubmitting(true);
    try {
      autoBatchMonteCarloBatchRef.current = selectedRun.batchId;
      await createBatchMonteCarlo(selectedRun.batchId);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBatchMcSubmitting(false);
    }
  };

  const exportTrades = async () => {
    let exportRows = trades;
    if (selectedRunId && (tradeTotal === 0 || trades.length < tradeTotal)) {
      const first = await fetchBacktestTrades(selectedRunId, { offset: 0, limit: 1000, sortBy: sortField, sortOrder: sortDir });
      exportRows = first.items;
      for (let offset = first.items.length; offset < first.total; offset += 1000) {
        const next = await fetchBacktestTrades(selectedRunId, { offset, limit: 1000, sortBy: sortField, sortOrder: sortDir });
        exportRows = [...exportRows, ...next.items];
      }
      setDetailTrades(first.items.slice(0, 12));
      setTradeTotal(first.total);
      setLoadedTradePage(`1:${sortField}:${sortDir}`);
    }
    const rows = [
      ['Index', 'Side', 'Position', 'Entry Time', 'Entry Price', 'Exit Time', 'Exit Price', 'Holding Time', 'PnL', 'MAE', 'MFE', 'Reason'],
      ...exportRows.map((trade, index) => [
        String(index + 1),
        trade.side,
        String(trade.quantity),
        trade.entryTime,
        String(trade.entryPrice),
        trade.exitTime,
        String(trade.exitPrice),
        formatDuration(trade.holdingSeconds),
        String(trade.pnl),
        String(trade.mae ?? ''),
        String(trade.mfe ?? ''),
        trade.exitReason
      ])
    ];
    const csv = rows.map((row) => row.map((cell) => `"${String(cell).replace(/"/g, '""')}"`).join(',')).join('\n');
    const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `${selectedRunId ?? 'backtest'}_trades.csv`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const deleteSelected = async () => {
    const ids = Array.from(selectedIds);
    if (!ids.length) return;
    const confirmed = window.confirm(`Delete ${ids.length} selected backtest${ids.length > 1 ? 's' : ''}? This cannot be undone.`);
    if (!confirmed) return;
    await deleteBacktestRuns(ids);
    if (selectedRunId && selectedIds.has(selectedRunId)) {
      setSelectedRunId(null);
      setReport(null);
      setSelectedLogs([]);
    }
    setSelectedIds(new Set());
    await loadRuns();
  };

  const handleRunListScroll = () => {
    const element = runListRef.current;
    if (!element || runsLoading || runsLoadingMore || runs.length >= runsTotal) {
      return;
    }
    const remaining = element.scrollHeight - element.scrollTop - element.clientHeight;
    if (remaining < 80) {
      void loadRuns(runsPage + 1, true);
    }
  };

  const focusTrade = (trade: StudioBacktestTradeRecord) => {
    setFocusedTradeTime(trade.entryTime);
  };

  const runCountLabel = runsLoading && !runs.length ? '...' : `(${runs.length}/${runsTotal})`;

  return (
    <div className={clsx(styles.page, embedded && styles.embeddedPage)}>
      <aside className={styles.sidebar}>
        <div className={styles.sidebarHeader}>
          <div className={styles.titleRow}>
            <div>
              <h1 className={styles.title}>Backtests {runCountLabel}</h1>
              <p className={styles.subtitle}>Strategy backtest reports</p>
            </div>
            <button className={styles.primaryButton} type="button" onClick={openCreateModal}>
              New
            </button>
          </div>
          <div className={styles.actionRow}>
            <button className={styles.secondaryButton} type="button" onClick={() => void loadRuns()}>
              Refresh
            </button>
            <button
              className={styles.secondaryButton}
              type="button"
              disabled={!compareEligible}
              title={selectedRuns.length && !compareEligible ? 'Compare only supports completed backtests.' : undefined}
              onClick={() => void runCompare()}
            >
              Compare ({selectedIds.size})
            </button>
            <button className={styles.dangerButton} type="button" disabled={!selectedIds.size} onClick={() => void deleteSelected()}>
              Delete
            </button>
          </div>
        </div>
        <div className={styles.filters}>
          <label className={styles.selectAllRow}>
            <input
              type="checkbox"
              checked={allVisibleSelected}
              disabled={!runs.length}
              onChange={toggleSelectAllVisible}
            />
            <span>Select loaded ({runs.length}/{runsTotal})</span>
          </label>
          <div className={styles.filterRow}>
            <label>Strategy</label>
            <select value={workflowFilter} onChange={(event) => setWorkflowFilter(event.target.value)}>
              <option value="">All</option>
              {workflows.map((workflow) => (
                <option key={workflow.workflowId} value={workflow.workflowId}>
                  {workflow.name}
                </option>
              ))}
            </select>
          </div>
          <div className={styles.filterRow}>
            <label>Status</label>
            <select value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}>
              <option value="">All</option>
              <option value="queued">Queued</option>
              <option value="running">Running</option>
              <option value="completed">Completed</option>
              <option value="passed">Passed</option>
              <option value="failed">Failed</option>
              <option value="cancelled">Cancelled</option>
            </select>
          </div>
          <div className={styles.filterRow}>
            <label>Symbol</label>
            <input value={symbolFilter} onChange={(event) => setSymbolFilter(event.target.value)} placeholder="MNQ" />
          </div>
        </div>
        <ul ref={runListRef} className={styles.runList} onScroll={handleRunListScroll}>
          {runsLoading && !runs.length ? <li className={styles.empty}>Loading backtests...</li> : null}
          {groupedRuns.map(([group, items]) => (
            <li key={group}>
              <div className={styles.groupLabel}>{group}</div>
              {items.map((run) => (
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
                      {workflowVersionSuffix(run.workflowVersion)}
                    </div>
                    <div className={styles.runMeta}>
                      <span className={clsx(styles.statusTag, runStatusClass(run.status))}>{run.status}</span>
                      <span className={styles.tag}>{workflowVersionCell(run.workflowVersion)}</span>
                      <span className={styles.tag}>{run.symbols.join(',')}</span>
                      <span className={styles.tag}>{runTimeframeLabel(run)}</span>
                      <span className={styles.tag}>{run.eeVariantId ?? 'ee'}</span>
                    </div>
                    <div className={styles.runSummary}>
                      <span>{formatTime(run.createdAt)}</span>
                      <span className={asNumber(run.totalPnl) >= 0 ? styles.positive : styles.negative}>{formatMoney(run.totalPnl ?? 0)}</span>
                      <span>WR {pctFmt.format(asNumber(run.winRate))}</span>
                    </div>
                  </div>
                </div>
              ))}
            </li>
          ))}
          {!runsLoading && !groupedRuns.length ? <li className={styles.empty}>No backtests found.</li> : null}
          {runsLoadingMore ? <li className={styles.listStatus}>Loading more...</li> : null}
          {!runsLoading && !runsLoadingMore && runs.length > 0 && runs.length >= runsTotal ? (
            <li className={styles.listStatus}>All backtests loaded.</li>
          ) : null}
        </ul>
      </aside>
      <main className={clsx(styles.main, backtestDetailExpanded && styles.simulationExpandedContent)}>
        {error ? <div className={styles.card}>{error}</div> : null}
        {compare ? (
          <div className={clsx(styles.content, compareExpanded && styles.compareExpandedContent)}>
            <div className={clsx(styles.card, compareExpanded && styles.compareExpandedCard)}>
              <div className={styles.cardHeader}>
                <div className={styles.cardTitle}>Comparison</div>
                <button
                  className={styles.secondaryButton}
                  type="button"
                  aria-label={compareExpanded ? 'Restore comparison panel' : 'Maximize comparison panel'}
                  onClick={() => setCompareExpanded((current) => !current)}
                >
                  {compareExpanded ? '][' : '[ ]'}
                </button>
              </div>
              <div className={clsx(styles.tableWrap, compareExpanded && styles.compareExpandedTableWrap)}>
                <table className={styles.table}>
                  <thead>
                    <tr>
                      {COMPARE_COLUMNS.map((column) => (
                        <th key={column.key}>
                          <button className={styles.sortHeaderButton} type="button" onClick={() => toggleCompareSort(column.key)}>
                            <span>{column.label}</span>
                            <span className={styles.sortIndicator}>
                              {compareSort?.key === column.key ? (compareSort.direction === 'desc' ? '↓' : '↑') : '↕'}
                            </span>
                          </button>
                        </th>
                      ))}
                      <th>MC Status</th>
                      <th>MC Reliability</th>
                      <th>MC PnL %ile</th>
                      <th>MC P95 DD</th>
                      <th>MC Ruin</th>
                      <th>MC Sharpe CI</th>
                      <th>MC Overfit</th>
                    </tr>
                  </thead>
                  <tbody>
                    {sortedCompare?.map((item) => (
                      <tr key={item.runId}>
                        <td>{compact(item.runId)}</td>
                        <td>{item.strategyName}</td>
                        <td>{workflowVersionCell(item.workflowVersion)}</td>
                        <td>{item.symbols.join(',')} {runTimeframeLabel(item)}</td>
                        <td>{item.eeVariantId ?? '-'}</td>
                        <td className={compareValueClass(item, 'annualizedReturn')}>{formatSignedPct(item.annualizedReturn)}</td>
                        <td className={compareValueClass(item, 'calmarRatio')}>{numberFmt.format(item.calmarRatio)}</td>
                        <td className={compareValueClass(item, 'sharpeRatio')}>{numberFmt.format(item.sharpeRatio)}</td>
                        <td className={compareValueClass(item, 'sortinoRatio')}>{numberFmt.format(item.sortinoRatio)}</td>
                        <td className={compareValueClass(item, 'totalPnl')}>{formatMoney(item.totalPnl)}</td>
                        <td className={compareValueClass(item, 'commissionToPnlRatio')}>{pctFmt.format(item.commissionToPnlRatio)}</td>
                        <td className={compareValueClass(item, 'maxDrawdownPct')}>{pctFmt.format(item.maxDrawdownPct)}</td>
                        <td className={compareValueClass(item, 'winRate')}>{pctFmt.format(item.winRate)}</td>
                        <td className={compareValueClass(item, 'profitFactor')}>{numberFmt.format(item.profitFactor)}</td>
                        <td className={compareValueClass(item, 'tradesPerYear')}>{numberFmt.format(item.tradesPerYear)}</td>
                        <td className={compareValueClass(item, 'expectancyPerTrade')}>{formatMoney(item.expectancyPerTrade)}</td>
                        <td className={compareValueClass(item, 'avgHoldingSeconds')}>{formatDuration(item.avgHoldingSeconds)}</td>
                        <td className={compareValueClass(item, 'largestLossPct')}>{formatSignedPct(item.largestLossPct)}</td>
                        <td>{item.mc?.status ?? 'not_run'}</td>
                        <td>{item.mc?.reliabilityScore == null ? '-' : numberFmt.format(item.mc.reliabilityScore)}</td>
                        <td>{item.mc?.originalPnlPercentile == null ? '-' : pctFmt.format(item.mc.originalPnlPercentile)}</td>
                        <td>{item.mc?.p95MaxDrawdownPct == null ? '-' : pctFmt.format(item.mc.p95MaxDrawdownPct)}</td>
                        <td>{item.mc?.currentRuinProbability == null ? '-' : pctFmt.format(item.mc.currentRuinProbability)}</td>
                        <td>{formatMcSharpeCi(item)}</td>
                        <td>{item.mc?.overfitRisk ?? '-'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
            {!compareExpanded ? (
              <div className={styles.card}>
              <div className={styles.cardTitle}>Normalized Equity</div>
              <div className={styles.empty}>Select a single report to inspect K-line markers and trades.</div>
              </div>
            ) : null}
          </div>
        ) : report ? (
          <div className={styles.content}>
            <div className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <div className={styles.cardTitle}>
                    {onOpenWorkflow && reportWorkflowId ? (
                      <button
                        type="button"
                        className={styles.titleLinkButton}
                        onClick={() => onOpenWorkflow(reportWorkflowId)}
                      >
                        {reportTitle}
                      </button>
                    ) : reportTitle}
                  </div>
                  <div className={styles.runMeta}>
                    <span className={styles.tag}>{String(report.universe.symbols ?? '')}</span>
                    <span className={styles.tag}>{Array.isArray(report.universe.timeframes) ? report.universe.timeframes.join(', ') : String(report.universe.timeframe ?? '')}</span>
                    <span className={styles.tag}>{reportWorkflowVersion ?? selectedRunVersionLabel}</span>
                    <span className={styles.tag}>EE {String(report.exitEngine.variantId ?? '-')}</span>
                    <span className={styles.tag}>{formatReportWindowRange(report, selectedRun)}</span>
                    <span className={styles.tag}>Run {compact(report.runId)}</span>
                    <span className={styles.tag}>Spec {compact(String(report.workflow.specHash ?? ''))}</span>
                  </div>
                </div>
                <div className={styles.headerActions}>
                  <button
                    className={styles.secondaryButton}
                    type="button"
                    aria-label={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                    title={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                    onClick={() => setBacktestDetailExpanded((current) => !current)}
                  >
                    {backtestDetailExpanded ? '][' : '[ ]'}
                  </button>
                  <button className={styles.secondaryButton} type="button" onClick={() => void exportTrades()}>
                    Export Trades
                  </button>
                  <button className={styles.secondaryButton} type="button" onClick={() => void backtestAgain()}>
                    Backtest Again
                  </button>
                </div>
              </div>
              {selectedRun && !isCompletedBacktestStatus(selectedRun.status) ? (
                <div>
                  <div className={styles.progressTrack}>
                    <div className={styles.progressFill} style={{ width: `${Math.round(selectedRun.progress * 100)}%` }} />
                  </div>
                  {selectedRun.status === 'failed' ? (
                    <div className={styles.backtestFailure}>
                      <div className={styles.backtestFailureTitle}>Backtest failed</div>
                      <p>{formatRunProgressText(selectedRun)}</p>
                      <p className={styles.backtestFailureMeta}>
                        Processed {selectedRun.processedBars} of {selectedRun.totalBars} bars. Fix the named strategy node or its configuration, then run the backtest again.
                      </p>
                    </div>
                  ) : (
                    <BacktestProgressMeta run={selectedRun} />
                  )}
                </div>
              ) : null}
            </div>
            <div className={styles.metricGrid}>
              <Metric label="Total PnL" value={formatMoney(report.execution.totalPnl)} tone={asNumber(report.execution.totalPnl) >= 0 ? 'positive' : 'negative'} />
              <Metric label="Annual Return" value={formatSignedPct(derivedReportMetrics?.annualizedReturn ?? 0)} tone={(derivedReportMetrics?.annualizedReturn ?? 0) >= 0 ? 'positive' : 'negative'} />
              <Metric label="Calmar" value={numberFmt.format(derivedReportMetrics?.calmarRatio ?? 0)} tone={(derivedReportMetrics?.calmarRatio ?? 0) >= 0 ? 'positive' : 'negative'} />
              <Metric label="Sharpe" value={numberFmt.format(derivedReportMetrics?.sharpeRatio ?? 0)} tone={(derivedReportMetrics?.sharpeRatio ?? 0) >= 0 ? 'positive' : 'negative'} />
              <Metric label="Sortino" value={numberFmt.format(derivedReportMetrics?.sortinoRatio ?? 0)} tone={(derivedReportMetrics?.sortinoRatio ?? 0) >= 0 ? 'positive' : 'negative'} />
              <Metric label="Ending Equity" value={formatMoney(report.execution.endingEquity)} />
              <Metric label="Commission / PnL" value={pctFmt.format(derivedReportMetrics?.commissionToPnlRatio ?? 0)} tone="negative" />
              <Metric label="Trades / Year" value={numberFmt.format(derivedReportMetrics?.tradesPerYear ?? 0)} />
              <Metric label="Expectancy" value={formatMoney(derivedReportMetrics?.expectancyPerTrade ?? 0)} tone={(derivedReportMetrics?.expectancyPerTrade ?? 0) >= 0 ? 'positive' : 'negative'} />
              <Metric label="Win Rate" value={pctFmt.format(asNumber(report.trades.winRate))} />
              <Metric label="Win/Loss" value={`${report.trades.winCount ?? 0}/${report.trades.lossCount ?? 0}`} />
              <Metric label="Avg Win" value={formatMoney(report.trades.avgWin)} tone="positive" />
              <Metric label="Avg Loss" value={formatMoney(report.trades.avgLoss)} tone="negative" />
              <Metric label="Largest Loss %" value={formatSignedPct(derivedReportMetrics?.largestLossPct ?? 0)} tone="negative" />
              <Metric label="Avg Holding" value={formatDuration(asNumber(report.trades.avgHoldingSeconds))} />
              <Metric label="Avg MAE" value={numberFmt.format(asNumber(report.trades.avgMae))} />
              <Metric label="Avg MFE" value={numberFmt.format(asNumber(report.trades.avgMfe))} />
              <Metric label="Profit Factor" value={numberFmt.format(asNumber(report.trades.profitFactor))} />
              <Metric label="Max DD %" value={pctFmt.format(derivedReportMetrics?.maxDrawdownPct ?? 0)} tone="negative" />
              <Metric label="Commission" value={formatMoney(report.execution.commission)} />
            </div>
            <div className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <div className={styles.cardTitle}>Next: test robustness in Simulation</div>
                  <p className={styles.subtitle}>A backtest validates historical performance. Simulation compares parameter sensitivity, checks for overfitting, and runs Monte Carlo stress tests before paper operations.</p>
                </div>
                <div className={styles.headerActions}>
                  <button
                    className={styles.secondaryButton}
                    type="button"
                    disabled={openingSimulation || !onOpenSimulation || !selectedRun?.workflowId}
                    onClick={() => void openSimulationFromBacktest()}
                  >
                    {openingSimulation ? 'Opening...' : 'Open Simulation'}
                  </button>
                </div>
              </div>
            </div>
            <div className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <div className={styles.cardTitle}>Monte Carlo</div>
                  <p className={styles.subtitle}>
                    {mcAnalyses[0]
                      ? `Latest ${mcAnalyses[0].status} analysis ${compact(mcAnalyses[0].analysisId)}`
                      : 'Run post-backtest Monte Carlo reliability and stress analysis.'}
                  </p>
                </div>
                <div className={styles.headerActions}>
                  <button className={styles.secondaryButton} type="button" disabled={mcSubmitting || !isCompletedBacktestStatus(selectedRun?.status)} onClick={() => void runMonteCarlo()}>
                    {mcSubmitting ? 'Starting...' : 'Run MC'} <CreditCostMark estimateKey="monte_carlo" estimates={studioCloudConfig?.creditEstimates} />
                  </button>
                </div>
              </div>
              {mcReport ? (() => {
                const sampleQuality = asRecord(mcReport.sampleQuality);
                const reliability = asRecord(mcReport.reliability);
                const drawdown = asRecord(mcReport.drawdown);
                const riskOfRuin = asRecord(mcReport.riskOfRuin);
                const costStress = asRecord(mcReport.costStress);
                const intradayStopRules = asRecord(mcReport.intradayStopRules);
                const config = asRecord(mcReport.config);
                const costScenarios = asArray(costStress.scenarios).map(asRecord).slice(0, 12);
                const stopCandidates = asArray(intradayStopRules.candidates).map(asRecord);
                return (
                  <>
                    <div className={styles.aiEvalGrid}>
                      <Metric label="Verdict" value={String(mcReport.verdict ?? 'n/a')} />
                      <Metric label="Reliability" value={numberFmt.format(asNumber(mcReport.reliabilityScore))} />
                      <Metric label="Sample" value={`${String(sampleQuality.status ?? '-')}: ${numberFmt.format(asNumber(sampleQuality.tradeCount))} trades`} />
                      <Metric label="PnL Percentile" value={pctFmt.format(asNumber(reliability.originalPnlPercentile))} />
                      <Metric label="P95 DD" value={pctFmt.format(asNumber(drawdown.p95MaxDrawdownPct))} tone="negative" />
                      <Metric label="Ruin Prob" value={pctFmt.format(asNumber(riskOfRuin.currentRuinProbability))} tone="negative" />
                      <Metric label="Recommended Qty" value={numberFmt.format(asNumber(riskOfRuin.recommendedQuantity))} />
                      <Metric label="Cost Stress" value={String(costStress.status ?? 'n/a')} />
                      <Metric label="Worst Stress PnL" value={costStress.worstPnlPct == null ? '-' : pctFmt.format(asNumber(costStress.worstPnlPct))} tone="negative" />
                      <Metric label="Seed" value={String(config.seed ?? '-')} />
                      <Metric label="Iterations" value={numberFmt.format(asNumber(config.iterationCount))} />
                    </div>
                    {costScenarios.length ? (
                      <div className={styles.tableWrap}>
                        <table className={styles.table}>
                          <thead>
                            <tr>
                              <th>Slip</th>
                              <th>Commission</th>
                              <th>Fail</th>
                              <th>Latency</th>
                              <th>Stress Cost</th>
                              <th>Total PnL</th>
                              <th>PnL Impact</th>
                            </tr>
                          </thead>
                          <tbody>
                            {costScenarios.map((scenario, index) => (
                              <tr key={`${scenario.slippageTicks}-${scenario.commissionMultiplier}-${scenario.fillFailureRate}-${scenario.latencySeconds}-${index}`}>
                                <td>{numberFmt.format(asNumber(scenario.slippageTicks))}</td>
                                <td>{numberFmt.format(asNumber(scenario.commissionMultiplier))}x</td>
                                <td>{pctFmt.format(asNumber(scenario.fillFailureRate))}</td>
                                <td>{formatDuration(asNumber(scenario.latencySeconds))}</td>
                                <td>{formatMoney(asNumber(scenario.stressCost))}</td>
                                <td className={asNumber(scenario.totalPnl) >= 0 ? styles.positive : styles.negative}>{formatMoney(asNumber(scenario.totalPnl))}</td>
                                <td className={asNumber(scenario.pnlImpact) >= 0 ? styles.positive : styles.negative}>{formatMoney(asNumber(scenario.pnlImpact))}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    ) : null}
                    {stopCandidates.length ? (
                      <div className={styles.tableWrap}>
                        <table className={styles.table}>
                          <thead>
                            <tr>
                              <th>Rule</th>
                              <th>Value</th>
                              <th>Triggers</th>
                              <th>Blocked</th>
                              <th>Tail Improve</th>
                              <th>PnL Impact</th>
                              <th>Patch</th>
                            </tr>
                          </thead>
                          <tbody>
                            {stopCandidates.map((candidate, index) => {
                              const patch = asRecord(candidate.patch);
                              return (
                                <tr key={`${candidate.rule}-${index}`}>
                                  <td>{String(candidate.rule ?? '-')}</td>
                                  <td>{String(candidate.value ?? '-')}</td>
                                  <td>{numberFmt.format(asNumber(candidate.triggerCount))}</td>
                                  <td>{numberFmt.format(asNumber(candidate.blockedTradeCount))}</td>
                                  <td>{formatMoney(asNumber(candidate.tailLossImprovement))}</td>
                                  <td className={asNumber(candidate.pnlImpact) >= 0 ? styles.positive : styles.negative}>{formatMoney(asNumber(candidate.pnlImpact))}</td>
                                  <td>{String(patch.targetPath ?? '-')}</td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    ) : null}
                  </>
                );
              })() : (
                <div className={styles.empty}>
                  {mcAnalyses[0]?.status === 'failed' && mcAnalyses[0].error
                    ? mcAnalyses[0].error
                      : mcLoading
                        ? 'Loading Monte Carlo analysis...'
                        : mcAnalyses[0]?.status === 'running' || mcAnalyses[0]?.status === 'queued'
                        ? `Monte Carlo analysis is ${mcAnalyses[0].status}. ${numberFmt.format(Math.round(asNumber(mcAnalyses[0].progress) * 100))}%`
                        : 'No Monte Carlo report generated yet.'}
                </div>
              )}
            </div>
            {selectedRun?.batchId ? (
              <div className={styles.card}>
                <div className={styles.cardHeader}>
                  <div>
                    <div className={styles.cardTitle}>Batch Overfit MC</div>
                    <p className={styles.subtitle}>
                      {batchMcAnalyses[0]
                        ? `Latest ${batchMcAnalyses[0].status} analysis ${compact(batchMcAnalyses[0].analysisId)}`
                        : `Analyze parameter plateau and window stability for batch ${compact(selectedRun.batchId)}.`}
                    </p>
                  </div>
                  <button className={styles.secondaryButton} type="button" disabled={batchMcSubmitting} onClick={() => void runBatchMonteCarlo()}>
                    {batchMcSubmitting ? 'Starting...' : 'Run Batch MC'}
                  </button>
                </div>
                {batchMcReport ? (() => {
                  const overfit = asRecord(batchMcReport.overfit);
                  const plateau = asRecord(overfit.plateau);
                  const window = asRecord(overfit.window);
                  const combinedEvidence = asRecord(overfit.combinedEvidence);
                  const compareMetrics = asRecord(batchMcReport.compareMetrics);
                  return (
                    <div className={styles.aiEvalGrid}>
                      <Metric label="Verdict" value={String(batchMcReport.verdict ?? 'n/a')} />
                      <Metric label="Overfit Risk" value={String(overfit.risk ?? compareMetrics.overfitRisk ?? '-')} tone={String(overfit.risk ?? '') === 'high' ? 'negative' : undefined} />
                      <Metric label="Reliability" value={numberFmt.format(asNumber(batchMcReport.reliabilityScore))} />
                      <Metric label="Runs" value={numberFmt.format(asNumber(compareMetrics.runCount))} />
                      <Metric label="Best Run" value={String(compareMetrics.bestRunId ?? '-')} />
                      <Metric label="Best Return" value={pctFmt.format(asNumber(compareMetrics.bestAnnualizedReturn))} />
                      <Metric label="Median Return" value={pctFmt.format(asNumber(compareMetrics.medianAnnualizedReturn))} />
                      <Metric label="Plateau" value={String(plateau.status ?? '-')} />
                      <Metric label="Near Best" value={numberFmt.format(asNumber(plateau.nearBestRunCount))} />
                      <Metric label="Window" value={String(window.status ?? '-')} />
                      <Metric label="OOS Median" value={window.oosMedianAnnualizedReturn == null ? '-' : pctFmt.format(asNumber(window.oosMedianAnnualizedReturn))} />
                      <Metric label="Combined" value={String(combinedEvidence.verdict ?? '-')} />
                    </div>
                  );
                })() : (
                  <div className={styles.empty}>
                    {batchMcLoading ? 'Loading batch Monte Carlo analysis...' : batchMcAnalyses[0]?.status === 'running' || batchMcAnalyses[0]?.status === 'queued' ? `Batch Monte Carlo analysis is ${batchMcAnalyses[0].status}. ${numberFmt.format(Math.round(asNumber(batchMcAnalyses[0].progress) * 100))}%` : 'No batch overfit report generated yet.'}
                  </div>
                )}
              </div>
            ) : null}
            <div className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <div className={styles.cardTitle}>AI Evaluation</div>
                  <p className={styles.subtitle}>
                    {aiEvaluation
                      ? `Status ${aiEvaluation.status}`
                      : 'Generate a structured review using the backtest report and latest Monte Carlo evidence.'}
                  </p>
                </div>
                <div className={styles.headerActions}>
                  <button className={styles.secondaryButton} type="button" disabled={aiEvaluationLoading || !isCompletedBacktestStatus(selectedRun?.status)} onClick={() => void runAiEvaluation()}>
                    {aiEvaluationLoading ? 'Generating...' : 'Generate AI Evaluation'} <CreditCostMark estimateKey="backtest_ai_evaluate" estimates={studioCloudConfig?.creditEstimates} />
                  </button>
                  <button
                    className={styles.secondaryButton}
                    type="button"
                    disabled={manualAiEvaluationSaving || !isCompletedBacktestStatus(selectedRun?.status)}
                    onClick={openManualAiEvaluation}
                  >
                    Manual Entry
                  </button>
                </div>
              </div>
              {aiEvaluation ? (
                <div className={styles.aiEvalGrid}>
                  <Metric label="Recommendation" value={String(aiEvaluation.paperTestRecommendation ?? aiEvaluation.recommendation ?? 'n/a')} />
                  <Metric label="Confidence" value={aiEvaluation.confidenceScore == null ? 'n/a' : numberFmt.format(aiEvaluation.confidenceScore)} />
                  <Metric label="LLM Log" value={aiEvaluation.llmLogId ? compact(aiEvaluation.llmLogId) : 'n/a'} />
                  <Metric label="Updated" value={aiEvaluation.updatedAt ? formatTime(aiEvaluation.updatedAt) : 'n/a'} />
                  {aiEvaluation.summary ? <p className={styles.aiEvalSummary}>{aiEvaluation.summary}</p> : null}
                  {aiEvaluation.error ? <div className={styles.errorText}>{aiEvaluation.error}</div> : null}
                  <EvaluationList title="Strengths" items={aiEvaluation.strengths} />
                  <EvaluationList title="Weaknesses" items={aiEvaluation.weaknesses} />
                  <EvaluationList title="Risk Warnings" items={aiEvaluation.riskWarnings} />
                  <EvaluationList title="Next Actions" items={aiEvaluation.nextActions} />
                  <div className={styles.aiEvalSection}>
                    <div className={styles.aiEvalSectionTitle}>Strategy patch</div>
                    <p className={styles.aiEvalSummary}>{aiAssessmentPatch?.summary ?? 'Review the specific strategy changes proposed by this AI assessment before saving them.'}</p>
                    {aiAssessmentPatch ? <pre className={styles.simCodeBlock}>{JSON.stringify(aiAssessmentPatch.operations, null, 2)}</pre> : null}
                    <button
                      className={styles.secondaryButton}
                      type="button"
                      disabled={!onApplyAiAssessmentPatch || applyingAiAssessmentPatch}
                      onClick={() => void applyAiAssessmentPatch()}
                    >
                      {applyingAiAssessmentPatch ? 'Applying…' : 'Apply to Strategy Draft'}
                    </button>
                  </div>
                </div>
              ) : (
                <div className={styles.empty}>{aiEvaluationLoading ? 'Loading AI evaluation...' : 'No AI evaluation generated yet.'}</div>
              )}
            </div>
            <div className={styles.card} ref={equitySectionRef}>
              <div className={styles.cardTitle}>Equity Curve</div>
              <div className={styles.chartBox}>
                {curves?.equity ? (
                  <MemoLineChart points={curves.equity ?? []} benchmarkPoints={curves.buyAndHold ?? []} focusTime={focusedTradeTime} />
                ) : (
                  <div className={styles.empty}>{curvesLoading || equityVisible ? 'Loading equity curve...' : 'Scroll to load equity curve.'}</div>
                )}
              </div>
            </div>
            <div className={styles.card} ref={chartSectionRef}>
              <div className={styles.cardHeader}>
                <div className={styles.cardTitle}>K-line Signals · {String(report?.universe?.timeframe ?? '')}</div>
                <div className={styles.subtitle}>Uses the strategy primary timeframe and the complete backtest window.</div>
              </div>
              <div className={styles.chartBox}>
                {chart?.bars ? (
                  <MemoCandleChart
                    chart={chart}
                    trades={detailTrades}
                    focusTime={focusedTradeTime}
                    loadingMore={chartLoading}
                    onLoadEarlier={canLoadEarlierChart ? () => setChartOffset(Math.max(0, chartWindowOffset - BACKTEST_CHART_PAGE_SIZE)) : undefined}
                    onLoadLater={
                      canLoadLaterChart
                        ? () => setChartOffset(chartWindowOffset + Math.max(chartBarsCount, BACKTEST_CHART_PAGE_SIZE))
                        : undefined
                    }
                  />
                ) : (
                  <div className={styles.empty}>{chartLoading || chartVisible ? 'Loading K-line data...' : 'Scroll to load K-line data.'}</div>
                )}
              </div>
            </div>
            <div className={styles.card} ref={tradesSectionRef}>
              <div className={styles.cardHeader}>
                <div className={styles.cardTitle}>Trade List</div>
                <div className={styles.toolbar}>
                  <button className={styles.ghostButton} type="button" disabled={tradePage <= 1} onClick={() => setTradePage((page) => page - 1)}>
                    Prev
                  </button>
                  <span className={styles.subtitle}>{tradePage}/{pageCount}</span>
                  <button className={styles.ghostButton} type="button" disabled={tradePage >= pageCount} onClick={() => setTradePage((page) => page + 1)}>
                    Next
                  </button>
                </div>
              </div>
              {tradesLoading || (!detailTrades.length && tradesVisible) ? (
                <div className={styles.empty}>Loading trades...</div>
              ) : !detailTrades.length ? (
                <div className={styles.empty}>Scroll to load trades.</div>
              ) : (
              <div className={styles.tableWrap}>
                <table className={styles.table}>
                  <thead>
                    <tr>
                      <th onClick={() => toggleSort('index')}>#{tradeSortLabel('index')}</th>
                      <th onClick={() => toggleSort('side')}>Side{tradeSortLabel('side')}</th>
                      <th onClick={() => toggleSort('position')}>Position{tradeSortLabel('position')}</th>
                      <th onClick={() => toggleSort('entry_time')}>Entry Time{tradeSortLabel('entry_time')}</th>
                      <th onClick={() => toggleSort('entry_price')}>Entry Price{tradeSortLabel('entry_price')}</th>
                      <th onClick={() => toggleSort('exit_time')}>Exit Time{tradeSortLabel('exit_time')}</th>
                      <th onClick={() => toggleSort('exit_price')}>Exit Price{tradeSortLabel('exit_price')}</th>
                      <th onClick={() => toggleSort('holding')}>Holding{tradeSortLabel('holding')}</th>
                      <th onClick={() => toggleSort('pnl')}>PnL{tradeSortLabel('pnl')}</th>
                      <th onClick={() => toggleSort('mae')}>MAE{tradeSortLabel('mae')}</th>
                      <th onClick={() => toggleSort('mfe')}>MFE{tradeSortLabel('mfe')}</th>
                      <th onClick={() => toggleSort('reason')}>Reason{tradeSortLabel('reason')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pageTrades.map(({ trade, index }) => (
                      <tr key={trade.tradeId} onClick={() => focusTrade(trade)}>
                        <td>{tradeSequenceNumber(trade, (tradePage - 1) * 12 + index + 1)}</td>
                        <td><span className={styles.tag}>{trade.side}</span></td>
                        <td>{numberFmt.format(trade.quantity)}</td>
                        <td>{formatTime(trade.entryTime)}</td>
                        <td>{numberFmt.format(trade.entryPrice)}</td>
                        <td>{formatTime(trade.exitTime)}</td>
                        <td>{numberFmt.format(trade.exitPrice)}</td>
                        <td>{formatDuration(trade.holdingSeconds)}</td>
                        <td className={trade.pnl >= 0 ? styles.positive : styles.negative}>{formatMoney(trade.pnl)}</td>
                        <td>{numberFmt.format(trade.mae ?? 0)}</td>
                        <td>{numberFmt.format(trade.mfe ?? 0)}</td>
                        <td>{trade.eeRuleId ? `${trade.exitReason} / ${trade.eeRuleId}` : trade.exitReason}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              )}
            </div>
            <div className={styles.card} ref={logsSectionRef}>
              <div className={styles.cardTitle}>Progress And Logs</div>
              <pre className={styles.logs}>
                {selectedLogs.map((item) => `[${formatTime(item.timestamp)}] ${item.level.toUpperCase()} ${item.message}`).join('\n') || (logsLoading || logsVisible ? 'Loading logs...' : 'Scroll to load logs.')}
              </pre>
            </div>
          </div>
        ) : selectedRun?.status === 'running' || selectedRun?.status === 'queued' ? (
          <div className={styles.content}>
            <div className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <div className={styles.cardTitle}>
                    {onOpenWorkflow ? (
                      <button type="button" className={styles.titleLinkButton} onClick={() => onOpenWorkflow(selectedRun.workflowId)}>
                        {selectedRunTitle}
                      </button>
                    ) : selectedRunTitle}
                  </div>
                  <div className={styles.runMeta}>
                    <span className={clsx(styles.statusTag, runStatusClass(selectedRun.status))}>{selectedRun.status}</span>
                    <span className={styles.tag}>{selectedRunVersionLabel}</span>
                    <span className={styles.tag}>{selectedRun.symbols.join(',')}</span>
                    <span className={styles.tag}>{runTimeframeLabel(selectedRun)}</span>
                    {selectedRunRange ? <span className={styles.tag}>{selectedRunRange}</span> : null}
                    <span className={styles.tag}>EE {selectedRun.eeVariantId ?? '-'}</span>
                    <span className={styles.tag}>Run {compact(selectedRun.runId)}</span>
                  </div>
                </div>
                <div className={styles.headerActions}>
                  <button
                    className={styles.secondaryButton}
                    type="button"
                    aria-label={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                    title={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                    onClick={() => setBacktestDetailExpanded((current) => !current)}
                  >
                    {backtestDetailExpanded ? '][' : '[ ]'}
                  </button>
                </div>
              </div>
              <div className={styles.progressTrack}>
                <div className={styles.progressFill} style={{ width: `${Math.round(selectedRun.progress * 100)}%` }} />
              </div>
              <BacktestProgressMeta run={selectedRun} />
            </div>
            <div className={styles.card}>
              <div className={styles.cardTitle}>Live Logs</div>
              <pre className={styles.logs}>
                {selectedLogs.map((item) => `[${formatTime(item.timestamp)}] ${item.level.toUpperCase()} ${item.message}`).join('\n') || 'Waiting for backend events...'}
              </pre>
            </div>
          </div>
        ) : selectedRun?.status === 'failed' || selectedRun?.status === 'cancelled' ? (
          <div className={styles.content}>
            <div className={styles.card}>
              <div className={styles.cardHeader}>
                <div>
                  <div className={styles.cardTitle}>
                    {onOpenWorkflow ? (
                      <button type="button" className={styles.titleLinkButton} onClick={() => onOpenWorkflow(selectedRun.workflowId)}>
                        {selectedRunTitle}
                      </button>
                    ) : selectedRunTitle}
                  </div>
                  <div className={styles.runMeta}>
                    <span className={clsx(styles.statusTag, runStatusClass(selectedRun.status))}>{selectedRun.status}</span>
                    <span className={styles.tag}>{selectedRunVersionLabel}</span>
                    <span className={styles.tag}>{selectedRun.symbols.join(',')}</span>
                    <span className={styles.tag}>{runTimeframeLabel(selectedRun)}</span>
                    {selectedRunRange ? <span className={styles.tag}>{selectedRunRange}</span> : null}
                    <span className={styles.tag}>EE {selectedRun.eeVariantId ?? '-'}</span>
                    <span className={styles.tag}>Run {compact(selectedRun.runId)}</span>
                  </div>
                </div>
                <div className={styles.headerActions}>
                  <button
                    className={styles.secondaryButton}
                    type="button"
                    aria-label={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                    title={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                    onClick={() => setBacktestDetailExpanded((current) => !current)}
                  >
                    {backtestDetailExpanded ? '][' : '[ ]'}
                  </button>
                  <button className={styles.secondaryButton} type="button" onClick={() => void backtestAgain()}>
                    Backtest Again
                  </button>
                </div>
              </div>
              <p className={styles.subtitle}>{selectedRun.error ?? selectedRun.statusMessage ?? 'Backtest did not produce a report.'}</p>
            </div>
            <div className={styles.card}>
              <div className={styles.cardTitle}>Logs</div>
              <pre className={styles.logs}>
                {selectedLogs.map((item) => `[${formatTime(item.timestamp)}] ${item.level.toUpperCase()} ${item.message}`).join('\n') || 'No logs.'}
              </pre>
            </div>
          </div>
        ) : isCompletedBacktestStatus(selectedRun?.status) && selectedRun?.reportAvailable === false ? (
          <div className={styles.card}>
            <div className={styles.cardHeader}>
              <div>
                <div className={styles.cardTitle}>
                  {onOpenWorkflow ? (
                    <button type="button" className={styles.titleLinkButton} onClick={() => onOpenWorkflow(selectedRun.workflowId)}>
                      {selectedRunTitle}
                    </button>
                  ) : selectedRunTitle}
                </div>
                <div className={styles.runMeta}>
                  <span className={clsx(styles.statusTag, runStatusClass(selectedRun.status))}>{selectedRun.status}</span>
                  <span className={styles.tag}>{selectedRunVersionLabel}</span>
                  <span className={styles.tag}>{selectedRun.symbols.join(',')}</span>
                  <span className={styles.tag}>{runTimeframeLabel(selectedRun)}</span>
                  {selectedRunRange ? <span className={styles.tag}>{selectedRunRange}</span> : null}
                  <span className={styles.tag}>Run {compact(selectedRun.runId)}</span>
                </div>
              </div>
              <div className={styles.headerActions}>
                <button
                  className={styles.secondaryButton}
                  type="button"
                  aria-label={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                  title={backtestDetailExpanded ? 'Collapse backtest details' : 'Expand backtest details'}
                  onClick={() => setBacktestDetailExpanded((current) => !current)}
                >
                  {backtestDetailExpanded ? '][' : '[ ]'}
                </button>
                <button className={styles.secondaryButton} type="button" onClick={() => void backtestAgain()}>
                  Backtest Again
                </button>
              </div>
            </div>
            <p className={styles.subtitle}>This completed backtest has no persisted report artifact.</p>
          </div>
        ) : (
          <div className={styles.card}>
            <div className={styles.empty}>{loading ? 'Loading report...' : 'Select a completed backtest report.'}</div>
          </div>
        )}
      </main>
      {manualAiEvaluationOpen ? (
        <div className={styles.modalBackdrop} onClick={manualAiEvaluationDismiss.handleBackdropClick}>
          <div className={styles.modal} role="dialog" aria-modal="true">
            <div className={styles.cardHeader}>
              <div>
                <div className={styles.cardTitle}>Manual AI Evaluation</div>
                <p className={styles.subtitle}>Paste a structured evaluation JSON to attach it to the current backtest report.</p>
              </div>
              <button className={styles.secondaryButton} type="button" onClick={() => setManualAiEvaluationOpen(false)}>
                Close
              </button>
            </div>
            <label className={styles.manualEvaluationField}>
              Evaluation JSON
              <textarea
                rows={16}
                value={manualAiEvaluationText}
                onChange={(event) => setManualAiEvaluationText(event.target.value)}
                spellCheck={false}
              />
              <span className={styles.fieldHint}>
                Required: recommendation. Optional: confidenceScore from 0 to 1, summary, strengths, weaknesses, riskWarnings, nextActions.
              </span>
            </label>
            {manualAiEvaluationError ? <div className={styles.errorText}>{manualAiEvaluationError}</div> : null}
            <div className={styles.headerActions}>
              <button className={styles.secondaryButton} type="button" onClick={() => setManualAiEvaluationOpen(false)}>
                Cancel
              </button>
              <button
                className={styles.primaryButton}
                type="button"
                disabled={manualAiEvaluationSaving || !manualAiEvaluationText.trim() || !isCompletedBacktestStatus(selectedRun?.status)}
                onClick={() => void saveManualAiEvaluation()}
              >
                {manualAiEvaluationSaving ? 'Saving...' : 'Save Manual Evaluation'}
              </button>
            </div>
          </div>
        </div>
      ) : null}
      {modalOpen ? (
        <div className={styles.modalBackdrop} onClick={createBacktestModalDismiss.handleBackdropClick}>
          <div className={styles.modal} onClick={(event) => event.stopPropagation()}>
            <div className={styles.cardHeader}>
              <div>
                <div className={styles.cardTitle}>Create Backtest</div>
                <p className={styles.subtitle}>Uses local K-line cache under data/market-data.</p>
              </div>
              <button className={styles.secondaryButton} type="button" onClick={() => setModalOpen(false)}>
                Close
              </button>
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
              <label>
                Strategy
                <select value={form.workflowId} onChange={(event) => void applyWorkflowDefaults(event.target.value)}>
                  <option value="">Select strategy</option>
                  {workflows.map((workflow) => (
                    <option key={workflow.workflowId} value={workflow.workflowId}>
                      {workflow.name}
                    </option>
                  ))}
                </select>
              </label>
              <label>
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
              <label>
                Symbols
                <input value={form.symbols} onChange={(event) => setForm((current) => ({ ...current, symbols: event.target.value }))} />
              </label>
              <label>
                Timeframes
                <input value={form.timeframes.join(', ')} readOnly />
              </label>
              <label>
                Initial Cash
                <input value={form.initialCash} onChange={(event) => setForm((current) => ({ ...current, initialCash: event.target.value }))} />
              </label>
              <label>
                Order Quantity
                <input type="number" min="1" step="1" value={form.defaultQuantity} onChange={(event) => setForm((current) => ({ ...current, defaultQuantity: event.target.value }))} />
              </label>
              <label>
                Commission Model
                <select value={form.commissionModel} onChange={(event) => setForm((current) => ({ ...current, commissionModel: event.target.value }))}>
                  <option value="IBKR_DEFAULT">IBKR Default</option>
                  <option value="none">None</option>
                </select>
              </label>
              <label>
                Start
                <input type="date" value={form.startTime} onChange={(event) => setForm((current) => ({ ...current, startTime: event.target.value }))} />
              </label>
              <label>
                End
                <input type="date" value={form.endTime} onChange={(event) => setForm((current) => ({ ...current, endTime: event.target.value }))} />
              </label>
              <div className={styles.formWide}>
                <div className={styles.scenarioTitle}>EE rules</div>
                <div className={styles.eeRuleGrid}>
                  {INLINE_EXIT_SCENARIO_TYPES.map((type) => (
                    <div key={type} className={clsx(styles.eeRuleCard, form.selectedExitTypes.includes(type) && styles.eeRuleCardActive)}>
                      <label className={styles.eeRuleToggle}>
                        <input
                          type="checkbox"
                          checked={form.selectedExitTypes.includes(type)}
                          onChange={(event) => {
                            setForm((current) => ({
                              ...current,
                              selectedExitTypes: event.target.checked
                                ? Array.from(new Set([...current.selectedExitTypes, type]))
                                : current.selectedExitTypes.filter((item) => item !== type)
                            }));
                          }}
                        />
                        <span>{type === 'fixed' ? 'Fixed RR' : type === 'atr' ? 'ATR Target' : 'Trailing ATR'}</span>
                      </label>
                      {form.selectedExitTypes.includes(type) ? (
                        <div className={styles.eeRuleFields}>
                          {type === 'fixed' ? (
                            <>
                              <label>
                                Offset Price
                                <input type="number" step="0.25" value={form.offsetPrice} onChange={(event) => setForm((current) => ({ ...current, offsetPrice: event.target.value }))} />
                              </label>
                              <label>
                                Profit/Loss Ratio
                                <input type="number" step="0.1" value={form.profitLossRatio} onChange={(event) => setForm((current) => ({ ...current, profitLossRatio: event.target.value }))} />
                              </label>
                            </>
                          ) : null}
                          {type === 'atr' ? (
                            <>
                              <label>
                                ATR Period
                                <input type="number" value={form.atrPeriod} onChange={(event) => setForm((current) => ({ ...current, atrPeriod: event.target.value }))} />
                              </label>
                              <label>
                                ATR Multiplier
                                <input type="number" step="0.1" value={form.atrMultiplier} onChange={(event) => setForm((current) => ({ ...current, atrMultiplier: event.target.value }))} />
                              </label>
                              <label>
                                Profit/Loss Ratio
                                <input type="number" step="0.1" value={form.profitLossRatio} onChange={(event) => setForm((current) => ({ ...current, profitLossRatio: event.target.value }))} />
                              </label>
                            </>
                          ) : null}
                          {type === 'trail_atr' ? (
                            <>
                              <label>
                                ATR Period
                                <input type="number" value={form.atrPeriod} onChange={(event) => setForm((current) => ({ ...current, atrPeriod: event.target.value }))} />
                              </label>
                              <label>
                                ATR Multiplier
                                <input type="number" step="0.1" value={form.atrMultiplier} onChange={(event) => setForm((current) => ({ ...current, atrMultiplier: event.target.value }))} />
                              </label>
                              <label>
                                Trail Activate RR
                                <input type="number" step="0.1" value={form.activateAtRR} onChange={(event) => setForm((current) => ({ ...current, activateAtRR: event.target.value }))} />
                              </label>
                            </>
                          ) : null}
                        </div>
                      ) : null}
                    </div>
                  ))}
                </div>
                <div className={styles.eeRuleControlRow}>
                  <div className={clsx(styles.eeRuleCard, styles.eeRuleSpecCard, form.selectedExitTypes.includes('spec') && styles.eeRuleCardActive)}>
                    <label className={styles.eeRuleToggle}>
                      <input
                        type="checkbox"
                        checked={form.selectedExitTypes.includes('spec')}
                        onChange={(event) => {
                          setForm((current) => ({
                            ...current,
                            selectedExitTypes: event.target.checked
                              ? Array.from(new Set([...current.selectedExitTypes, 'spec']))
                              : current.selectedExitTypes.filter((item) => item !== 'spec')
                          }));
                        }}
                      />
                      <span>Spec</span>
                    </label>
                  </div>
                  {form.selectedExitTypes.some((type) => type !== 'spec') ? (
                    <label className={styles.eeRuleMaxHoldingField}>
                      Max Holding Duration (minutes)
                      <input type="number" value={form.maxHoldingMinutes} onChange={(event) => setForm((current) => ({ ...current, maxHoldingMinutes: event.target.value }))} />
                    </label>
                  ) : null}
                </div>
              </div>
            </div>
            <div className={styles.actionRow}>
              <button className={styles.secondaryButton} type="button" disabled={!form.workflowId || !form.selectedExitTypes.length} onClick={() => void previewBatch()}>
                Preview Batch
              </button>
              <button className={styles.primaryButton} type="button" disabled={!form.workflowId || !form.selectedExitTypes.length} onClick={() => void submitRun().catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))}>
                {form.selectedExitTypes.length > 1 ? `Run ${form.selectedExitTypes.length} Backtests` : 'Run Backtest'} <CreditCostMark estimateKey="backtest_run" estimates={studioCloudConfig?.creditEstimates} />
              </button>
            </div>
            {batchPreview.length ? (
              <div className={styles.tableWrap}>
                <table className={styles.table}>
                  <thead>
                    <tr><th>Candidate</th><th>Symbol</th><th>Timeframe</th><th>EE</th><th>Window</th></tr>
                  </thead>
                  <tbody>
                    {batchPreview.slice(0, 20).map((item) => (
                      <tr key={String(item.candidateId)}>
                        <td>{String(item.candidateId)}</td>
                        <td>{String(item.symbols)}</td>
                        <td>{String(item.timeframe)}</td>
                        <td>{JSON.stringify(item.exitEngine)}</td>
                        <td>{String(item.startTime)} - {String(item.endTime)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
      <GuidedIntro
        open={createBacktestGuide.open}
        title="Create backtest task"
        onClose={createBacktestGuide.close}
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
            body: <p>Supported timeframes also come from cached data availability, so use one of the configured values shown in this dialog.</p>
          }
        ]}
      />
    </div>
  );
}
