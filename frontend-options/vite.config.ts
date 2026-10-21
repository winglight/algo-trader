import {defineConfig} from 'vite';
import {fileURLToPath} from 'node:url';
const proxy={'/options-api':{target:process.env.VITE_DEV_PROXY_TARGET || 'http://127.0.0.1:8000',changeOrigin:true}};
export default defineConfig({base:'/options/',cacheDir:'.vite',plugins:[{name:'local-options-entry',configureServer(server){
  server.middlewares.use((request,response,next)=>{
    if(request.url==='/healthz'){response.statusCode=200;response.end('ok');return;}
    if(request.url==='/'){response.statusCode=302;response.setHeader('Location',`http://${(request.headers.host || '127.0.0.1').split(':')[0]}:5274/options/home`);response.end();return;}
    next();
  });
}}],server:{host:'0.0.0.0',port:5175,strictPort:true,allowedHosts:['frontend-options','algo-trader-frontend'],hmr:{clientPort:5173,path:'/options/__vite_hmr'},
  fs:{allow:[fileURLToPath(new URL('.',import.meta.url)),fileURLToPath(new URL('../frontend/src/utils/auth-session',import.meta.url))]},
  proxy},preview:{host:'0.0.0.0',port:5175,strictPort:true,proxy}});
