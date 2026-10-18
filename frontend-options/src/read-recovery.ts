import {ApiError} from './api';
const cursorCodes=new Set(['QUERY_CURSOR_INVALID','IMPORT_CURSOR_INVALID','TEMPLATE_CURSOR_INVALID','NOTIFICATION_CURSOR_INVALID','EXECUTION_CURSOR_INVALID','PERFORMANCE_PAGE_CHANGED']);
export const cursorReadFailure=(error:unknown)=>error instanceof ApiError && cursorCodes.has(error.code);
export function readFailureMarkup(error:unknown,esc:(value:unknown)=>string){
  const denied=error instanceof ApiError&&error.status===403,login=error instanceof ApiError&&(error.status===401||error.code==='AUTH_REQUIRED');
  const title=login?'本地登录会话需要更新':denied?'当前会话没有读取权限':cursorReadFailure(error)?'本次分页已失效':'暂时无法读取';
  const note=login?'请返回主界面登录后重新读取。':denied?'请联系本地管理员核对当前用户权限；此页面不会变更账户、角色或授权。':cursorReadFailure(error)?'筛选或本地结果已变化，可保留当前筛选重新读取首批结果。':'可重新读取当前页面。';
  const search=new URLSearchParams(location.search);search.delete('cursor');
  const first=location.pathname+(search.size?'?'+search:'');
  return `<div class="empty"><h2>${title}</h2><p>${esc(error instanceof Error?error.message:'读取失败')}</p><p>${note}</p>${error instanceof ApiError?`<p class="mono">${esc(error.code)}</p>`:''}${login?'<a class="button" href="/">前往本地登录</a>':cursorReadFailure(error)?`<a class="button" data-nav href="${esc(first)}">保留筛选，返回首批结果</a>`:'<button type="button" id="retry-list-read">重新读取当前页面</button>'}</div>`;
}
