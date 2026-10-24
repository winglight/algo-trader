import {workspaceName} from './workspace-model';
import {optionLegIcons,summaryLegs,templateLegIcons} from './option-leg-icons';
type Row=Record<string,any>;
const object=(value:any):Row=>value&&typeof value==='object'&&!Array.isArray(value)?value:{};
export function meaningfulName(value:unknown):value is string {
 return typeof value==='string'&&!!value.trim()&&!/CORE-|CONSTRUCTED-|SELECTED-|AI-S\d/.test(value)&&!/^(?:basket|round|selection|import|plan|control)[_:-]|^[a-f\d]{32,}$|^[a-f\d]{8}-[a-f\d-]{27,}$|^(?:CORE-|CONSTRUCTED-|SELECTED-|AI-S\d)|^(?:UNKNOWN|UNCLASSIFIED)$|^[A-Z][A-Z\d]*_[A-Z\d_]+$/.test(value.trim());
}
export function basketDisplayLegs(item:Row):unknown {
 const summary=summaryLegs(item);
 return summary!==undefined?summary:item.legs??object(object(item.origin).selection).legs;
}
export function basketDisplayName(item:Row):string {
 const selection=object(object(item.origin).selection);
 const explicit=[item.basket_name,item.name,selection.name].find(value=>meaningfulName(value)&&value!==item.basket_id&&value!==item.selection_id);
 if(explicit)return explicit;
 const legs=basketDisplayLegs(item),first=Array.isArray(legs)?object(legs[0]):{},contract=object(first.contract);
 const underlying=item.underlying??(Array.isArray(item.underlyings)?item.underlyings.join(' / '):undefined)??selection.underlying??contract.underlying??first.underlying;
 const base=workspaceName({origin:{selection:{underlying:underlying||'期权',structure:item.structure??item.strategy_template_id??selection.structure}}});
 const contracts=Array.isArray(legs)?legs.map(leg=>object(object(leg).contract??leg)):[];
 const dates=[...new Set(contracts.map(contract=>contract.expiry).filter(Boolean))].sort().join(' / ');
 const strikes=contracts.filter(contract=>contract.strike!=null).map(contract=>String(contract.strike)+({CALL:'C',PUT:'P',C:'C',P:'P'}[String(contract.right)]??'')).join('/');
 return [base,dates,strikes].filter(Boolean).join(' · ');
}
export function basketDisplayIcons(item:Row){
 const legs=basketDisplayLegs(item),options={compact:true,focusable:false};
 if(legs!==undefined)return optionLegIcons(legs,options);
 const structure=item.structure??item.strategy_template_id??object(object(item.origin).selection).structure;
 return structure?templateLegIcons({kind:'SELECTION',structures:[structure]},options):optionLegIcons(undefined,options);
}

export const basketStrategyName=(item:Row)=>workspaceName({origin:{selection:{underlying:'期权',structure:item.structure??item.strategy_template_id}}}).replace(/^期权 · /,'').replace(/^交易组合$/,'模板信息未留存');
