type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'&&!Array.isArray(value)?value as Row:{};

export function protectionObservation(value:Row,esc:(value:unknown)=>string,compact=false){
  const details=row(value.protection ?? row(value.preparation).protection),session=row(details.session ?? details),local=row(value.local_observation);
  const evaluation=row(details.last_evaluation),market=row(details.market_evidence);
  const observation=row(value.protection_observation ?? {
    evaluated_at:evaluation.evaluated_at,exit_requested:!!details.active_close_intent_id,
    health_reasons:details.health_reasons,market_observed_at:market.observed_at,
    market_expires_at:market.expires_at,market_feed:market.feed,capability_revision:market.capability_revision,
  });
  const reasons=Array.isArray(observation.health_reasons)?observation.health_reasons:[];
  const blocked=reasons.includes('EXIT_BLOCKED_PRICE');
  const priceReason=reasons.includes('PRICE_POLICY_EXCEEDED')?'当前价格不符合已确认退出边界或最小价格变动'
    :reasons.includes('ZERO_NET_PRICE_UNSUPPORTED')?'当前路由不支持零净限价':'当前价格不可用';
  const message=blocked?`退出已触发，${priceReason}，尚不能合法发单；尚未确认平仓。`
    :observation.exit_requested && session.status!=='CLOSED'?'退出已触发，尚未确认全平；按实际委托和对账结果处理。':'';
  const error=local.last_error?`最近本地轮次观察失败：${esc(local.last_error)}。下方保留上次保护状态，请进入轮次核对。`:'';
  const fact=(label:string,item:unknown)=>`<small>${label}：${esc(item ?? '尚无观察')}</small>`;
  return `<div class="protection-observation">${error?`<p class="notice error" role="alert">${error}</p>`:''}${message?`<p class="notice${blocked?' error':''}" role="${blocked?'alert':'status'}">${message}</p>`:''}
    ${fact('最近成功读取保护',local.last_successful_at)}${fact('最近保护评估',observation.evaluated_at)}
    ${fact('留存保护状态',session.status)}${fact('留存租约到期',session.lease_expires_at)}
    ${fact('最近行情观察',observation.market_observed_at)}${fact('行情有效期至',observation.market_expires_at)}
    ${fact('行情源',observation.market_feed)}${fact('能力版本',observation.capability_revision)}${compact?'':`<p class="section-note">以上为本地保留的读取和评估时刻，不证明 Guardian 当前在线或报价现在仍可执行。</p>`}
  </div>`;
}
