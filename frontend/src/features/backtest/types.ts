export type BacktestRunStatus = 'pending' | 'running' | 'paused' | 'completed' | 'failed' | 'cancelled';

export interface BacktestRunSummary {
  id: string;
  name: string;
  strategyId: string;
  symbol: string;
  timeframe: string;
  status: BacktestRunStatus;
  createdAt: string;
  updatedAt: string;
  startedAt?: string;
  completedAt?: string;
  durationSeconds?: number;
  metadata?: Record<string, unknown>;
}

export interface BacktestRunLogEntry {
  id: string;
  timestamp: string;
  level: 'debug' | 'info' | 'warning' | 'error';
  message: string;
  context: Record<string, unknown> | null;
}

export interface BacktestMetricPoint {
  metric: string;
  timestamp: string;
  value: number;
}

export interface BacktestPositionSnapshot {
  symbol: string;
  quantity: number;
  avgPrice: number | null;
  marketPrice: number | null;
  pnl: number | null;
}

export interface BacktestAccountSnapshot {
  timestamp: string;
  balance: number;
  equityCurve: Array<{ timestamp: string; value: number }>;
  cash: number | null;
  unrealizedPnl: number | null;
  realizedPnl: number | null;
  positions: BacktestPositionSnapshot[];
}

export interface BacktestArtifactDescriptor {
  id: string;
  name: string;
  type: string;
  size?: number;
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

export interface BacktestFormValues {
  name?: string;
  strategyId: string;
  symbol: string;
  timeframe?: string;
  start?: string;
  end?: string;
  parameters?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
}

export type BacktestStreamEventType =
  | 'heartbeat'
  | 'history'
  | 'status'
  | 'log'
  | 'metric'
  | 'metrics'
  | 'account'
  | 'artifact'
  | 'artifacts';

export interface BacktestStreamEvent {
  runId?: string | null;
  type: BacktestStreamEventType;
  payload?: unknown;
  receivedAt: string;
}

export interface BacktestStreamState {
  status: 'idle' | 'connecting' | 'online' | 'failed' | 'closed';
  runId: string | null;
  lastHeartbeatAt: string | null;
  lastEventAt: string | null;
  reconnectAttempts: number;
  lastEvent: BacktestStreamEvent | null;
}