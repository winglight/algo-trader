const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules',{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
esbuild.buildSync({entryPoints:[path.resolve(__dirname,'../src/sidebar.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-sidebar-test.cjs'});
const {bindSidebar}=require('/tmp/options-sidebar-test.cjs');
for(const mobile of [false,true]){
 const dom=new JSDOM('<div id="app"><div class="layout"><aside id="options-sidebar"><button data-sidebar-toggle aria-controls="options-sidebar"></button><nav>navigation</nav></aside></div></div>');global.window=dom.window;
 const media={matches:mobile,addEventListener:(event,fn)=>media.changed=fn};window.matchMedia=()=>media;
 const root=window.document.querySelector('#app'),button=root.querySelector('button');bindSidebar(root);bindSidebar(root);
 assert.equal(button.getAttribute('aria-expanded'),String(!mobile));media.matches=!mobile;media.changed();assert.equal(button.getAttribute('aria-expanded'),String(mobile));
 button.click();assert.equal(button.getAttribute('aria-expanded'),String(!mobile));media.matches=mobile;media.changed();assert.equal(button.getAttribute('aria-expanded'),String(!mobile),'resize respects explicit toggle');
 button.click();button.click();assert.equal(button.getAttribute('aria-expanded'),String(!mobile),'single handler after repeated binding');assert.equal(button.getAttribute('aria-controls'),'options-sidebar');
 dom.window.close();
}
console.log('PASS sidebar desktop/mobile default, breakpoint follow, explicit preference, repeated toggles and idempotent binding');
