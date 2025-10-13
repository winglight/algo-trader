import type {
  StrategyPerformancePoint,
  StrategyPnLCalendar
} from '@features/dashboard/types';

export type CalendarCell =
  | { type: 'empty' }
  | { type: 'day'; day: number; pnl: number | null };

export const buildSparklinePath = (data: StrategyPerformancePoint[]): string => {
  if (data.length === 0) {
    return '';
  }
  const values = data.map((point) => point.value);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const range = max - min || 1;
  return data
    .map((point, index) => {
      const x = (index / Math.max(data.length - 1, 1)) * 100;
      const normalized = (point.value - min) / range;
      const y = 100 - normalized * 100;
      return `${index === 0 ? 'M' : 'L'} ${x.toFixed(2)} ${y.toFixed(2)}`;
    })
    .join(' ');
};

export const buildMonthCells = (
  month: StrategyPnLCalendar['months'][number]
): CalendarCell[] => {
  const [yearRaw, monthRaw] = month.month.split('-');
  const year = Number(yearRaw);
  const monthIndex = Number(monthRaw) - 1;
  const firstDay = new Date(Date.UTC(year, monthIndex, 1));
  const totalDays = new Date(Date.UTC(year, monthIndex + 1, 0)).getUTCDate();
  const dayMap = new Map(month.days.map((day) => [day.date, day.pnl]));
  const cells: CalendarCell[] = [];
  const leading = firstDay.getUTCDay();
  for (let index = 0; index < leading; index += 1) {
    cells.push({ type: 'empty' });
  }
  for (let day = 1; day <= totalDays; day += 1) {
    const dateKey = `${month.month}-${String(day).padStart(2, '0')}`;
    const pnl = dayMap.has(dateKey) ? (dayMap.get(dateKey) as number) : null;
    cells.push({ type: 'day', day, pnl });
  }
  return cells;
};
