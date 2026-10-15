export class ApiError extends Error {
  constructor(public code:string, message:string, public status:number) {super(message);}
}
export class StreamTransportError extends ApiError {
  constructor(message:string,status=503){super('EVENTS_UNAVAILABLE',message,status);}
}
function streamNetworkError(error:unknown):never {
  if(error instanceof TypeError || error instanceof DOMException && error.name==='NetworkError')
    throw new StreamTransportError('状态推送连接已断开，正在恢复。');
  throw error;
}
export const sessionToken=()=>localStorage.getItem('algoTrader.accessToken');
let restoring:Promise<string>|null=null;
async function accessToken(signal:AbortSignal){
  const token=sessionToken();let expired=false;
  if(token){try{const payload=JSON.parse(atob(token.split('.')[1].replace(/-/g,'+').replace(/_/g,'/')));expired=Number(payload.exp)*1000<=Date.now();}catch{/* Original isolated tokens do not carry a JWT clock. */}}
  if(token && !expired)return token;
  if(localStorage.getItem('algoTrader.autoLogin')!=='true')throw new ApiError('AUTH_REQUIRED','本地登录会话已过期，请返回主界面登录。',401);
  if(!restoring)restoring=(async()=>{
    const stored=JSON.parse(localStorage.getItem('algoTrader.credentials')||'null');
    if(!stored?.username || !stored?.password)throw new ApiError('AUTH_REQUIRED','请在主界面登录本地系统。',401);
    const response=await fetch('/api/login',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body:JSON.stringify(stored)});
    if(!response.ok)throw new ApiError('AUTH_REQUIRED','自动登录未完成，请返回主界面登录。',response.status);
    const payload=await response.json(),renewed=payload.access_token||payload.accessToken;
    if(typeof renewed!=='string')throw new ApiError('AUTH_REQUIRED','登录响应未包含访问会话。',401);
    localStorage.setItem('algoTrader.accessToken',renewed);return renewed;
  })().finally(()=>{restoring=null;});
  const renewed=await restoring;if(signal.aborted)throw new DOMException('Aborted','AbortError');return renewed;
}
function principal(token:string){
  try{return String(JSON.parse(atob(token.split('.')[1].replace(/-/g,'+').replace(/_/g,'/'))).sub || token);}
  catch{return token;}
}
export const sessionSubject=()=>principal(sessionToken() || '');
export async function request<T>(path:string, signal:AbortSignal, body?:unknown, refreshCompleted=false):Promise<T> {
  const token=await accessToken(signal);
  const headers:Record<string,string>={Accept:'application/json',Authorization:`Bearer ${token}`};
  let commandStorage:string|undefined;
  if(body!==undefined){
    headers['Content-Type']='application/json';
    const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(principal(token)+'\n'+path+'\n'+JSON.stringify(body)))))
      .map(x=>x.toString(16).padStart(2,'0')).join('');
    const storageKey='ati.options.command.'+hash;
    if(refreshCompleted && sessionStorage.getItem(storageKey+'.completed'))sessionStorage.removeItem(storageKey);
    commandStorage=storageKey;
    sessionStorage.removeItem(storageKey+'.completed');
    headers['Idempotency-Key']=sessionStorage.getItem(storageKey) || crypto.randomUUID();
    sessionStorage.setItem(storageKey,headers['Idempotency-Key']);
  }
  const response=await fetch('/options-api/v1'+path,{method:body===undefined?'GET':'POST',headers,signal,
    body:body===undefined?undefined:JSON.stringify(body)});
  const payload=await response.json().catch(()=>null);
  if(!payload)throw new ApiError(response.status===502?'GATEWAY_UNAVAILABLE':'REQUEST_FAILED',`期权服务请求失败（HTTP ${response.status}）：${path}`,response.status);
  if(!response.ok){const problem=payload.detail || payload.error || payload;
    throw new ApiError(problem.code || (response.status===401?'AUTH_REQUIRED':'REQUEST_FAILED'),problem.message || (typeof problem==='string'?problem:'请求未完成，请刷新当前状态。'),response.status);}
  if(commandStorage)sessionStorage.setItem(commandStorage+'.completed','1');
  return payload as T;
}
export async function watch(cursor:number,signal:AbortSignal,onEvent:(event:Record<string,unknown>,sequence:number)=>void){
  let position=cursor;
  await watchStream('/events',signal,(event,type,id)=>{
    if(type==='gap'||type==='resync_required')throw new ApiError('EVENT_CURSOR_GAP','事件已断档，请重新读取当前状态。',409);
    if(!id)return;
    const sequence=Number(id);
    if(!/^\d+$/.test(id)||!Number.isSafeInteger(sequence)||sequence>position+1)
      throw new ApiError('EVENT_CURSOR_GAP','事件序列已断档，请重新读取当前状态。',409);
    if(sequence<=position)return;
    position=sequence;onEvent(event,sequence);
  },{'Last-Event-ID':String(cursor)});
  if(!signal.aborted)throw new StreamTransportError('状态连接已结束，正在恢复。');
}
export async function watchStream(path:string,signal:AbortSignal,onEvent:(event:Record<string,unknown>,type:string,id:string|undefined)=>void,extra:Record<string,string>={}){
  const token=await accessToken(signal);
  let response:Response;
  try{response=await fetch('/options-api/v1'+path,{signal,headers:{Accept:'text/event-stream',Authorization:`Bearer ${token}`,...extra}});}
  catch(error){return streamNetworkError(error);}
  if(!response.ok){
    const payload=await response.json().catch(()=>null),problem=payload?.error||payload?.detail;
    if([502,503,504].includes(response.status) && (!payload || ['OPTIONS_UNAVAILABLE','OPTIONS_REQUEST_TIMEOUT'].includes(problem?.code)))
      throw new StreamTransportError(problem?.message||'期权推送服务连接暂不可用。',response.status);
    throw new ApiError(problem?.code||'EVENTS_UNAVAILABLE',problem?.message||'状态连接已断开，请刷新。',response.status);
  }
  if(!response.body || !response.headers.get('content-type')?.toLowerCase().startsWith('text/event-stream'))
    throw new ApiError('EVENT_STREAM_PROTOCOL_INVALID','状态推送响应格式不正确，请刷新核对。',response.status);
  const reader=response.body.getReader(), decoder=new TextDecoder(); let buffer='';
  try {while(!signal.aborted){let next:ReadableStreamReadResult<Uint8Array>;
    try{next=await reader.read();}catch(error){return streamNetworkError(error);}if(next.done) break;
    buffer=(buffer+decoder.decode(next.value,{stream:true})).replace(/\r\n/g,'\n');
    let boundary:number;
    while((boundary=buffer.indexOf('\n\n'))>=0){const frame=buffer.slice(0,boundary);buffer=buffer.slice(boundary+2);
      const lines=frame.split('\n'), id=lines.find(line=>line.startsWith('id:'))?.slice(3).trim();
      const data=lines.filter(line=>line.startsWith('data:')).map(line=>line.slice(5).trimStart()).join('\n');
      const type=lines.find(line=>line.startsWith('event:'))?.slice(6).trim() || 'message';
      if(data) onEvent(JSON.parse(data),type,id);
    }
  }} finally {await reader.cancel().catch(()=>{});reader.releaseLock();}
}

export async function downloadPerformance(search:URLSearchParams,signal:AbortSignal){
  return downloadCsv('/performance/export','options-performance.csv',search,signal);
}

export async function downloadCsv(path:string,filename:string,search:URLSearchParams,signal:AbortSignal){
  const token=sessionToken();if(!token)throw new ApiError('AUTH_REQUIRED','请先登录。',401);
  const response=await fetch('/options-api/v1'+path+'?'+search,{signal,headers:{Accept:'text/csv',Authorization:`Bearer ${token}`}});
  if(!response.ok){const payload=await response.json(),problem=payload.detail||payload.error||payload;throw new ApiError(problem.code||'EXPORT_FAILED',problem.message||'导出未完成。',response.status);}
  const blob=await response.blob();if(signal.aborted)return;
  const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=filename;link.click();URL.revokeObjectURL(url);
}

export async function downloadDiagnostics(roundId:string|undefined,signal:AbortSignal){
  const search=new URLSearchParams();if(roundId)search.set('round_id',roundId);
  const report=await request('/operations/diagnostics?'+search,signal);if(signal.aborted)return;
  const url=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:'application/json'}));
  const link=document.createElement('a');link.href=url;link.download='options-diagnostics.json';link.click();URL.revokeObjectURL(url);
}
