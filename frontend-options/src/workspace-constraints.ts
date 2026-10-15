// Display-only expiry payoff. Admission, assignment and fee bounds remain server-owned.
type Row=Record<string,any>;
const UNIT=10n**12n,CENT=UNIT/100n;
function fixed(value:unknown):bigint|null{
 if(typeof value!=='string' || !/^-?(0|[1-9]\d*)(\.\d{1,12})?$/.test(value))return null;
 const negative=value.startsWith('-'),[whole,fraction='']=value.replace(/^-/, '').split('.');
 const result=BigInt(whole)*UNIT+BigInt(fraction.padEnd(12,'0'));return negative?-result:result;
}
function money(value:bigint){const cents=(value+CENT-1n)/CENT,whole=String(cents/100n).replace(/\B(?=(\d{3})+(?!\d))/g,',');return '$'+whole+'.'+String(cents%100n).padStart(2,'0');}
export function signedReference(values:{price:string,ratio:number}[]):string{
 if(!values.length || values.some(value=>fixed(value.price)===null || !Number.isSafeInteger(value.ratio)))return '';
 const sum=values.reduce((total,value)=>total+fixed(value.price)!*BigInt(value.ratio),0n),absolute=sum<0n?-sum:sum;
 const fraction=String(absolute%UNIT).padStart(12,'0').replace(/0+$/,'');
 return (sum<0n?'-':'')+String(absolute/UNIT)+(fraction?'.'+fraction:'');
}
export function theoreticalMaxLoss(legs:Row[],entry:unknown,groups:unknown):string{
 const price=fixed(entry);if(price===null || !Number.isSafeInteger(groups) || Number(groups)<=0 || !legs.length)return '—';
 const first=legs[0].contract;
 if(legs.some(leg=>!Number.isSafeInteger(leg.ratio) || !leg.ratio || !['C','P'].includes(leg.contract?.right)
  || leg.contract.underlying!==first.underlying || leg.contract.expiry!==first.expiry
  || leg.contract.currency!=='USD' || leg.contract.multiplier!==100 || leg.contract.deliverable_id!=='STANDARD_100_SHARES'
  || fixed(leg.contract.strike)===null || fixed(leg.contract.strike)!<=0n))return '需服务端评估';
 const callSlope=legs.filter(leg=>leg.contract.right==='C').reduce((sum,leg)=>sum+BigInt(leg.ratio),0n);
 if(callSlope<0n)return '无上界';
 const points=[0n,...legs.map(leg=>fixed(leg.contract.strike)!)];
 const payoffs=points.map(spot=>legs.reduce((sum,leg)=>{const strike=fixed(leg.contract.strike)!,intrinsic=leg.contract.right==='C'?spot-strike:strike-spot;return sum+BigInt(leg.ratio)*(intrinsic>0n?intrinsic:0n);},0n));
 const minimum=payoffs.reduce((a,b)=>a<b?a:b),loss=(price-minimum)*100n*BigInt(Number(groups));
 return money(loss>0n?loss:0n);
}
export function constraintSummary(esc:(value:unknown)=>string){
 return `<div class="workspace-net-summary"><dl class="plan-facts"><div><dt data-net-entry-label>最高净支出 / 每组</dt><dd data-net-entry>—</dd></div><div><dt>初始组合 SL</dt><dd data-net-stop>—</dd></div><div><dt data-net-tp-label>组合 TP</dt><dd data-net-tp>—</dd></div><div><dt>完整组合理论最大损失</dt><dd data-expiry-loss>—</dd></div></dl><p class="section-note">${esc('Σ 有符号腿比例 × 逐腿报价；负净价表示信用收入，不是负的单腿期权报价。理论损失按完整组合到期收益计算，不含费用；实际准入仍核对费用、提前指派与资金。')}</p></div>`;
}
export function paintConstraintSummary(panel:HTMLElement,spec:Row){
 if(!panel.querySelector('[data-net-entry]'))return;
 const input=(name:string)=>panel.querySelector<HTMLInputElement>(`[name="${name}"]`)?.value||'';
 const set=(selector:string,text:string)=>{panel.querySelector(selector)!.textContent=text;};
 const entry=input('order_policy.entry_signed_limit'),parsed=fixed(entry),negative=parsed!==null && parsed<0n;
 set('[data-net-entry-label]',negative?'最低净收入 / 每组':'最高净支出 / 每组');
 set('[data-net-entry]',entry?negative?entry.slice(1):entry:'—');
 set('[data-net-stop]',input('exit_policy.initial_stop_value')||'—');
 set('[data-net-tp]',input('exit_policy.take_profit_value')||'—');
 const mode=panel.querySelector<HTMLSelectElement>('#exit-rule')?.value||'net',keep=panel.querySelector<HTMLInputElement>('[name="keep-tp"]')?.checked;
 set('[data-net-tp-label]',mode.startsWith('trail')&&!keep?'TP参考（未启用）':'组合 TP');
 set('[data-expiry-loss]',theoreticalMaxLoss(spec.legs,entry,Number(input('groups'))));
}
