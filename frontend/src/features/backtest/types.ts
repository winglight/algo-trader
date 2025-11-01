export type BacktestRunStatus =
  | 'pending'
  | 'running'
  | 'paused'
  | 'completed'
  | 'failed'
  | 'cancelled';

export interface BacktestFormValues {
  strategyId: string;
  name: string;
  symbol: string;
  timeframe: string;
  startDate: string;
  endDate: string;
  initialCapital: number;
  slippageBps?: number;
  notes?: string;
}

export interface BacktestRunSummary {
  id: string;
  name: string;
  strategyId: string;
  symbol: string;
  timeframe: string;
  status: BacktestRunStatus;
  createdAt: string;
  updatedAt: string;
  startedAt?: string | null;
  completedAt?: string | null;
  durationSeconds?: number | null;
  metadata?: Record<string, unknown> | null;
}

export interface BacktestMetricPoint {
  metric: string;
  timestamp: string;
  value: number;
}

export interface BacktestEquityPoint {
  timestamp: string;
  value: number;
}

export interface BacktestAccountSnapshot {
  timestamp: string;
  balance: number;
  equityCurve: BacktestEquityPoint[];
  cash?: number | null;
  unrealizedPnl?: number | null;
  realizedPnl?: number | null;
  positions?: Array<{
    symbol: string;
    quantity: number;
    avgPrice?: number | null;
    marketPrice?: number | null;
    pnl?: number | null;
  }>;
}

export interface BacktestRunLogEntry {
  id: string;
  timestamp: string;
  level: 'info' | 'warn' | 'error' | 'debug';
  message: string;
  context?: Record<string, unknown> | null;
}

export interface BacktestArtifactDescriptor {
  id: string;
  name: string;
  type: string;
  size?: number | null;
  createdAt: string;
  downloadUrl?: string;
}

export interface BacktestHistoryPayload {
  run: BacktestRunSummary;
  logs: BacktestRunLogEntry[];
  metrics: BacktestMetricPoint[];
  account: BacktestAccountSnapshot | null;
  artifacts: BacktestArtifactDescriptor[];
}

export type BacktestStreamEventType =
  | 'status'
  | 'log'
  | 'metric'
  | 'metrics'
  | 'account'
  | 'artifact'
  | 'artifacts'
  | 'history'
  | 'heartbeat';

export interface BacktestStreamEnvelope {
  type?: string;
  event?: string;
  action?: string;
  runId?: string;
  run_id?: string;
  payload?: unknown;
  data?: unknown;
  timestamp?: string;
}

export interface BacktestStreamEvent {
  runId: string;
  type: BacktestStreamEventType;
  payload?: unknown;
  receivedAt: number;
}

export interface BacktestStreamState {
  status: 'idle' | 'connecting' | 'connected' | 'disconnected';
  runId: string | null;
  lastHeartbeatAt: number | null;
  lastEventAt: number | null;
  reconnectAttempts: number;
  error?: string;
  lastEvent?: BacktestStreamEvent | null;
}
