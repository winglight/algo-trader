/** Runtime evidence diagnostics only; never eligibility checks for saving settings. */
const labels:Record<string,string>={
  ACCOUNT_RISK_SETTINGS_REQUIRED:'请先在账户风险限额中保存你的风险与购买力设置。',
  BASELINE_RISK_EVIDENCE_UNAVAILABLE:'现有持仓缺少独立风险估值，暂不能核算已有风险；已保存的额度不受影响，不需要再填写另一套额度。',
  BASELINE_RISK_EVIDENCE_STALE:'现有持仓风险证据已过期，需要更新原生持仓与风险数据；已保存的额度不受影响。',
};
export const admissionReasonLabel=(code:unknown)=>labels[String(code)];
