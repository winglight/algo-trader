import {defineConfig} from 'vite';
const proxy={'/options-api':{target:process.env.VITE_DEV_PROXY_TARGET || 'http://127.0.0.1:8000',changeOrigin:true}};
export default defineConfig({base:'/options/',server:{host:'0.0.0.0',port:5175,strictPort:true,
  proxy},preview:{host:'0.0.0.0',port:5175,strictPort:true,proxy}});
