import type { OrderItem } from '@features/dashboard/types';

const normaliseOrderTag = (value: string | null | undefined): string | null => {
  if (!value) {
    return null;
  }
  const text = value.trim();
  if (!text) {
    return null;
  }
  if (text === 'reverse-position') {
    return 'reverse order';
  }
  if (text === 'close-position') {
    return 'close order';
  }
  return text;
};

export const resolveOrderSourceLabel = (order: OrderItem): string => {
  const candidates = [order.orderSource, order.source];
  for (const candidate of candidates) {
    const label = normaliseOrderTag(candidate);
    if (label) {
      return label;
    }
  }
  return '—';
};

export const resolveOrderStrategyLabel = (order: OrderItem): string => {
  const candidates = [
    order.strategyName,
    order.strategy,
    order.ruleId,
    order.source,
    order.orderSource
  ];
  for (const candidate of candidates) {
    const label = normaliseOrderTag(candidate);
    if (label) {
      return label;
    }
  }
  return '—';
};
