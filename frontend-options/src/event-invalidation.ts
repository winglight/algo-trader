type Row=Record<string,any>;
/** Observation clocks/leases/high-water ticks are not changes to list or PnL facts. */
export function createEventInvalidation(){
  const rounds=new Map<string,{state:unknown;navigation:string;financial:string}>();
  return (event:Row)=>{
    const p=event.payload||{},type=event.event_type;
    if(type!=='round.state')return {navigation:type==='basket.state'||type==='import.state',lifecycle:type==='basket.state',positions:type==='performance.updated'};
    const id=String(p.round_id||event.aggregate_id||''),prior=rounds.get(id);
    const protection=p.protection||{};
    const financial=JSON.stringify([p.state,protection.status,protection.actual_legs,protection.active_close_group_id]);
    const navigation=JSON.stringify([p.state,[...new Set(Array.isArray(p.reasons)?p.reasons:[])].sort()]);
    rounds.set(id,{state:p.state,navigation,financial});
    if(rounds.size>1000)rounds.delete(rounds.keys().next().value!);
    return {navigation:!prior||prior.navigation!==navigation,lifecycle:!prior||prior.state!==p.state,positions:!prior||prior.financial!==financial};
  };
}
