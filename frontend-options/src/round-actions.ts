import {ApiError, request, sessionSubject} from './api';

type Row = Record<string, unknown>;
const row = (value: unknown): Row => value && typeof value === 'object' && !Array.isArray(value) ? value as Row : {};
const rows = (value: unknown): Row[] => Array.isArray(value) ? value.map(row) : [];
const labels: Record<string, string> = {carry:'批准本次隔夜', cancel: '取消剩余入场并退出本轮', close: '请求平仓', tighten: '收紧止损保护', reprice: '修改委托价格'};
const phases: Record<string, string> = {PENDING: '已受理，等待处理', CANCEL_REQUESTED: '撤单处理中', SUCCEEDED: '指令已处理', FAILED: '指令处理失败'};

export function roundActions() {
  return '<section class="actions" id="round-controls"></section>';
}

export function bindRoundActions(initial: Row, signal: AbortSignal, esc: (value: unknown) => string,
  onError: (error: unknown) => void, onDirty: () => void, host?: HTMLElement) {
  const panel = host ?? document.querySelector<HTMLElement>('#detail')!;
  const container = panel.querySelector<HTMLElement>('#round-controls')!;
  const path = '/rounds/' + encodeURIComponent(String(initial.round_id));
  const receiptKey = 'ati.options.control.' + JSON.stringify([sessionSubject(), initial.round_id]);
  let current = initial, busy = false, needsRefresh = false, writer: Row | null = null;
  let receiptId = sessionStorage.getItem(receiptKey), message = '';
  const active = () => !signal.aborted && panel.isConnected && !panel.hidden && (host ? panel.dataset.roundId === initial.round_id : panel.dataset.object === initial.round_id);
  const capture = () => {
    const form = container.querySelector<HTMLFormElement>('#round-action-form');
    return form ? Object.fromEntries(new FormData(form).entries()) : {};
  };
  async function refresh(values: Record<string, FormDataEntryValue>) {
    const result = await request<Row>(path + '/control-context', signal);
    if (!active()) return;
    current = result; needsRefresh = false;
    render(values);
  }
  async function run(action: () => Promise<void>, values = capture()) {
    if (busy) return;
    busy = true;
    const controls = Array.from(container.querySelectorAll<HTMLInputElement | HTMLButtonElement | HTMLSelectElement>('input,button,select'))
      .map(control => [control, control.disabled] as const);
    controls.forEach(([control]) => control.disabled = true);
    try { await action(); }
    catch (error) {
      if (active()) {
        onError(error);
        if (error instanceof ApiError && error.status === 409) {
          try { await refresh(values); message = '状态已变化，已保留输入并读取最新版本，请核对后重新提交。'; }
          catch (refreshError) { onError(refreshError); }
        }
      }
    } finally {
      busy = false;
      if (active()) {
        controls.forEach(([control, disabled]) => control.disabled = disabled);
        const notice = container.querySelector('#round-action-result');
        if (notice) notice.textContent = message;
      }
    }
  }
  function recordReceipt(receipt: Row) {
    receiptId = String(receipt.resource_id);
    sessionStorage.setItem(receiptKey, receiptId);
    message = '请求已受理。委托终态与持仓是否结束，以轮次和对账结果为准。';
    needsRefresh = true;
    writer = null;
  }
  function render(values: Record<string, FormDataEntryValue> = {}) {
    const context = row(current.control_context), requests = row(context.requests), groups = rows(context.reprice_groups);
    const actions = [...Object.keys(requests).filter(action=>action!=='revise-prices'), ...(groups.length ? ['reprice'] : [])];
    const exit=row(context.exit_policy),rule=row(exit.rule),mode=String(rule.mode||'net'),legs=rows(rule.leg_prices);
    const modes=mode==='net'?['net','trailNet']:mode==='any'?['any','trailLeg']:[mode];
    const action = actions.includes(String(values.action)) ? String(values.action) : actions[0];
    container.innerHTML = `<h3>本轮交易控制</h3><p>保护版本 ${esc(context.protection_version)} · 当前有符号止损 ${esc(context.effective_stop_value)} · 行情观察时刻 ${esc(context.observed_at)}</p>
      <button type="button" id="refresh-controls">读取最新保护和委托</button>
      ${exit.overnight==='REVIEW_DAILY'?`<section class="overnight-review"><button type="button" id="review-overnight">计算本次隔夜压力情景</button><p>当前最晚退出：${esc(context.effective_due_at||exit.due_at)} · 每次隔夜单独确认</p>${context.overnight_review?`<p>额外压力损益最差 ${esc(row(context.overnight_review).worst_extra_pnl_cash)} USD · ${row(context.overnight_review).allowed?'可在下方批准本次隔夜':'不允许：'+esc(row(context.overnight_review).reasons)}</p><table><thead><tr><th>标的冲击 %</th><th>IV 点数</th><th>压力标的价</th><th>清算净价</th><th>额外损益 USD</th><th>含费用上限的总损益 USD</th></tr></thead><tbody>${rows(row(context.overnight_review).rows).map(v=>`<tr><td>${esc(v.spot_shock_percent)}</td><td>${esc(v.iv_shift_points)}</td><td>${esc(v.underlying_price)}</td><td>${esc(v.liquidation_value)}</td><td>${esc(v.extra_pnl_cash)}</td><td>${esc(v.total_pnl_cash??'—')}</td></tr>`).join('')}</tbody></table><p class="section-note">模型情景采样，不代表概率或实际损失上限。总损益使用实际入场均价与已确认费用上限；缺少证据时显示空值。</p>`:''}</section>`:''}
      ${context.cancel_pending ? '<p>本轮取消请求处理中，等待撤单及实际持仓对账。</p>' : ''}
      ${actions.length ? `<form id="round-action-form"><div class="form-grid">
        <label>操作<select name="action">${actions.map(value => `<option value="${value}" ${action === value ? 'selected' : ''}>${labels[value]}</option>`).join('')}</select></label>
        <label>操作原因<input name="reason" required maxlength="1000" value="${esc(values.reason ?? '')}"></label>
        <label data-for="close">平仓组数（留空表示本轮全部）<input name="requested_groups" type="number" min="1" step="1" value="${esc(values.requested_groups ?? '')}"></label>
        <label data-for="tighten">新的有符号止损值<input name="new_stop_value" inputmode="decimal" value="${esc(values.new_stop_value ?? context.effective_stop_value ?? '')}"></label>
        ${legs.length?`<div data-for="tighten"><label>本轮退出规则<select name="exit_mode">${modes.map(v=>`<option value="${v}" ${String(values.exit_mode??mode)===v?'selected':''}>${({net:'组合固定 SL / TP',any:'逐腿固定 SL / TP',trailNet:'组合净值跟随',trailLeg:'逐腿 Bid / Ask 跟随',trailSpot:'底层跟随'} as Record<string,string>)[v]}</option>`).join('')}</select></label><label>固定跟随距离<input name="exit_distance" value="${esc(values.exit_distance??exit.trailing_distance??'0.3')}"></label><label><input type="checkbox" name="exit_keep_tp" ${values.exit_keep_tp||rule.keep_take_profit?'checked':''}>保留固定组合 TP</label><label>固定组合 TP<input name="exit_tp" value="${esc(values.exit_tp??exit.take_profit_value??'')}"></label>${legs.map((leg,i)=>`<label>L${i+1} 当前 SL ${esc(row(context.leg_stops)[String(leg.leg_id)]??leg.stop)}<input name="stop_${i}" value="${esc(values['stop_'+i]??row(context.leg_stops)[String(leg.leg_id)]??leg.stop)}"></label>`).join('')}${mode==='trailSpot'?`<label>底层当前 SL<input name="spot_stop" value="${esc(values.spot_stop??context.underlying_stop??rule.underlying_stop)}"></label>`:''}</div>`:''}
        <label data-for="reprice">委托<select name="group_id">${groups.map(group => `<option value="${esc(group.group_id)}" ${values.group_id === group.group_id ? 'selected' : ''}>${group.action === 'OPEN' ? '开仓' : '平仓'} · ${esc(group.signed_limit)} · ${esc(group.group_id)}</option>`).join('')}</select></label>
        <label data-for="reprice">新的有符号净限价<input name="new_signed_limit" inputmode="decimal" value="${esc(values.new_signed_limit ?? '')}"></label>
      </div><p id="action-explanation"></p><button ${needsRefresh ? 'disabled' : ''}>提交此操作</button></form>` : '<p>当前没有可提交的常规操作。</p>'}
      <div class="control-receipt">${receiptId ? `<p class="mono">最近控制指令 ${esc(receiptId)}</p><button type="button" id="read-control-receipt">读取操作结果</button><div id="control-receipt-result"></div>` : ''}</div>
      ${context.writer_available ? '<button type="button" id="open-emergency">查看紧急接管</button><section id="emergency-panel" hidden></section>' : ''}
      <div id="round-action-result" role="status">${esc(message)}</div>`;
    const form = container.querySelector<HTMLFormElement>('#round-action-form');
    const changeAction = () => {
      if (!form) return;
      const selected = form.querySelector<HTMLSelectElement>('[name="action"]')!.value;
      form.querySelectorAll<HTMLElement>('[data-for]').forEach(element => { element.hidden = element.dataset.for !== selected; });
      form.querySelector<HTMLInputElement>('[name="new_stop_value"]')!.required = selected === 'tighten';
      form.querySelector<HTMLInputElement>('[name="new_signed_limit"]')!.required = selected === 'reprice';
      container.querySelector('#action-explanation')!.textContent = selected === 'cancel'
        ? '停止本轮剩余入场，并按实际持仓协调退出。请求受理不代表已经撤单或平仓。'
        : selected === 'reprice' ? '先撤单并核对终态，再按剩余数量重新委托；未知提交状态不能重发。'
        : selected === 'tighten' ? '止损只能收紧，是否符合当前保护状态由服务端核对。'
        : '提交平仓意图，由已有保护服务按实际归属持仓执行。';
    };
    container.querySelector('#review-overnight')?.addEventListener('click',()=>void run(async()=>{
      const result=await request<Row>(path+'/overnight-review',signal,{});
      if(active()){current=result;needsRefresh=false;render();}
    }));
    changeAction();
    form?.querySelector('[name="action"]')?.addEventListener('change', changeAction);
    form?.addEventListener('input', onDirty);
    form?.addEventListener('submit', event => {
      event.preventDefault(); if (busy || needsRefresh) return;
      const values = capture(), selected = String(values.action), reason = String(values.reason ?? '').trim();
      const group = groups.find(value => value.group_id === values.group_id);
      const base = selected === 'reprice' ? row(group?.request) : row(requests[selected]);
      const body: Row = {...base, reason};
      if (selected === 'close') body.requested_groups = values.requested_groups ? Number(values.requested_groups) : null;
      if (selected === 'tighten') {
        body.new_stop_value = String(values.new_stop_value);
        if(legs.length){const nextMode=String(values.exit_mode),trailing=nextMode.startsWith('trail');
          body.exit_policy={...exit,initial_stop_value:body.new_stop_value,take_profit_value:String(values.exit_tp||'')||null,trailing_enabled:trailing,
            trailing_activation_profit:trailing?'0':null,trailing_distance:trailing?String(values.exit_distance):null,
            rule:{...rule,mode:nextMode,keep_take_profit:!!values.exit_keep_tp,underlying_stop:mode==='trailSpot'?String(values.spot_stop):rule.underlying_stop,
              leg_prices:legs.map((leg,i)=>({...leg,stop:String(values['stop_'+i])}))}};
        }
      }
      if (selected === 'reprice') body.new_signed_limit = String(values.new_signed_limit);
      if (!reason || !base.context) { onError(new Error('请选择当前可用的操作并填写原因。')); return; }
      void run(async () => {
        const receipt = await request<Row>(path + '/' + selected, signal, body);
        if (!active()) return;
        if (selected === 'cancel') { message = '本轮取消请求已受理，等待撤单和实际持仓对账。'; needsRefresh = true; }
        else recordReceipt(receipt);
        render(values);
      }, values);
    });
    container.querySelector('#refresh-controls')?.addEventListener('click', () => {
      const values = capture(); void run(() => refresh(values), values);
    });
    container.querySelector('#read-control-receipt')?.addEventListener('click', () => void run(async () => {
      const receipt = await request<Row>('/controls/' + encodeURIComponent(receiptId!), signal);
      if (active()) container.querySelector('#control-receipt-result')!.textContent = (phases[String(receipt.phase)] || String(receipt.phase))
        + (Array.isArray(receipt.reasons) && receipt.reasons.length ? ' · ' + receipt.reasons.join('、') : '')
        + '。实际委托及持仓状态仍以轮次为准。';
    }));
    container.querySelector('#open-emergency')?.addEventListener('click', () => void run(loadWriter));
  }
  async function loadWriter() {
    const section = container.querySelector<HTMLElement>('#emergency-panel')!;
    section.hidden = false;
    section.textContent = '正在读取当前 writer…';
    writer = await request<Row>(path + '/writer', signal);
    if (!active()) return;
    const lease = row(writer.lease), emergency = row(writer.emergency);
    section.innerHTML = `<h4>紧急接管</h4><p>保护实例 ${esc(lease.guardian_instance_id)} · 租约到期 ${esc(lease.expires_at)} · 服务端时间 ${esc(writer.server_time)}</p>
      ${writer.emergency ? `<p>已有紧急处理状态：${esc(emergency.phase)}</p>` : ''}
      ${writer.takeover_allowed ? '<p>当前允许申请接管。接管后由 Orders 协调撤单、对账及减仓。</p>' : '<p>当前不可接管：保护租约仍有效、已有接管操作，或轮次已结束。</p>'}
      <form id="emergency-form"><label>紧急接管原因<input name="emergency_reason" required maxlength="1000"></label>
      <label class="check"><input name="confirmed" type="checkbox" required>我确认由紧急处置接管本轮退出</label>
      <button disabled>提交紧急接管</button></form>`;
    const form = section.querySelector<HTMLFormElement>('form')!;
    form.addEventListener('change', () => { form.querySelector<HTMLButtonElement>('button')!.disabled = !writer?.takeover_allowed || !form.querySelector<HTMLInputElement>('[name="confirmed"]')!.checked; });
    form.addEventListener('input', onDirty);
    form.addEventListener('submit', event => {
      event.preventDefault(); if (!writer?.takeover_allowed || busy) return;
      const data = new FormData(form), reason = String(data.get('emergency_reason') ?? '').trim();
      if (!reason || !data.has('confirmed')) { onError(new Error('请填写原因并明确确认紧急接管。')); return; }
      const body = {...row(writer.control_request), reason, confirmed: true};
      void run(async () => { const receipt = await request<Row>(path + '/emergency-close', signal, body); if (active()) { recordReceipt(receipt); render(); } });
    });
  }
  render();
}
