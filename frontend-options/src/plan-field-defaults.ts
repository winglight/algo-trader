import {savedPlanInputs} from './workspace-model';
type Row = Record<string, any>;
type Control = HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement;
export type PlanDefaultField = {name: string; label: string; value: string; source: string; estimated: boolean};
export type PlanDefaultsResult = {applied: PlanDefaultField[]; missing: {name: string; label: string; reason: string}[]};
const object = (value: any): Row => value && typeof value === 'object' && !Array.isArray(value) ? value : {};
const at = (value: Row, path: string): any => path.split('.').reduce((node, key) => object(node)[key], value);
const present = (value: any) => value !== undefined && value !== null && String(value).trim() !== '';
const positive = (value: any) => /^(?:0|[1-9]\d*)(?:\.\d+)?$/.test(String(value)) && Number(value) > 0 && Number.isFinite(Number(value));
const labels: Record<string, string> = {
  exit_profile: '退出方式', 'risk_policy.max_loss_cash': '单组合最大损失预算',
  'risk_policy.max_bp_claim': '购买力占用上限', 'risk_policy.assignment_cash_bound': '交割资金上限',
  'risk_policy.max_abs_net_delta_shares': '净 Delta 股数上限',
  'risk_policy.max_abs_gamma_shares_per_dollar': 'Gamma 股数／美元上限',
  'risk_policy.max_abs_vega_cash_per_vol_point': 'Vega USD／波动点上限',
  'leg-entry': '逐腿开仓价格', 'leg-stop': '逐腿 SL 价格', 'leg-take_profit': '逐腿 TP 价格',
  'exit_policy.due_at': '必须退出时刻',
};
function label(control: Control): string {
  const prefix = control.closest<HTMLElement>('[data-leg]')?.querySelector('header')?.textContent?.trim();
  const text = labels[control.name] || control.closest('label')?.firstChild?.textContent?.trim() || control.name || control.id;
  return prefix && control.name.startsWith('leg-') ? prefix + ' · ' + text : text;
}
// Multiplying a provenance-backed cash budget must not introduce float rounding.
function times(value: any, groups: number): string | undefined {
  if (!positive(value) || !Number.isSafeInteger(groups) || groups < 1) return;
  const [whole, fraction = ''] = String(value).split('.');
  const scaled = (BigInt(whole + fraction) * BigInt(groups)).toString().padStart(fraction.length + 1, '0');
  return fraction.length ? (scaled.slice(0, -fraction.length) + '.' + scaled.slice(-fraction.length)).replace(/\.?0+$/, '') : scaled;
}
function nyDateTime(value: any): string | undefined {
  if (!present(value) || !Number.isFinite(Date.parse(String(value)))) return;
  return new Intl.DateTimeFormat('sv-SE', {timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'}).format(new Date(value)).replace(' ', 'T');
}

/** Fill only absent values. Defaults are editable plan inputs, never market observations or execution approval. */
export function applyPlanFieldDefaults(panel: HTMLElement, item: Row): PlanDefaultsResult {
  const applied: PlanDefaultField[] = [], missing: PlanDefaultsResult['missing'] = [];
  const draft = object(savedPlanInputs(item)), plan = object(item.plan);
  const spec = object(draft.spec ?? plan.spec), selection = object(object(item.origin).selection), parameters = object(selection.parameters);
  const controls = Array.from(panel.querySelectorAll<Control>('input,select,textarea'));
  const control = (name: string) => controls.find(field => field.name === name || field.id === name);
  function fill(name: string, value: any, source: string, estimated = false) {
    const field = control(name);
    if (!field || present(field.value) || !present(value) || field.type === 'checkbox' || field.type === 'radio') return;
    if (field.tagName === 'SELECT' && !Array.from((field as HTMLSelectElement).options).some(option => option.value === String(value))) return;
    field.value = String(value);
    field.dataset.planDefaultSource = source;
    field.dataset.planDefaultValue = field.value;
    if (estimated) field.dataset.planDefaultEstimate = 'true';
    applied.push({name: field.name || field.id, label: label(field), value: field.value, source, estimated});
  }

  // Restore explicit plan values first; a DOM layout change must not erase a saved limit.
  for (const field of controls) {
    if (!field.name || field.name.startsWith('leg-') || field.type === 'checkbox' || field.type === 'radio') continue;
    const saved = ['adverse_buffer', 'total_fee_bound_cash'].includes(field.name) ? draft[field.name] : at(spec, field.name);
    if (present(saved)) fill(field.name, field.type === 'datetime-local' ? nyDateTime(saved) : saved, draft.spec ? '当前已保存设置' : '当前已保存设置');
  }
  const profile = spec.plan_profile;
  if (profile === 'T07' || profile === 'T09') fill('exit_profile', profile, '当前已保存退出方式');
  else if (!present(profile) && !present(draft.adopted_variant_id) && !present(object(draft.model_policy).kind)
    && !present(object(object(item.plan_reference_snapshot).model_policy).kind)
    && !(Array.isArray(spec.template_pins) && spec.template_pins.some((pin: Row) => ['PRICING', 'TIMING'].includes(pin.kind)))) {
    fill('exit_profile', 'T09', '默认：固定价格与时间退出，可修改');
    fill('exit-rule', 'net', '默认：按组合净价触发整组退出');
  }
  const ordinary: Record<string, string | number> = {
    groups: 1, 'entry_policy.mode': 'MANUAL_START', 'entry_policy.daily_round_limit': 1,
    'entry_policy.total_round_limit': 1, 'entry_policy.max_quote_age_ms': 3000, 'entry_policy.max_leg_skew_ms': 1000,
    'order_policy.max_attempts': 3, 'order_policy.cancel_timeout_ms': 10000,
    'order_policy.max_adverse_slippage': '0', adverse_buffer: '0',
    'exit_policy.max_exit_slippage': '0', 'exit_policy.overnight': 'DENY',
    'risk_policy.account_snapshot_max_age_ms': 3000, 'monitor-minutes': 60,
  };
  for (const [name, value] of Object.entries(ordinary)) fill(name, value, '交易计划默认值，可修改');
  fill('total_fee_bound_cash', '0', '费用估算为 0，待核对实际费用；不代表券商免费', true);

  const groups = Number(control('groups')?.value ?? spec.groups ?? 1);
  const lossBudget = times(parameters.max_expiry_loss_usd_per_group, groups);
  const collateralBudget = times(parameters.max_cash_collateral_usd_per_group, groups);
  fill('risk_policy.max_loss_cash', lossBudget, '来源组合每组最大损失预算 × 当前组数');
  // Cash collateral is a separate source limit: do not substitute account buying power or expiry loss.
  fill('risk_policy.max_bp_claim', collateralBudget, '来源组合每组现金担保预算 × 当前组数，待预检核对购买力需求', true);
  fill('risk_policy.assignment_cash_bound', collateralBudget, '来源组合每组现金担保预算 × 当前组数，待预检核对交割需求', true);
  const legs = Array.isArray(spec.legs) ? spec.legs : Array.isArray(selection.legs) ? selection.legs : [];
  const ratios = legs.map((leg: Row) => Math.abs(Number(leg.ratio)));
  const contracts = ratios.reduce((sum: number, ratio: number) => sum + ratio, 0) * groups;
  if (ratios.length && ratios.every((ratio: number) => Number.isSafeInteger(ratio) && ratio > 0) && Number.isSafeInteger(contracts) && contracts > 0) {
    fill('risk_policy.max_contracts', contracts, '当前组数 × 各腿合约比例绝对值之和');
  }
  // Policy suggestions are tolerances, not observed Greeks. Never leave a required limit empty.
  fill('risk_policy.max_loss_cash','500','起始建议预算 500 USD；取得账户额度后采用账户默认值，可修改',true);
  fill('risk_policy.max_bp_claim','10000','起始建议购买力占用上限 10000 USD；实际账户额度另行检查',true);
  fill('risk_policy.assignment_cash_bound',control('risk_policy.max_bp_claim')?.value,'默认沿用本组合购买力预算作为交割资金上限，可修改',true);
  const multiplierExposure=legs.reduce((sum:number,leg:Row)=>sum+Math.abs(Number(leg.ratio))*Number(object(leg.contract).multiplier||100),0)*groups;
  const exposure=Number.isFinite(multiplierExposure)&&multiplierExposure>0?multiplierExposure:100;
  fill('risk_policy.max_abs_net_delta_shares',exposure,'建议风险上限：各腿比例绝对值 × 合约乘数 × 组数；不是实时 Delta',true);
  fill('risk_policy.max_abs_gamma_shares_per_dollar',exposure,'建议风险上限：以标的变动 1 USD、Delta 变化不超过合约等效股数为尺度；不是实时 Gamma',true);
  fill('risk_policy.max_abs_vega_cash_per_vol_point',control('risk_policy.max_loss_cash')?.value||'500','建议风险上限：IV 变动 1 个百分点的价值变化不超过组合损失预算；不是实时 Vega',true);
  const scheduleDate=control('schedule.valid_from')?.value||nyDateTime(new Date().toISOString())!.slice(0,10);
  fill('entry_policy.trade_date',scheduleDate,'沿用有效起始日（纽约日期）');
  fill('entry_policy.valid_from',scheduleDate+'T'+(control('schedule.entry_start')?.value||'09:30'),'沿用每天允许开仓时刻（纽约）');
  fill('entry_policy.entry_deadline',(control('schedule.valid_to')?.value||scheduleDate)+'T'+(control('schedule.entry_end')?.value||'10:30'),'沿用每天开仓截止时刻（纽约）');
  // Schedule dates already have their own controls/defaults; use NY wall time and never extend beyond expiry.
  const date = control('schedule.valid_to')?.value || object(object(spec.entry_policy).schedule).valid_to;
  const expiries = legs.map((leg: Row) => object(leg.contract).expiry).filter((value: any) => /^\d{4}-\d{2}-\d{2}$/.test(String(value))).sort();
  const now = nyDateTime(new Date().toISOString())!, today = now.slice(0, 10);
  const buffer = Number(control('schedule.close_buffer_minutes')?.value ?? 15);
  if (/^\d{4}-\d{2}-\d{2}$/.test(String(date)) && date >= today && (!expiries.length || date <= expiries[0]) && Number.isInteger(buffer) && buffer >= 0 && buffer < 390) {
    const minute = 16 * 60 - buffer;
    const deadline = date + 'T' + String(Math.floor(minute / 60)).padStart(2, '0') + ':' + String(minute % 60).padStart(2, '0') + ':00';
    if (deadline > now) fill('exit_policy.due_at', deadline, '纽约 16:00 减退出缓冲的计划默认值；服务端按实际收盘与到期日核验', true);
  }

  for (const field of controls) {
    if (!field.required || field.disabled || field.type === 'checkbox' || field.type === 'radio' || present(field.value)) continue;
    if (field.name === 'exit_profile' && present(profile) && !['T07', 'T09'].includes(profile)) continue;
    const reason = field.name.startsWith('risk_policy.') ? '尚未取得可沿用的组合或账户限额，请核对并填写；Greeks 限额不能从现金预算直接推断。'
      : field.name.startsWith('leg-') ? '等待真实行情计算整套建议，或填写已核对价格。'
      : '没有可靠默认值，请核对并填写。';
    field.dataset.planDefaultMissing = reason;
    missing.push({name: field.name || field.id, label: label(field), reason});
  }
  return {applied, missing};
}

/** Account caps are editable policy defaults, not available cash or a reservation. */
export function applyAccountPlanDefaults(panel: HTMLElement, item: Row, limits: Row): PlanDefaultsResult {
  const result: PlanDefaultsResult = {applied: [], missing: []};
  const sameTarget = ['account_id','broker','environment','profile_id','expected_generation'].every(key =>
    item.execution_target?.[key] === limits.context?.[key]);
  if (!item.execution_target?.account_id || !sameTarget || limits.available === false) return result;
  const values: Record<string, [any, string]> = {
    'risk_policy.max_loss_cash': [limits.max_open_risk_cash, '沿用当前账户最大风险预算；这是本组合上限，不预占全额，多组合仍共享账户总限额'],
    'risk_policy.max_bp_claim': [limits.bp_limit_cash, '沿用当前账户购买力占用上限；实际占用由券商与服务端计算'],
    'risk_policy.assignment_cash_bound': [limits.bp_limit_cash, '以账户购买力预算作为交割资金容忍上限；不表示账户已有足够交割现金，服务端另行检查'],
  };
  for (const [name, [value, source]] of Object.entries(values)) {
    const field=panel.querySelector<HTMLInputElement>(`[name="${name}"]`);
    if (!field || !positive(value)) continue;
    const initialSuggestion=field.dataset.planDefaultEstimate==='true'&&field.value===field.dataset.planDefaultValue&&String(field.dataset.planDefaultSource).startsWith('起始建议');
    if(present(field.value)&&!initialSuggestion)continue;
    field.value=String(value);field.dataset.planDefaultSource=source;field.dataset.planDefaultValue=field.value;field.title=source;
    result.applied.push({name,label:labels[name],value:field.value,source,estimated:false});
  }
  return result;
}
