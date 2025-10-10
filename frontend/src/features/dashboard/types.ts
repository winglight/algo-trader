export interface AccountSummary {
  accountId: string;
  currency?: string | null;
  balance: number;
  equity: number;
  available: number;
  marginUsed: number;
  pnlDaily: number;
  pnlTotal: number;
  updatedAt: string;
}

export interface PositionItem {
  id: string;
  symbol: string;
  direction: 'long' | 'short';
  quantity: number;
  avgPrice: number;
  markPrice: number;
  pnl: number;
}

export interface OrderItem {
  id: string;
  symbol: string;
  side: 'buy' | 'sell';
  type: 'limit' | 'market' | 'stop';
  quantity: number;
  filled: number;
  price?: number;
  status: 'working' | 'filled' | 'cancelled' | 'rejected' | 'pending';
  source: string;
  updatedAt: string;
}

export interface RiskRuleItem {
  id: string;
  symbol: string;
  ruleType: 'fixed' | 'trailing';
  stopLoss: number;
  takeProfit: number;
  atrMultiplier?: number;
  enabled: boolean;
  updatedAt: string;
}

export interface StrategyItem {
  id: string;
  name: string;
  symbol: string;
  status: 'running' | 'stopped' | 'error' | 'starting';
  mode: 'live' | 'paper' | 'backtest';
  returnRate: number;
  lastSignal?: string;
}

export interface NotificationItem {
  id: string;
  severity: 'info' | 'warning' | 'error';
  title: string;
  message: string;
  timestamp: string;
}

export interface DepthEntry {
  price: number;
  size: number;
}

export interface DepthSnapshot {
  bids: DepthEntry[];
  asks: DepthEntry[];
}

export interface SymbolInfo {
  symbol: string;
  description: string;
  exchange: string;
}

export interface TimeframeOption {
  value: string;
  label: string;
}

export interface DashboardData {
  account: AccountSummary;
  positions: PositionItem[];
  orders: OrderItem[];
  riskRules: RiskRuleItem[];
  strategies: StrategyItem[];
  notifications: NotificationItem[];
  depth: DepthSnapshot;
  symbols: SymbolInfo[];
  selectedSymbol: string;
  timeframes: TimeframeOption[];
  selectedTimeframe: string;
}
