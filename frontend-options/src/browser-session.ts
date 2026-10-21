import {AuthApiError,SessionSupersededError,createBrowserSession} from '../../frontend/src/utils/auth-session';
import {ApiError} from './api-error';

const refreshPath='/api/auth/refresh';
// Use the same endpoint identity as the main UI for its Web Lock and channel.
const endpoint=typeof window==='undefined'?refreshPath:new URL(refreshPath,window.location.origin).href;
async function authRequest(path:string,body:unknown,signal?:AbortSignal,headers:Record<string,string>={}){
  const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);
  const abort=()=>controller.abort();
  if(signal?.aborted)controller.abort();signal?.addEventListener('abort',abort,{once:true});
  try{
    const response=await fetch(path,{method:'POST',credentials:'include',signal:controller.signal,
      headers:{'X-ATI-CSRF':'1','Content-Type':'application/json',...headers},body:JSON.stringify(body)});
    if(!response.ok)throw new AuthApiError(response.status===401?'本地登录会话已失效，请返回主界面登录。':`暂时无法恢复本地登录会话（HTTP ${response.status}），请重试。`,response.status);
    return response;
  }finally{clearTimeout(timeout);signal?.removeEventListener('abort',abort);}
}
async function accessResponse(response:Response){
  const payload=await response.json(),accessToken=payload.access_token||payload.accessToken;
  if(typeof accessToken!=='string'||!accessToken)throw new AuthApiError('会话恢复响应缺少访问令牌',503);
  return {accessToken};
}
const browserSession=createBrowserSession({
  endpoint,
  refresh:async()=>accessResponse(await authRequest(refreshPath,{})),
  login:async(username,password,signal)=>accessResponse(await authRequest('/api/login',{username,password},signal,{'X-ATI-Client':'browser'})),
  logout:async()=>{await authRequest('/api/auth/logout',{});}
});
export const sessionToken=browserSession.getToken;
export const subscribeSession=(listener:()=>void)=>browserSession.subscribe(event=>{if(event.type==='ended')listener();});
export async function restoreSession(signal:AbortSignal,failedToken?:string){
  signal.throwIfAborted();
  try{const token=await browserSession.recover(failedToken);signal.throwIfAborted();return token;}
  catch(error){
    signal.throwIfAborted();
    if(error instanceof SessionSupersededError)throw new DOMException('Session changed','AbortError');
    if(error instanceof AuthApiError)throw new ApiError(error.status===401?'AUTH_REQUIRED':'AUTH_UNAVAILABLE',error.message,error.status||503);
    throw new ApiError('AUTH_UNAVAILABLE','暂时无法恢复本地登录会话，请检查网络后重试。',503);
  }
}
