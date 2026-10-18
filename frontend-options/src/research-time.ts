const zone='America/New_York';
const formatter=new Intl.DateTimeFormat('sv-SE',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
export function researchNyInput(value:unknown){
  if(typeof value!=='string'||!Number.isFinite(Date.parse(value)))return '';
  const date=new Date(value);
  return formatter.format(date).replace(' ','T')+'.'+String(date.getUTCMilliseconds()).padStart(3,'0');
}
function wallTime(value:string){
  const match=value.match(/^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)(?::(\d\d)(?:\.(\d{1,3}))?)?$/);
  if(!match)throw Error('请填写有效的纽约日期与时间，最多保留毫秒。');
  const [year,month,day,hour,minute,second]=[match[1],match[2],match[3],match[4],match[5],match[6]||'0'].map(Number),millisecond=Number((match[7]||'').padEnd(3,'0'));
  const at=Date.UTC(year,month-1,day,hour,minute,second,millisecond),date=new Date(at);
  if(year<1900||year>9999||date.getUTCFullYear()!==year||date.getUTCMonth()!==month-1||date.getUTCDate()!==day||date.getUTCHours()!==hour||date.getUTCMinutes()!==minute||date.getUTCSeconds()!==second)
    throw Error('请填写有效的纽约日期与时间；非法日期不会自动顺延。');
  return at;
}
export function researchNyUTC(value:string,original?:unknown){
  const wall=wallTime(value);
  // Preserve the exact retained offset and sub-millisecond precision when its
  // displayed wall time is unchanged, including a known DST-fold occurrence.
  if(typeof original==='string'&&researchNyInput(original)&&wall===wallTime(researchNyInput(original)))return original;
  const offsets=new Set<number>();
  for(const delta of [-86400000,0,86400000]){
    const at=wall+delta;
    offsets.add(wallTime(researchNyInput(new Date(at).toISOString()))-at);
  }
  const candidates=[...offsets].map(offset=>wall-offset).filter(at=>wallTime(researchNyInput(new Date(at).toISOString()))===wall);
  if(!candidates.length)throw Error('纽约夏令时切换中该时刻不存在，请选择其他时刻。');
  if(candidates.length>1)throw Error('纽约夏令时切换中该时刻重复；请保留已有精确时刻，或选择无歧义时刻。');
  return new Date(candidates[0]).toISOString();
}
