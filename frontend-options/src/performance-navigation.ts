export function performanceNavigation(active:'performance'|'analysis'){
 return `<nav class="performance-pages" aria-label="绩效页面"><a data-nav href="/options/performance" ${active==='performance'?'aria-current="page"':''}>实际交易绩效</a><a data-nav href="/options/analysis" ${active==='analysis'?'aria-current="page"':''}>全流程漏斗与归因</a></nav>`;
}
