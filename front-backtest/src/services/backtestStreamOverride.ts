import { resolveWsUrl } from './config.js';
import type { WebSocketSubscription } from './websocketHub.js';

type TokenProvider = () => string | null;

interface SubscribeOptions {
  name: string;
  path?: string;
  tokenProvider: TokenProvider;
  onOpen?: (event: Event) => void;
  onMessage?: (data: string) => void;
  onError?: (event: Event) => void;
  onClose?: (event: CloseEvent) => void;
}

export function installBacktestDirectStreamOverride(): void {
  const subscribeOverride = (options: SubscribeOptions): WebSocketSubscription => {
    let socket: WebSocket | null = null;
    let currentRunId: string | null = null;

    const cleanup = () => {
      try {
        if (socket) {
          socket.removeEventListener('open', handleOpen);
          socket.removeEventListener('message', handleMessage);
          socket.removeEventListener('error', handleError);
          socket.removeEventListener('close', handleClose);
          socket.close();
        }
      } catch {}
      socket = null;
    };

    const connect = (runId: string) => {
      cleanup();
      currentRunId = runId;
      const path = `/api/backtests/${runId}/stream`;
      let url = resolveWsUrl(path);
      const token = options.tokenProvider?.() ?? null;
      if (token) {
        try {
          const parsed = new URL(url, typeof window !== 'undefined' ? window.location.href : 'ws://localhost/');
          parsed.searchParams.set('token', token);
          url = parsed.toString();
        } catch {
          const sep = url.includes('?') ? '&' : '?';
          url = `${url}${sep}token=${encodeURIComponent(token)}`;
        }
      }
      try {
        socket = new WebSocket(url);
      } catch (error) {
        // eslint-disable-next-line no-console
        console.warn('[BacktestStreamOverride] failed to construct WebSocket', error);
        socket = null;
        return;
      }
      socket.addEventListener('open', handleOpen);
      socket.addEventListener('message', handleMessage);
      socket.addEventListener('error', handleError);
      socket.addEventListener('close', handleClose);
    };

    const handleOpen = (event: Event) => {
      options.onOpen?.(event);
    };

    const handleMessage = (event: MessageEvent<string>) => {
      const data = typeof event.data === 'string' ? event.data : String(event.data ?? '');
      options.onMessage?.(data);
    };

    const handleError = (event: Event) => {
      options.onError?.(event);
    };

    const handleClose = (event: CloseEvent) => {
      options.onClose?.(event);
    };

    const send = (message: unknown): boolean => {
      // 识别订阅消息以建立到指定 runId 的直连
      try {
        const payload = typeof message === 'string' ? JSON.parse(message) : (message as Record<string, unknown>);
        const action = String((payload?.['action'] ?? '') as string).toLowerCase();
        const runIdCandidate = (payload?.['runId'] ?? payload?.['run_id']) as string | undefined;
        if (action === 'subscribe' && runIdCandidate && runIdCandidate !== currentRunId) {
          connect(runIdCandidate);
          return true;
        }
      } catch {}
      // 直连流不需要向服务端发送订阅或心跳，忽略
      return Boolean(socket && socket.readyState === WebSocket.OPEN);
    };

    const isOpen = () => Boolean(socket && socket.readyState === WebSocket.OPEN);

    const dispose = () => {
      cleanup();
    };

    // 初始不连接，等待上层发送 { action: 'subscribe', runId }
    return { send, isOpen, dispose };
  };

  (globalThis as unknown as { __ALGOTRADER_BACKTEST_SUBSCRIBE__?: typeof subscribeOverride }).__ALGOTRADER_BACKTEST_SUBSCRIBE__ = subscribeOverride;
}

export default installBacktestDirectStreamOverride;