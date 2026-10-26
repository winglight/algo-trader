import {ApiError,StreamTransportError,request,watch} from './api';

type EventView={
  signal:AbortSignal;
  active:()=>boolean;
  cursor:()=>number;
  dirty:()=>boolean;
  event:(event:Record<string,unknown>,sequence:number)=>void;
  resetCursor:(sequence:number)=>void;
  reload:()=>void;
  notice:(message:string,error?:boolean)=>void;
  recovered?:(previousNotice:string)=>void;
};

function retry(signal:AbortSignal,delay:number){return new Promise<void>(resolve=>{
  const finish=()=>{clearTimeout(timer);signal.removeEventListener('abort',finish);resolve();};
  const timer=setTimeout(finish,delay);if(signal.aborted)finish();else signal.addEventListener('abort',finish,{once:true});
});}

export async function followEvents(view:EventView){let failures=0;
  const active=()=>view.active()&&!view.signal.aborted;
  while(active()){
    try{await watch(view.cursor(),view.signal,(event,sequence)=>{
      if(!active())return;failures=0;view.event(event,sequence);
    },()=>{if(active())view.recovered?.('状态连接已断开，正在从已确认位置恢复。');});}
    catch(error){
      if(!active())return;
      if(error instanceof ApiError&&(error.status===401||error.status===403)){view.notice(error.message,true);return;}
      if(error instanceof ApiError&&['EVENT_CURSOR_GAP','EVENT_CURSOR_AHEAD','EVENT_CURSOR_INVALID'].includes(error.code)){
        if(!view.dirty()){view.notice('事件已断档，正在重新读取当前状态。');view.reload();return;}
        try{const head=await request<{projection_revision:number}>('/events?limit=1',view.signal);
          if(!active())return;view.resetCursor(head.projection_revision);
          view.notice('事件已断档，已保留当前输入。请刷新核对最新版本后再保存。',true);
        }catch{if(active())view.notice('无法恢复事件状态，已保留当前输入，请刷新核对。',true);return;}
        continue;
      }
      if(!(error instanceof StreamTransportError)){
        view.notice(error instanceof Error?error.message:'状态推送无法读取，请刷新核对。',true);return;
      }
      view.notice('状态连接已断开，正在从已确认位置恢复。',true);
      await retry(view.signal,Math.min(30000,1000*2**Math.min(failures++,5)));
    }
  }
}

/** Visibility owns the stream, never the route, editor or pending commands. */
export function followVisibleEvents(view:EventView){
  let stream:AbortController|undefined;
  const stop=()=>{stream?.abort();stream=undefined;};
  const sync=()=>{
    if(document.hidden||view.signal.aborted){stop();return;}
    if(stream)return;
    const child=stream=new AbortController();
    void followEvents({...view,signal:child.signal,active:()=>!document.hidden&&view.active()});
  };
  view.signal.addEventListener('abort',stop,{once:true});
  document.addEventListener('visibilitychange',sync,{signal:view.signal});
  sync();
}
