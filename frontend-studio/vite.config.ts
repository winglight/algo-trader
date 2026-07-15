import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';
import { request as httpRequest, type IncomingHttpHeaders, type IncomingMessage, type ServerResponse } from 'node:http';
import { request as httpsRequest } from 'node:https';

const gatewayProxyTarget =
  process.env.VITE_DEV_GATEWAY_PROXY_TARGET ??
  process.env.VITE_DEV_BACKEND_PROXY_TARGET ??
  process.env.VITE_DEV_PROXY_TARGET ??
  'http://localhost:8200';

const gatewayHttpProxyPrefixes = ['/strategy-studio', '/cloud'];

const isGatewayHttpProxyPath = (url: string | undefined): boolean => {
  if (!url) {
    return false;
  }
  return gatewayHttpProxyPrefixes.some((prefix) => url === prefix || url.startsWith(`${prefix}/`) || url.startsWith(`${prefix}?`));
};

const isHtmlNavigationRequest = (req: IncomingMessage): boolean => {
  const accept = String(req.headers.accept ?? '');
  const fetchMode = String(req.headers['sec-fetch-mode'] ?? '');
  return fetchMode === 'navigate' || accept.includes('text/html');
};

const toGatewayPath = (url: string): string => {
  if (url.startsWith('/strategy-studio') || url.startsWith('/cloud')) {
    return url;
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
  const upstream = new URL(`${target.replace(/\/$/, '')}${upstreamPath}`);
  const headers: IncomingHttpHeaders = { ...req.headers };
  delete headers.host;
  delete headers['content-length'];

  await new Promise<void>((resolve, reject) => {
    const request = (upstream.protocol === 'https:' ? httpsRequest : httpRequest)(upstream, {
      method: req.method,
      headers,
    });
    let responseStarted = false;
    let settled = false;
    const finish = () => {
      if (!settled) {
        settled = true;
        resolve();
      }
    };
    const fail = (error: Error) => {
      if (settled) {
        return;
      }
      settled = true;
      reject(error);
    };
    const abortUpstream = () => {
      if (!request.destroyed) {
        request.destroy();
      }
      finish();
    };

    req.once('aborted', abortUpstream);
    res.once('close', () => {
      if (!res.writableEnded) {
        abortUpstream();
      }
    });
    request.once('error', (error) => {
      if (responseStarted || req.destroyed || res.destroyed) {
        if (!res.destroyed) {
          res.destroy(error);
        }
        finish();
        return;
      }
      fail(error);
    });
    request.once('response', (upstreamResponse) => {
      responseStarted = true;
      res.statusCode = upstreamResponse.statusCode ?? 502;
      Object.entries(upstreamResponse.headers).forEach(([key, value]) => {
        if (value !== undefined) {
          res.setHeader(key, value);
        }
      });
      upstreamResponse.once('error', (error) => {
        if (!res.destroyed) {
          res.destroy(error);
        }
        finish();
      });
      upstreamResponse.once('end', finish);
      upstreamResponse.pipe(res);
    });
    request.setTimeout(0);
    request.end(body);
  });
};

export default defineConfig({
  plugins: [
    react(),
    {
      name: 'studio-gateway-first-proxy',
      configureServer(server) {
        server.middlewares.use(async (req, res, next) => {
          if (!isGatewayHttpProxyPath(req.url) || isHtmlNavigationRequest(req)) {
            next();
            return;
          }
          const body = await readRequestBody(req);
          try {
            await proxyFetch(req, res, gatewayProxyTarget, toGatewayPath(req.url ?? '/'), body);
          } catch (error) {
            if (req.destroyed || res.destroyed) {
              return;
            }
            console.error(`[vite] studio gateway proxy failed for ${req.url}`, error);
            if (!res.headersSent) {
              res.statusCode = 502;
              res.setHeader('content-type', 'application/json');
            }
            res.end(
              JSON.stringify({
                detail: 'Cloud Gateway is unavailable.'
              })
            );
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
        changeOrigin: true,
        // Agent dialogs receive LLM completion and run-state updates through
        // /agents/ws/events.  Without WebSocket proxying, HTTP mutations work
        // but the dialog cannot receive those server-pushed updates.
        ws: true
      },
      '/ws/events': {
        target: gatewayProxyTarget,
        changeOrigin: true,
        ws: true,
        rewrite: () => '/strategy-studio/ws/events'
      }
    }
  }
});
