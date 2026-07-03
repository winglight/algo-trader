import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';
import type { IncomingMessage, ServerResponse } from 'node:http';

const gatewayProxyTarget =
  process.env.VITE_DEV_GATEWAY_PROXY_TARGET ??
  process.env.VITE_DEV_BACKEND_PROXY_TARGET ??
  process.env.VITE_DEV_PROXY_TARGET ??
  'http://localhost:8200';
const studioDirectProxyTarget =
  process.env.VITE_DEV_STUDIO_DIRECT_PROXY_TARGET ??
  process.env.VITE_DEV_STUDIO_PROXY_TARGET ??
  'http://localhost:8112';
const useStudioGatewayProxy = Boolean(process.env.VITE_DEV_GATEWAY_PROXY_TARGET);

const studioProxyPrefixes = ['/strategy-studio', '/notifications'];

const isStudioProxyPath = (url: string | undefined): boolean => {
  if (!url) {
    return false;
  }
  return studioProxyPrefixes.some((prefix) => url === prefix || url.startsWith(`${prefix}/`) || url.startsWith(`${prefix}?`));
};

const isHtmlNavigationRequest = (req: IncomingMessage): boolean => {
  const accept = String(req.headers.accept ?? '');
  const fetchMode = String(req.headers['sec-fetch-mode'] ?? '');
  return fetchMode === 'navigate' || accept.includes('text/html');
};

const toGatewayStudioPath = (url: string): string => {
  if (url.startsWith('/notifications')) {
    return `/studio${url}`;
  }
  if (url.startsWith('/strategy-studio')) {
    return `/studio${url}`;
  }
  return `/studio${url.startsWith('/') ? url : `/${url}`}`;
};

const readRequestBody = async (req: IncomingMessage): Promise<Buffer | undefined> => {
  const chunks: Buffer[] = [];
  for await (const chunk of req) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  if (chunks.length === 0) {
    return undefined;
  }
  return Buffer.concat(chunks);
};

const proxyFetch = async (
  req: IncomingMessage,
  res: ServerResponse,
  target: string,
  upstreamPath: string,
  body: Buffer | undefined
): Promise<void> => {
  const headers = new Headers();
  Object.entries(req.headers).forEach(([key, value]) => {
    if (!value || key.toLowerCase() === 'host' || key.toLowerCase() === 'content-length') {
      return;
    }
    if (Array.isArray(value)) {
      value.forEach((item) => headers.append(key, item));
      return;
    }
    headers.set(key, value);
  });
  const response = await fetch(`${target.replace(/\/$/, '')}${upstreamPath}`, {
    method: req.method,
    headers,
    body,
    redirect: 'manual'
  });
  res.statusCode = response.status;
  response.headers.forEach((value, key) => {
    if (key.toLowerCase() !== 'content-encoding') {
      res.setHeader(key, value);
    }
  });
  if (!response.body) {
    res.end();
    return;
  }
  const reader = response.body.getReader();
  while (true) {
    const { done, value } = await reader.read();
    if (done) {
      break;
    }
    res.write(Buffer.from(value));
  }
  res.end();
};

export default defineConfig({
  plugins: [
    react(),
    {
      name: 'studio-gateway-first-proxy',
      configureServer(server) {
        server.middlewares.use(async (req, res, next) => {
          if (!isStudioProxyPath(req.url) || isHtmlNavigationRequest(req)) {
            next();
            return;
          }
          const body = await readRequestBody(req);
          if (!useStudioGatewayProxy) {
            try {
              await proxyFetch(req, res, studioDirectProxyTarget, req.url ?? '/', body);
            } catch (error) {
              console.error(`[vite] studio direct proxy failed for ${req.url}`, error);
              if (!res.headersSent) {
                res.statusCode = 502;
                res.setHeader('content-type', 'application/json');
              }
              res.end(
                JSON.stringify({
                  detail: 'Strategy Studio service is unavailable.'
                })
              );
            }
            return;
          }
          try {
            await proxyFetch(req, res, gatewayProxyTarget, toGatewayStudioPath(req.url ?? '/'), body);
          } catch (error) {
            console.warn(
              `[vite] studio gateway proxy failed for ${req.url}; falling back to ${studioDirectProxyTarget}`,
              error
            );
            try {
              await proxyFetch(req, res, studioDirectProxyTarget, req.url ?? '/', body);
            } catch (fallbackError) {
              console.error(`[vite] studio direct proxy failed for ${req.url}`, fallbackError);
              if (!res.headersSent) {
                res.statusCode = 502;
                res.setHeader('content-type', 'application/json');
              }
              res.end(
                JSON.stringify({
                  detail: 'Strategy Studio gateway and direct service are both unavailable.'
                })
              );
            }
          }
        });
      }
    }
  ],
  cacheDir: '.vite',
  resolve: {
    alias: {
      '@pages': path.resolve(__dirname, 'src/pages'),
      '@router': path.resolve(__dirname, 'src/router'),
      '@store': path.resolve(__dirname, 'src/store'),
      '@services': path.resolve(__dirname, 'src/services'),
      '@styles': path.resolve(__dirname, 'src/styles')
    }
  },
  server: {
    port: 5174,
    host: '0.0.0.0',
    proxy: {
      '/agents': {
        target: gatewayProxyTarget,
        changeOrigin: true
      },
      '/studio': {
        target: gatewayProxyTarget,
        changeOrigin: true
      },
      '/cloud': {
        target: gatewayProxyTarget,
        changeOrigin: true
      },
      '/notifications': {
        target: studioDirectProxyTarget,
        changeOrigin: true
      },
      '/ws/events': {
        target: gatewayProxyTarget,
        changeOrigin: true,
        ws: true,
        rewrite: () => '/agents/ws/events'
      }
    }
  }
});
