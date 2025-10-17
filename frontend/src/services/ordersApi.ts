import type { OrderItem } from '@features/dashboard/types';
import { resolveRequestUrl } from './config.js';

export interface OrderRecordPayload {
  id?: number | string;
  order_id?: number | string | null;
  client_order_id?: number | string | null;
  ib_order_id?: number | string | null;
  symbol?: string | null;
  side?: string | null;
  status?: string | null;
  quantity?: number | string | null;
  filled_quantity?: number | string | null;
  filled?: number | string | null;
  order_type?: string | null;
  type?: string | null;
  price?: number | string | null;
  limit_price?: number | string | null;
  stop_price?: number | string | null;
  created_at?: string | null;
  updated_at?: string | null;
  timestamp?: string | null;
  order_source?: string | null;
  source?: string | null;
  strategy?: string | null;
  strategy_name?: string | null;
  rule_id?: string | null;
  metadata?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface OrderEventPayload extends OrderRecordPayload {
  status_changed?: boolean | null;
  remaining_quantity?: number | string | null;
  fill_delta?: number | string | null;
  last_fill_price?: number | string | null;
  last_fill_quantity?: number | string | null;
}

export interface OrderListResponsePayload {
  items?: OrderRecordPayload[] | null;
  total?: number | null;
  page?: number | null;
  page_size?: number | null;
  has_next?: boolean | null;
}

export interface OrderListParams {
  page?: number;
  pageSize?: number;
  symbol?: string;
  status?: string[];
  strategy?: string;
  source?: string;
  account?: string;
  start?: string;
  end?: string;
  includeDeleted?: boolean;
  ruleId?: string;
}

export interface OrderListResult {
  items: OrderItem[];
  total: number;
  page: number;
  pageSize: number;
  hasNext: boolean;
}

interface OrderResponsePayload {
  order?: OrderRecordPayload | null;
}

export interface CreateOrderRequest {
  symbol: string;
  secType?: string | null;
  side: 'buy' | 'sell';
  type: 'limit' | 'market' | 'stop';
  quantity: number;
  price?: number | null;
  stopPrice?: number | null;
  timeInForce?: string | null;
  destination?: string | null;
  transmit?: boolean;
  tag?: string | null;
  comment?: string | null;
}

export interface CancelAllOrdersResponse {
  [key: string]: unknown;
}

export class OrdersApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'OrdersApiError';
  }
}

const requestJson = async <T>(
  path: string,
  token: string,
  init: RequestInit = {},
  options: { errorMessage?: string } = {}
): Promise<T> => {
  const url = resolveRequestUrl(path);
  const headers: HeadersInit = {
    Accept: 'application/json',
    Authorization: `Bearer ${token}`,
    ...(init.headers ?? {})
  };
  if (init.body && !(headers as Record<string, string>)['Content-Type']) {
    (headers as Record<string, string>)['Content-Type'] = 'application/json';
  }

  const response = await fetch(url, { ...init, headers });

  if (response.status === 401) {
    throw new OrdersApiError('认证状态已失效，请重新登录', response.status);
  }
  if (!response.ok) {
    let detail = options.errorMessage ?? '获取订单列表失败';
    try {
      const payload = await response.json();
      if (payload && typeof payload === 'object' && typeof payload.detail === 'string') {
        detail = payload.detail;
      }
    } catch (error) {
      // ignore parsing errors
    }
    throw new OrdersApiError(detail, response.status);
  }

  try {
    return (await response.json()) as T;
  } catch (error) {
    throw new OrdersApiError('解析订单服务响应失败', response.status);
  }
};

const toNumber = (value: unknown): number => {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : 0;
  }
  if (typeof value === 'string') {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : 0;
  }
  return 0;
};

const normalizeSide = (value: string | null | undefined): OrderItem['side'] => {
  const normalized = value?.toString().trim().toLowerCase();
  if (normalized === 'buy' || normalized === 'b' || normalized === 'long') {
    return 'buy';
  }
  if (normalized === 'sell' || normalized === 's' || normalized === 'short') {
    return 'sell';
  }
  return 'buy';
};

const normalizeType = (value: string | null | undefined): OrderItem['type'] => {
  const normalized = value?.toString().trim().toLowerCase();
  if (!normalized) {
    return 'limit';
  }
  if (normalized === 'mkt' || normalized.includes('market')) {
    return 'market';
  }
  if (normalized === 'stp' || normalized.includes('stop')) {
    return 'stop';
  }
  if (normalized === 'lmt' || normalized.includes('limit')) {
    return 'limit';
  }
  return 'limit';
};

const normalizeStatus = (value: string | null | undefined): OrderItem['status'] => {
  const normalized = value?.toString().trim().toLowerCase();
  switch (normalized) {
    case 'filled':
    case 'executed':
    case 'done':
      return 'filled';
    case 'cancelled':
    case 'canceled':
    case 'cancelled - unfilled':
    case 'cancelled - filled':
    case 'cancelled - partial':
      return 'cancelled';
    case 'rejected':
    case 'declined':
      return 'rejected';
    case 'pending':
    case 'submitted':
    case 'pre-submitted':
      return 'pending';
    default:
      return 'working';
  }
};

const resolveSource = (payload: OrderRecordPayload): string => {
  const normalize = (value: unknown): string | null => {
    if (typeof value !== 'string') {
      return null;
    }
    const text = value.trim();
    return text.length > 0 ? text : null;
  };

  const explicitSource = normalize(payload.source);
  if (explicitSource) {
    return explicitSource;
  }

  const metadataSource =
    typeof payload.metadata === 'object' && payload.metadata
      ? normalize((payload.metadata as Record<string, unknown>).source)
      : null;
  if (metadataSource) {
    return metadataSource;
  }

  const strategyName = normalize(payload.strategy_name);
  if (strategyName) {
    return strategyName;
  }
  const strategy = normalize(payload.strategy);
  if (strategy) {
    return strategy;
  }

  const orderSource = normalize(payload.order_source);
  if (orderSource) {
    return orderSource;
  }

  return '—';
};

const resolveTimestamp = (payload: OrderRecordPayload): string => {
  const candidates = [payload.timestamp, payload.updated_at, payload.created_at];
  for (const entry of candidates) {
    if (entry && typeof entry === 'string' && entry.trim()) {
      return entry;
    }
  }
  return new Date().toISOString();
};

const resolvePrice = (payload: OrderRecordPayload): number | undefined => {
  const candidates = [payload.price, payload.limit_price, payload.stop_price];
  for (const entry of candidates) {
    if (entry === null || entry === undefined) {
      continue;
    }
    const number = toNumber(entry);
    if (number !== 0 || entry === 0 || entry === '0') {
      return number;
    }
  }
  return undefined;
};

const mapOrderSideToPayload = (side: CreateOrderRequest['side']): 'BUY' | 'SELL' => {
  return side === 'sell' ? 'SELL' : 'BUY';
};

const mapOrderTypeToPayload = (type: CreateOrderRequest['type']): 'MKT' | 'LMT' | 'STP' => {
  switch (type) {
    case 'market':
      return 'MKT';
    case 'stop':
      return 'STP';
    case 'limit':
    default:
      return 'LMT';
  }
};

const normalizeSecTypeForOrder = (secType?: string | null): string => {
  const text = typeof secType === 'string' ? secType.trim().toUpperCase() : '';
  return text || 'STK';
};

export const mapOrderRecord = (payload: OrderRecordPayload): OrderItem => ({
  id: payload.id !== undefined && payload.id !== null ? String(payload.id) : '—',
  symbol: payload.symbol ?? '—',
  side: normalizeSide(payload.side),
  type: normalizeType(payload.order_type ?? payload.type ?? null),
  quantity: toNumber(payload.quantity),
  filled: toNumber(payload.filled_quantity ?? payload.filled ?? 0),
  price: resolvePrice(payload),
  status: normalizeStatus(payload.status),
  source: resolveSource(payload),
  updatedAt: resolveTimestamp(payload),
  ruleId: payload.rule_id ?? null
});

const resolveIdentifier = (payload: OrderEventPayload): string | null => {
  const candidates = [payload.id, payload.order_id, payload.client_order_id, payload.ib_order_id];
  for (const candidate of candidates) {
    if (candidate === undefined || candidate === null) {
      continue;
    }
    const text = String(candidate).trim();
    if (text) {
      return text;
    }
  }
  return null;
};

export const mapOrderEventToChanges = (
  payload: OrderEventPayload
): { id: string; changes: Partial<OrderItem> } | null => {
  const identifier = resolveIdentifier(payload);
  if (!identifier) {
    return null;
  }

  const changes: Partial<OrderItem> = {};

  if (payload.symbol !== undefined && payload.symbol !== null) {
    changes.symbol = String(payload.symbol);
  }
  if (payload.side !== undefined) {
    changes.side = normalizeSide(payload.side);
  }
  const typeSource = payload.order_type ?? payload.type ?? null;
  if (typeSource !== null && typeSource !== undefined) {
    changes.type = normalizeType(typeSource);
  }
  if (payload.quantity !== undefined && payload.quantity !== null) {
    changes.quantity = toNumber(payload.quantity);
  }
  if (payload.filled_quantity !== undefined || payload.filled !== undefined) {
    const filledValue = payload.filled_quantity ?? payload.filled ?? 0;
    changes.filled = toNumber(filledValue);
  }
  if (payload.status !== undefined && payload.status !== null) {
    changes.status = normalizeStatus(payload.status);
  }
  const price = resolvePrice(payload);
  if (price !== undefined) {
    changes.price = price;
  }
  if (
    payload.order_source !== undefined ||
    payload.source !== undefined ||
    payload.strategy_name !== undefined ||
    payload.strategy !== undefined ||
    payload.metadata !== undefined
  ) {
    changes.source = resolveSource(payload);
  }
  if (payload.timestamp || payload.updated_at || payload.created_at) {
    changes.updatedAt = resolveTimestamp(payload);
  }

  return { id: identifier, changes };
};

export const listOrders = async (
  token: string,
  params: OrderListParams = {}
): Promise<OrderListResult> => {
  const searchParams = new URLSearchParams();
  if (params.page) {
    searchParams.set('page', params.page.toString());
  }
  if (params.pageSize) {
    searchParams.set('page_size', params.pageSize.toString());
  }
  if (params.symbol) {
    searchParams.set('symbol', params.symbol);
  }
  if (params.status && params.status.length) {
    for (const value of params.status) {
      searchParams.append('status', value);
    }
  }
  if (params.strategy) {
    searchParams.set('strategy', params.strategy);
  }
  if (params.source) {
    searchParams.set('source', params.source);
  }
  if (params.account) {
    searchParams.set('account', params.account);
  }
  if (params.start) {
    searchParams.set('start', params.start);
  }
  if (params.end) {
    searchParams.set('end', params.end);
  }
  if (params.includeDeleted) {
    searchParams.set('include_deleted', 'true');
  }
  if (params.ruleId) {
    searchParams.set('rule_id', params.ruleId);
  }

  const query = searchParams.toString();
  const endpoint = query ? `/orders?${query}` : '/orders';
  const payload = await requestJson<OrderListResponsePayload>(endpoint, token, {
    method: 'GET'
  });

  const items = Array.isArray(payload.items) ? payload.items.map(mapOrderRecord) : [];
  return {
    items,
    total: typeof payload.total === 'number' ? payload.total : items.length,
    page: typeof payload.page === 'number' ? payload.page : 1,
    pageSize: typeof payload.page_size === 'number' ? payload.page_size : items.length,
    hasNext: Boolean(payload.has_next)
  };
};

export const cancelOrder = async (
  token: string,
  orderId: string | number,
  options: { reason?: string } = {}
): Promise<OrderItem> => {
  const searchParams = new URLSearchParams();
  if (options.reason) {
    searchParams.set('reason', options.reason);
  }
  const query = searchParams.toString();
  const endpoint = query ? `/orders/${orderId}?${query}` : `/orders/${orderId}`;
  const payload = await requestJson<OrderResponsePayload>(endpoint, token, {
    method: 'DELETE'
  });
  if (!payload || typeof payload !== 'object' || !payload.order) {
    throw new OrdersApiError('订单服务返回的结构异常');
  }
  return mapOrderRecord(payload.order);
};

export const cancelAllOrders = async (
  token: string,
  options: { reason?: string } = {}
): Promise<CancelAllOrdersResponse> => {
  const init: RequestInit = { method: 'POST' };
  if (options.reason) {
    init.body = JSON.stringify({ reason: options.reason });
  }
  return requestJson<CancelAllOrdersResponse>('/orders/cancel_all', token, init);
};

export const createOrder = async (
  token: string,
  payload: CreateOrderRequest
): Promise<OrderItem> => {
  const body: Record<string, unknown> = {
    symbol: payload.symbol,
    side: mapOrderSideToPayload(payload.side),
    quantity: payload.quantity
  };

  const orderType = mapOrderTypeToPayload(payload.type);
  body.type = orderType;
  body.order_type = orderType;

  body.sec_type = normalizeSecTypeForOrder(payload.secType);

  if (payload.price !== undefined && payload.price !== null && Number.isFinite(payload.price)) {
    body.price = payload.price;
  }
  if (payload.stopPrice !== undefined && payload.stopPrice !== null && Number.isFinite(payload.stopPrice)) {
    body.stop_price = payload.stopPrice;
  }
  if (payload.timeInForce) {
    body.time_in_force = payload.timeInForce;
  }
  if (payload.destination) {
    body.destination = payload.destination;
  }
  if (payload.transmit !== undefined) {
    body.transmit = payload.transmit;
  }
  if (payload.tag) {
    body.tag = payload.tag;
  }
  if (payload.comment) {
    body.comment = payload.comment;
  }

  const response = await requestJson<OrderResponsePayload>(
    '/orders',
    token,
    {
      method: 'POST',
      body: JSON.stringify(body)
    },
    { errorMessage: '下单失败' }
  );

  if (!response || typeof response !== 'object' || !response.order) {
    throw new OrdersApiError('订单服务返回的结构异常');
  }

  return mapOrderRecord(response.order);
};

const ensureOrderResponse = (response: OrderResponsePayload | null | undefined): OrderItem => {
  if (!response || typeof response !== 'object' || !response.order) {
    throw new OrdersApiError('订单服务返回的结构异常');
  }
  return mapOrderRecord(response.order);
};

export const closePosition = async (token: string, symbol: string): Promise<OrderItem> => {
  const response = await requestJson<OrderResponsePayload>(
    '/orders/close_position',
    token,
    {
      method: 'POST',
      body: JSON.stringify({ symbol })
    },
    { errorMessage: '平仓失败' }
  );

  return ensureOrderResponse(response);
};

export const reversePosition = async (token: string, symbol: string): Promise<OrderItem> => {
  const response = await requestJson<OrderResponsePayload>(
    '/orders/reverse_position',
    token,
    {
      method: 'POST',
      body: JSON.stringify({ symbol })
    },
    { errorMessage: '反向下单失败' }
  );

  return ensureOrderResponse(response);
};
