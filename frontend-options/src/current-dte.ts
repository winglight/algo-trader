import { dte } from './contract-labels';
/** Display only: current New York calendar DTE, never the research snapshot's DTE. */
export function currentDteLabel(legs: readonly { contract?: { expiry?: unknown } }[], now = new Date()): string {
  if (!legs.length) return '未知（缺少到期日）';
  const values = legs.map(leg => {
    const expiry = leg.contract?.expiry;
    // Do not silently normalize malformed dates such as February 30.
    if (typeof expiry !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(expiry)) return null;
    const parsed = new Date(expiry + 'T00:00:00Z');
    if (!Number.isFinite(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== expiry) return null;
    return dte(expiry, now);
  });
  if (values.some(value => value === null || !Number.isFinite(value))) return '未知（到期日不完整）';
  const days = values as number[], min = Math.min(...days), max = Math.max(...days);
  const range = min === max ? String(min) : `${min}～${max}`;
  return `${range} 天${max < 0 ? '（已到期）' : min < 0 ? '（部分已到期）' : min === 0 ? '（含今日到期）' : ''}`;
}

/** Refresh only the mounted display; never fetch or mutate trading parameters. */
export function bindCurrentDte(container: HTMLElement, legs: readonly { contract?: { expiry?: unknown } }[], signal: AbortSignal) {
  if (signal.aborted) return;
  const refresh = () => {
    const output = container.querySelector('[data-current-dte]');
    if (output) output.textContent = currentDteLabel(legs);
  };
  refresh();
  const timer = window.setInterval(refresh, 60_000);
  window.addEventListener('focus', refresh, { signal });
  document.addEventListener('visibilitychange', refresh, { signal });
  signal.addEventListener('abort', () => window.clearInterval(timer), { once: true });
}
