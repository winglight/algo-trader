export interface ScannerChildViewModel {
  id: string;
  name: string;
  symbol: string | null;
  status: string | null;
  pnl: number | null;
  realizedPnl: number | null;
  unrealizedPnl: number | null;
  trades: number | null;
  runtimeSeconds: number | null;
  originFile: string | null;
  originModule: string | null;
  originPath: string | null;
  parentStrategyId: string | null;
  metrics: Record<string, unknown> | null;
  startedAt: string | null;
  updatedAt: string | null;
}

export interface ScannerSelectionViewModel {
  symbol: string;
  rank: number | null;
  score: number | null;
  price: number | null;
  change: number | null;
  changePercent: number | null;
  volume: number | null;
  contractId: number | string | null;
  details: Record<string, unknown> | null;
}

export interface ScannerRuntimeViewModel {
  strategyId: string | null;
  strategyName: string | null;
  status: string | null;
  triggerReason: string | null;
  lastRun: string | null;
  lastError: string | null;
  lastUpdated: string | null;
  lastStopped: string | null;
  maxChildren: number | null;
  selectionLimit: number | null;
  childStrategyType: string | null;
  totalCandidates: number | null;
  scheduleInterval: string | null;
  scheduleTimezone: string | null;
  refreshedAt: string | null;
  metadata: Record<string, unknown> | null;
  overrides: string[];
}
