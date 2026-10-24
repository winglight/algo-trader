// Display identity exists immediately after acceptance, before executable preferences.
export type Row=Record<string,any>;
export function workspaceSpec(item:Row):Row {
  return item.draft?.spec ?? item.plan?.spec ?? {legs:item.origin?.selection?.legs ?? [],execution_target:item.execution_target,entry_policy:{max_quote_age_ms:3000,max_leg_skew_ms:1000},order_policy:{},exit_policy:{}};
}
export function workspaceName(item:Row){
  const selection=item.origin?.selection ?? {}, spec=workspaceSpec(item);
  const structures:Record<string,string>={LONG_CALL:'买入看涨',LONG_PUT:'买入看跌',CASH_SECURED_PUT:'现金担保卖 Put',CALL_DEBIT_VERTICAL:'看涨借记价差',PUT_DEBIT_VERTICAL:'看跌借记价差',CALL_CREDIT_VERTICAL:'看涨贷记价差',PUT_CREDIT_VERTICAL:'看跌贷记价差',LONG_STRADDLE:'买入跨式',LONG_STRANGLE:'买入宽跨式',CALL_BUTTERFLY:'看涨蝶式',STRADDLE:'跨式',STRANGLE:'宽跨式',BUTTERFLY:'蝶式',IRON_CONDOR:'铁鹰式',IRON_BUTTERFLY:'铁蝶式'};
  return selection.name || (selection.underlying ?? spec.legs?.[0]?.contract.underlying ?? '期权')+' · '+(structures[selection.structure] ?? '交易组合');
}

export function savedPlanInputs(item:Row):Row{return item.draft??item.plan_reference_snapshot?.saved_preferences??{};}
