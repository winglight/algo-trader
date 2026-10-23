import {optionLabel} from './contract-labels';
type Row=Record<string,any>;
export function tradeSummary(legs:Row[]|undefined,esc:(value:unknown)=>string){
  if(!legs?.length)return '';
  const value=(v:unknown)=>esc(v??'未成交');
  return `<div class="table-wrap"><table><thead><tr><th>合约</th><th>开仓 / 平仓张数</th><th>开仓均价</th><th>平仓均价</th><th>费用 USD</th></tr></thead><tbody>${legs.map(leg=>`<tr><td>${esc(optionLabel(leg.contract))}<small>${esc(leg.contract.expiry)}</small></td><td>${esc(leg.opened_contracts)} / ${esc(leg.closed_contracts)}</td><td>${value(leg.entry_average)}</td><td>${value(leg.exit_average)}</td><td>${esc(leg.fees_cash??'待确认')}</td></tr>`).join('')}</tbody></table></div>`;
}
