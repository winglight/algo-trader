import { DashboardData } from './types';

export const dashboardMockData: DashboardData = {
  account: {
    accountId: 'SIM-ACCOUNT',
    currency: 'USD',
    balance: 1250000,
    equity: 1284500,
    available: 840000,
    marginUsed: 411500,
    pnlDaily: 16500,
    pnlTotal: 284500,
    updatedAt: '2024-04-29T09:30:00Z'
  },
  positions: [
    {
      id: 'pos-1',
      symbol: 'AAPL',
      direction: 'long',
      quantity: 500,
      avgPrice: 172.35,
      markPrice: 175.4,
      pnl: 1525
    },
    {
      id: 'pos-2',
      symbol: 'TSLA',
      direction: 'short',
      quantity: 200,
      avgPrice: 198.12,
      markPrice: 192.4,
      pnl: 1144
    },
    {
      id: 'pos-3',
      symbol: 'ESM4',
      direction: 'long',
      quantity: 3,
      avgPrice: 5168.5,
      markPrice: 5180.25,
      pnl: 1875
    }
  ],
  orders: [
    {
      id: 'ord-10234',
      symbol: 'AAPL',
      side: 'buy',
      type: 'limit',
      quantity: 200,
      filled: 100,
      price: 174.2,
      status: 'working',
      source: '策略: TrendAlpha',
      updatedAt: '2024-04-29T09:25:00Z'
    },
    {
      id: 'ord-10212',
      symbol: 'TSLA',
      side: 'sell',
      type: 'market',
      quantity: 50,
      filled: 50,
      status: 'filled',
      source: '手动下单',
      updatedAt: '2024-04-29T09:18:00Z'
    },
    {
      id: 'ord-10198',
      symbol: 'ESM4',
      side: 'buy',
      type: 'stop',
      quantity: 1,
      filled: 0,
      price: 5195.0,
      status: 'pending',
      source: '策略: MeanRevert',
      updatedAt: '2024-04-29T09:10:00Z'
    }
  ],
  riskRules: [
    {
      id: 'rule-1',
      symbol: 'AAPL',
      ruleType: 'trailing',
      stopLoss: 168.0,
      takeProfit: 180.5,
      atrMultiplier: 2.5,
      enabled: true,
      updatedAt: '2024-04-29T08:45:00Z'
    },
    {
      id: 'rule-2',
      symbol: 'TSLA',
      ruleType: 'fixed',
      stopLoss: 210.0,
      takeProfit: 175.0,
      enabled: false,
      updatedAt: '2024-04-29T08:20:00Z'
    }
  ],
  strategies: [
    {
      id: 'str-1',
      name: 'TrendAlpha',
      symbol: 'AAPL',
      status: 'running',
      mode: 'live',
      returnRate: 0.124,
      lastSignal: 'BUY @ 174.20'
    },
    {
      id: 'str-2',
      name: 'MeanRevert',
      symbol: 'ESM4',
      status: 'running',
      mode: 'paper',
      returnRate: 0.058,
      lastSignal: 'SELL @ 5188.00'
    },
    {
      id: 'str-3',
      name: 'OvernightGamma',
      symbol: 'TSLA',
      status: 'stopped',
      mode: 'live',
      returnRate: -0.012,
      lastSignal: 'STOPPED @ 2024-04-28'
    }
  ],
  notifications: [
    {
      id: 'ntf-1',
      severity: 'warning',
      title: '风险告警',
      message: 'TSLA 空头头寸接近风险上限，建议减仓。',
      timestamp: '2024-04-29T09:27:10Z'
    },
    {
      id: 'ntf-2',
      severity: 'info',
      title: '系统通知',
      message: '策略 TrendAlpha 已完成最新参数回传。',
      timestamp: '2024-04-29T08:58:44Z'
    },
    {
      id: 'ntf-3',
      severity: 'error',
      title: '服务异常',
      message: '日志服务出现短暂断开，已自动重连。',
      timestamp: '2024-04-29T08:40:01Z'
    }
  ],
  depth: {
    bids: [
      { price: 175.3, size: 1200 },
      { price: 175.25, size: 980 },
      { price: 175.2, size: 860 }
    ],
    asks: [
      { price: 175.4, size: 1100 },
      { price: 175.45, size: 950 },
      { price: 175.5, size: 890 }
    ]
  },
  symbols: [
    { symbol: 'AAPL', description: 'Apple Inc.', exchange: 'NASDAQ' },
    { symbol: 'TSLA', description: 'Tesla Inc.', exchange: 'NASDAQ' },
    { symbol: 'ESM4', description: 'E-mini S&P 500 Jun 2024', exchange: 'CME' }
  ],
  selectedSymbol: 'AAPL',
  timeframes: [
    { value: '1m', label: '1分' },
    { value: '5m', label: '5分' },
    { value: '15m', label: '15分' },
    { value: '1h', label: '1小时' },
    { value: '1d', label: '日线' }
  ],
  selectedTimeframe: '5m'
};
