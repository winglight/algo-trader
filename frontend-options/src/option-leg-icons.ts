/** Read-only presentation metadata. Never count ratios, quantities, fills or groups. */
type Row = Record<string, unknown>;
type IconOptions = {compact?: boolean; name?: string; focusable?: boolean};
const row = (value: unknown): Row => value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Row : {};
const escape = (value: string) => value.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]!));
// The compiler's structure families, not template IDs. Keep aligned with Studio profileLegCounts.
const familyCounts: Record<string, number> = {LONG_CALL:1,LONG_PUT:1,CASH_SECURED_PUT:1,CALL_DEBIT_VERTICAL:2,PUT_DEBIT_VERTICAL:2,CALL_CREDIT_VERTICAL:2,PUT_CREDIT_VERTICAL:2,LONG_STRADDLE:2,LONG_STRANGLE:2,CALL_BUTTERFLY:3,IRON_CONDOR:4,IRON_BUTTERFLY:4};
export const optionLegLabel = (legs: unknown) => Array.isArray(legs) && legs.length ? `${legs.length} 条期权腿` : '期权腿数待确认';

/** Standard subtractive Roman numerals; keep the complete economic leg count. */
function romanLegCount(count: number): string {
  let remaining = count, result = '';
  for (const [value, symbol] of [[1000, 'M'], [900, 'CM'], [500, 'D'], [400, 'CD'], [100, 'C'], [90, 'XC'], [50, 'L'], [40, 'XL'], [10, 'X'], [9, 'IX'], [5, 'V'], [4, 'IV'], [1, 'I']] as const) {
    while (remaining >= value) { result += symbol; remaining -= value; }
  }
  return result;
}

function render(counts: number[] | null, following: boolean, options: IconOptions) {
  const labels = counts?.map(count => `${count} 条期权腿`) ?? [following ? '腿数随组合' : '期权腿数待确认'];
  const label = escape([options.name, labels.join(' / ')].filter(Boolean).join(' · '));
  return `<span class="option-leg-icons${options.compact?' option-leg-icons-compact':''}" role="img" aria-label="${label}" title="${label}"${options.focusable===false?'':' tabindex="0"'}>${counts?counts.map(count=>`<span class="option-leg-icon" aria-hidden="true"><span class="option-leg-roman">${romanLegCount(count)}</span></span>`).join(''):`<span class="option-leg-fallback" aria-hidden="true">${following?'随组合':'?'}</span>`}<span class="option-leg-tooltip" aria-hidden="true">${label}</span></span>`;
}
/** The caller selects the exact displayed version; empty/missing arrays stay unknown. */
export function optionLegIcons(legs: unknown, options: IconOptions = {}) { return render(Array.isArray(legs) && legs.length ? [legs.length] : null, false, options); }
/** Inbox summaries retain one economic leg count per original selection. */
export function optionLegCountIcons(counts: unknown, options: IconOptions = {}) {
  return render(Array.isArray(counts) && counts.length && counts.every(count=>Number.isSafeInteger(count) && count>0) ? counts : null, false, options);
}
/** List summaries may carry a fixed spec/leg_summary, but never borrow a newer draft. */
export function summaryLegs(value: unknown): unknown {
  const item=row(value), request=row(item.entry_request);
  if ('spec' in request) return row(request.spec).legs;
  if ('spec' in item) return row(item.spec).legs;
  if ('leg_summary' in item) return item.leg_summary;
  if ('trade_legs' in item) return item.trade_legs;
  if ('position_legs' in item) return item.position_legs;
  return undefined;
}
export function templateLegIcons(value: unknown, options: IconOptions = {}) {
  const item=row(value), definition=row(item.definition ?? value), selection=row(definition.selection_spec ?? definition);
  const families=item.structures ?? item.structure_families ?? selection.structure_generators;
  const names=Array.isArray(families)?families.map(value=>typeof value==='string'?value:String(row(value).family ?? '')):[];
  const counts=names.length && names.every(name=>Object.prototype.hasOwnProperty.call(familyCounts,name))?[...new Set(names.map(name=>familyCounts[name]))].sort((a,b)=>a-b):null;
  const kind=String(item.kind ?? definition.kind ?? '');
  return render(counts,!counts && ['PRICING','TIMING','EXIT','RISK','EXECUTION','EXPERIMENT_PROTOCOL'].includes(kind),options);
}
/** Events describe a single combination only for these explicit aggregate types. */
export function eventLegIcons(value: unknown, options: IconOptions = {}) {
  const item=row(value);
  return ['LocalBasket','ExecutionRound'].includes(String(item.aggregate_type)) ? optionLegIcons(undefined,{compact:true,...options}) : '';
}
