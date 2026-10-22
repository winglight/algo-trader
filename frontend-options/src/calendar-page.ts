import {optionLegIcons,summaryLegs} from './option-leg-icons';
import {optionLabel} from './contract-labels';
type Row = Record<string, unknown>;
const row = (value: unknown): Row => value && typeof value === 'object' ? value as Row : {};
const rows = (value: unknown): Row[] => Array.isArray(value) ? value.map(row) : [];
const sourceLabels: Record<string, string> = {ROUND: '本轮冻结计划', CONFIRMED: '已确认计划', DRAFT: '未确认草案', SELECTION: '已接受合约'};
const sessionFields: [string, string][] = [['session_open_at', '会话开市'], ['session_close_at', '会话收市'],
  ['broker_entry_cutoff_at', '券商入场截止'], ['broker_close_cutoff_at', '券商平仓截止'], ['exercise_cutoff_at', '行权截止']];
export function newYork(value: unknown) {
  if (typeof value !== 'string' || isNaN(Date.parse(value))) return '未知';
  return new Date(value).toLocaleString('zh-CN', {timeZone: 'America/New_York', hour12: false}) + ' ET';
}

export function calendarList(page: Row, esc: (value: unknown) => string) {
  const items = rows(page.items);
  return `<div class="summary-grid"><div><dt>列表读取时刻（纽约）</dt><strong class="calendar-clock">${esc(newYork(page.as_of))}</strong><small>America/New_York</small></div><div><dt>本页日历事项</dt><strong>${items.length}</strong><small>按明确时刻排序；日期事项列于其后</small></div><div><dt>仅有到期日期</dt><strong>${items.filter(item => item.kind === 'EXPIRY').length}</strong><small>不代表最后交易或结算时刻</small></div></div>
    ${items.length ? `<div class="table-wrap"><table><thead><tr><th>本地组合 / 账户</th><th>动作与来源</th><th>UTC 时刻</th><th>纽约时间 / 到期日期</th><th>隔夜政策</th><th>操作</th></tr></thead><tbody>${items.map(item => {
      const context = row(item.execution_target), date = item.kind === 'EXPIRY' ? item.expiry_date : item.trade_date;
      return `<tr><td><b>${esc(item.underlying)}</b>${optionLegIcons(summaryLegs(item))}<small>${esc(context.broker)} · ${esc(context.environment)} · ${esc(context.account_id)}</small><small class="mono">${esc(item.basket_id)}</small></td>
        <td><b>${esc(item.label)}</b><small>${esc(sourceLabels[String(item.source)] || item.source)}${item.plan_version ? ' · v' + esc(item.plan_version) : ''}</small></td><td>${item.at ? esc(item.at) : '未提供确切时刻'}</td>
        <td>${item.at ? esc(newYork(item.at)) : esc(item.expiry_date) + '<small>合约日期；时刻待券商确认</small>'}</td><td>${item.overnight === 'DENY' ? '禁止隔夜' : item.overnight === 'REVIEW_DAILY' ? '每日复核隔夜' : '尚未设定'}</td>
        <td>${item.source !== 'SELECTION' ? `<button data-calendar="${esc(item.basket_id)}" data-calendar-date="${esc(date)}">查看券商边界</button>` : ''}<a data-nav href="/options/${item.round_id ? 'rounds/' + encodeURIComponent(String(item.round_id)) : 'baskets/' + encodeURIComponent(String(item.basket_id))}">处理${item.round_id ? '轮次' : '组合'} →</a></td></tr>`;
    }).join('')}</tbody></table></div>` : '<div class="empty"><h2>暂无匹配的日历事项</h2><p>接受合约后显示到期日期，保存交易计划后显示入场与退出时刻。</p></div>'}
    <p class="notice">停止新开仓不会停止持仓保护。到期日期不等于最后交易、行权或结算时刻；确切边界以券商日历及当前保护为准。</p>
    <footer><span>更新于 ${esc(page.as_of)}</span>${page.next_cursor ? '<button id="next">下一页</button>' : ''}</footer>`;
}

export function calendarDetail(item: Row, esc: (value: unknown) => string) {
  const evidence = row(item.evidence), calendar = row(evidence.calendar), policy = row(item.policy), context = row(item.execution_target);
  const metric = (label: string, value: unknown) => `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`;
  return `<div class="workspace-title"><div><h2>动作时钟与券商边界${optionLegIcons(row(evidence.query).legs)}</h2><p>${esc(context.broker)} · ${esc(context.environment)} · ${esc(context.account_id)}</p></div><span class="badge">${esc(sourceLabels[String(item.source)] || item.source)} v${esc(item.plan_version)}</span></div>
    <div class="summary-grid"><div><dt>日历交易日</dt><strong>${esc(calendar.trade_date)}</strong><small>${esc(calendar.timezone)}</small></div><div><dt>能力状态</dt><strong class="calendar-clock">${esc(evidence.capability_status)}</strong><small>观察 ${esc(calendar.observed_at)}</small></div><div><dt>证据有效至</dt><strong class="calendar-clock">${esc(newYork(evidence.expires_at))}</strong><small>刷新可重取当前证据</small></div></div>
    ${Array.isArray(evidence.reason_codes) && evidence.reason_codes.length ? `<p class="notice">${evidence.reason_codes.map(esc).join('、')}</p>` : ''}
    <div class="workspace-grid"><section class="card pad"><h3>冻结计划与当前日历建议</h3><dl class="plan-facts">${metric('计划入场截止', newYork(policy.entry_deadline))}${metric('计划必须退出', newYork(policy.due_at))}${metric('当前日历入场截止', newYork(evidence.entry_deadline))}${metric('当前日历必须退出', newYork(evidence.due_at))}${metric('隔夜政策', policy.overnight === 'DENY' ? '禁止隔夜' : '每日复核隔夜')}</dl><p class="section-note">本次读取不会修改冻结计划、开始许可或保护时刻。日历建议已包含系统缓冲，原始券商截止见逐腿会话。</p></section>
    <section class="card pad"><h3>逐腿真实会话</h3>${rows(calendar.sessions).map(session => {
      const leg = rows(row(evidence.query).legs).find(leg => row(leg.contract).contract_id === session.canonical_id), contract = row(leg?.contract);
      return `<article class="calendar-session"><h3>${esc(optionLabel(contract))} · ${esc(contract.expiry)}</h3><p class="section-note">${session.is_trading_day ? '交易日' : '非交易日'}</p><dl class="plan-facts">${sessionFields.map(([key, label]) => metric(label, newYork(session[key]))).join('')}</dl>
        ${Array.isArray(session.reason_codes) && session.reason_codes.length ? `<p class="notice">${session.reason_codes.map(esc).join('、')}</p>` : ''}</article>`;
    }).join('')}</section></div>
    <div class="editor-toolbar"><button data-calendar="${esc(item.basket_id)}" data-calendar-date="${esc(row(evidence.query).trade_date)}">重新读取券商边界</button><a data-nav href="/options/${item.round_id ? 'rounds/' + encodeURIComponent(String(item.round_id)) : 'baskets/' + encodeURIComponent(String(item.basket_id))}">处理${item.round_id ? '轮次' : '组合'} →</a></div>
    <details class="technical-details"><summary>日历来源与 UTC 时刻</summary><p>版本 ${esc(calendar.revision)} · 证据 ${esc(evidence.evidence_hash)}</p>${rows(calendar.sources).map(source => `<dl>${metric('来源', source.source_url)}${metric('规则修订', source.rule_revision)}${metric('核对时刻', source.checked_at)}${metric('有效自', source.valid_from)}${metric('有效至', source.valid_until)}</dl>`).join('')}
      <div class="table-wrap"><table><thead><tr><th>合约身份</th>${sessionFields.map(([, label]) => `<th>${label} UTC</th>`).join('')}</tr></thead><tbody>${rows(calendar.sessions).map(session => `<tr><td class="mono">${esc(session.canonical_id)}</td>${sessionFields.map(([key]) => `<td>${esc(session[key] ?? '未知')}</td>`).join('')}</tr>`).join('')}</tbody></table></div></details>`;
}
