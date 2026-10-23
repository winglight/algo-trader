const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
const outfile=path.join(os.tmpdir(),'summary-layout-'+process.pid+'.cjs');
esbuild.buildSync({entryPoints:[path.resolve(__dirname,'../src/workspace-frame.ts')],bundle:true,platform:'node',format:'cjs',outfile,loader:{'.css':'empty'}});
const {workspaceSummary}=require(outfile);
const css=fs.readFileSync(path.resolve(__dirname,'../src/style.css'),'utf8');
const dom=new JSDOM(`<style>${css}</style><main>${workspaceSummary({draft:{spec:{legs:[{contract:{expiry:'2026-12-18',underlying:'SPY'}}]}}},String)}</main>`);
const grid=dom.window.document.querySelector('.workspace-metrics');
const visible=[...grid.children].filter(node=>!node.hidden);
assert.equal(visible.length,6,'six visible facts, excluding hidden archived trade metadata');
assert.deepEqual(visible.map(node=>node.querySelector('label').textContent),['SPY · Bid / Ask / Price','当前 DTE','实际数量 / 合约张数','净浮盈 · 当前清算参考','有效 SL · 期权 / 净价','下一必须动作']);
// Evaluate actual CSSOM cascade for these viewport-width rules without claiming browser geometry.
function columns(width){let result;function walk(rules){for(const rule of rules){if(rule.cssRules){const max=/max-width:\s*(\d+)px/.exec(rule.conditionText||'');if(!max||width<=Number(max[1]))walk(rule.cssRules);}else if(rule.selectorText==='.workspace-metrics'&&rule.style.getPropertyValue('grid-template-columns'))result=rule.style.getPropertyValue('grid-template-columns');}}for(const sheet of dom.window.document.styleSheets)walk(sheet.cssRules);return result;}
for(const [width,count] of [[1920,6],[1440,6],[1121,6],[1120,3],[1024,3],[761,3],[760,2],[390,2],[320,2]]){assert.equal(columns(width),`repeat(${count},minmax(0,1fr))`,`${width}px columns`);assert.equal(visible.length%count,0,`${width}px balanced rows`);}
assert.doesNotMatch(css,/\.workspace-metrics>div:last-child\s*\{[^}]*grid-column/,'no stale full-row final metric');
assert.equal(grid.querySelector('[data-current-dte]')!==null,true);
dom.window.close();fs.rmSync(outfile,{force:true});
console.log('PASS six visible summary metrics; CSSOM desktop 6 / medium 3 / mobile 2 columns at 9 breakpoint samples; no orphan final metric or old span. Geometry not browser-verified.');
