import { resolveWsUrl } from './config';

type EventHandler = (event: Event) => void;
type MessageHandler = (data: string) => void;
type CloseHandler = (event: CloseEvent) => void;
type TokenProvider = () => string | null;

interface SubscribeOptions {
  name: string;
  path?: string;
  tokenProvider?: TokenProvider;
  onOpen?: EventHandler;
  onMessage?: MessageHandler;
  onError?: EventHandler;
  onClose?: CloseHandler;
}

export interface WebSocketSubscription {
  send: (message: unknown) => boolean;
  isOpen: () => boolean;
  dispose: () => void;
}

interface ManagedSubscriber extends Omit<SubscribeOptions, 'name' | 'path'> {
  id: number;
}

const readEnvironment = (): Record<string, string | undefined> => {
  const metaEnv = (import.meta as unknown as { env?: Record<string, string | undefined> })?.env;
  if (metaEnv) {
    return metaEnv;
  }
  return (globalThis as { __VITE_ENV__?: Record<string, string | undefined> }).__VITE_ENV__ ?? {};
};

const resolveEnvValue = (keys: string[]): string | null => {
  const env = readEnvironment();
  for (const key of keys) {
    const value = env[key];
    if (typeof value === 'string' && value.trim()) {
      return value.trim();
    }
  }
  return null;
};

const readCookie = (name: string): string | null => {
  if (typeof document === 'undefined') {
    return null;
  }
  const encodedName = `${encodeURIComponent(name)}=`;
  const match = document.cookie
    .split(';')
    .map((item) => item.trim())
    .find((item) => item.startsWith(encodedName));
  if (!match) {
    return null;
  }
  const rawValue = match.slice(encodedName.length);
  try {
    return decodeURIComponent(rawValue);
  } catch {
    return rawValue;
  }
};

const resolveStoredToken = (): string | null => {
  if (typeof window === 'undefined') {
    return null;
  }

  const searchParams = new URLSearchParams(window.location.search);
  const urlToken =
    searchParams.get('token') ??
    searchParams.get('access_token') ??
    searchParams.get('ati_access_token');
  if (urlToken?.trim()) {
    return urlToken.trim();
  }

  const storageKeys = ['access_token', 'auth.token', 'ati_access_token'];
  for (const storage of [window.localStorage, window.sessionStorage]) {
    for (const key of storageKeys) {
      const value = storage.getItem(key);
      if (value?.trim()) {
        return value.trim();
      }
    }
  }

  const cookieToken = readCookie('access_token') ?? readCookie('ati_access_token');
  if (cookieToken?.trim()) {
    return cookieToken.trim();
  }

  return resolveEnvValue(['VITE_PUBLIC_ACCESS_TOKEN', 'VITE_ACCESS_TOKEN', 'PUBLIC_ACCESS_TOKEN']);
};

const resolveSocketUrl = (path: string, token: string | null): string => {
  const baseUrl = resolveWsUrl(path);
  if (!token) {
    return baseUrl;
  }
  try {
    const origin = typeof window !== 'undefined' && window.location ? window.location.href : 'ws://localhost/';
    const url = new URL(baseUrl, origin);
    url.searchParams.set('token', token);
    return url.toString();
  } catch {
    const separator = baseUrl.includes('?') ? '&' : '?';
    return `${baseUrl}${separator}token=${encodeURIComponent(token)}`;
  }
};

class ManagedWebSocket {
  private readonly path: string;
  private socket: WebSocket | null = null;
  private subscribers = new Map<number, ManagedSubscriber>();
  private nextSubscriberId = 1;
  private reconnectTimer: number | null = null;
  private reconnectDelayMs = 3000;
  private shouldReconnect = true;

  constructor(_name: string, path: string) {
    this.path = path;
  }

  subscribe(options: Omit<SubscribeOptions, 'name' | 'path'>): WebSocketSubscription {
    this.shouldReconnect = true;
    const id = this.nextSubscriberId;
    this.nextSubscriberId += 1;
    this.subscribers.set(id, { id, ...options });
    this.ensureConnection();

    if (this.isOpen()) {
      queueMicrotask(() => {
        this.subscribers.get(id)?.onOpen?.(new Event('open'));
      });
    }

    return {
      send: (message: unknown) => this.send(message),
      isOpen: () => this.isOpen(),
      dispose: () => this.removeSubscriber(id)
    };
  }

  private ensureConnection() {
    if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.open();
  }

  private open() {
    if (!this.shouldReconnect || this.socket) {
      return;
    }
    const socket = new WebSocket(resolveSocketUrl(this.path, this.resolveToken()));
    this.socket = socket;
    socket.addEventListener('open', this.handleOpen);
    socket.addEventListener('message', this.handleMessage);
    socket.addEventListener('error', this.handleError);
    socket.addEventListener('close', this.handleClose);
  }

  private resolveToken(): string | null {
    for (const subscriber of this.subscribers.values()) {
      const token = subscriber.tokenProvider?.();
      if (token?.trim()) {
        return token.trim();
      }
    }
    return resolveStoredToken();
  }

  private handleOpen = (event: Event) => {
    this.reconnectDelayMs = 3000;
    this.subscribers.forEach((subscriber) => subscriber.onOpen?.(event));
  };

  private handleMessage = (event: MessageEvent<string>) => {
    const data = typeof event.data === 'string' ? event.data : String(event.data ?? '');
    this.subscribers.forEach((subscriber) => subscriber.onMessage?.(data));
  };

  private handleError = (event: Event) => {
    this.subscribers.forEach((subscriber) => subscriber.onError?.(event));
  };

  private handleClose = (event: CloseEvent) => {
    this.teardownSocket();
    this.subscribers.forEach((subscriber) => subscriber.onClose?.(event));
    if (this.subscribers.size && this.shouldReconnect) {
      this.scheduleReconnect();
    }
  };

  private scheduleReconnect() {
    if (this.reconnectTimer !== null) {
      return;
    }
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      this.ensureConnection();
    }, this.reconnectDelayMs);
    this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, 15000);
  }

  private send(message: unknown): boolean {
    if (!this.socket || this.socket.readyState !== WebSocket.OPEN) {
      return false;
    }
    this.socket.send(typeof message === 'string' ? message : JSON.stringify(message));
    return true;
  }

  private isOpen(): boolean {
    return Boolean(this.socket && this.socket.readyState === WebSocket.OPEN);
  }

  private removeSubscriber(id: number) {
    this.subscribers.delete(id);
    if (this.subscribers.size === 0) {
      this.close();
    }
  }

  close() {
    this.shouldReconnect = false;
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    const socket = this.socket;
    if (socket?.readyState === WebSocket.CONNECTING) {
      socket.addEventListener('open', () => socket.close(), { once: true });
    } else if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CLOSING)) {
      socket.close();
    }
    this.teardownSocket();
  }

  hasSubscribers(): boolean {
    return this.subscribers.size > 0;
  }

  disposeAll(): void {
    this.subscribers.clear();
    this.close();
  }

  private teardownSocket() {
    if (!this.socket) {
      return;
    }
    this.socket.removeEventListener('open', this.handleOpen);
    this.socket.removeEventListener('message', this.handleMessage);
    this.socket.removeEventListener('error', this.handleError);
    this.socket.removeEventListener('close', this.handleClose);
    this.socket = null;
  }
}

class WebSocketHub {
  private readonly connections = new Map<string, ManagedWebSocket>();

  subscribe(options: SubscribeOptions): WebSocketSubscription {
    const path = options.path ?? '/ws/events';
    const key = path;
    let connection = this.connections.get(key);
    if (!connection) {
      connection = new ManagedWebSocket(options.name, path);
      this.connections.set(key, connection);
    }

    const subscription = connection.subscribe({
      tokenProvider: options.tokenProvider,
      onOpen: options.onOpen,
      onMessage: options.onMessage,
      onError: options.onError,
      onClose: options.onClose
    });

    return {
      send: subscription.send,
      isOpen: subscription.isOpen,
      dispose: () => {
        subscription.dispose();
        if (!connection?.hasSubscribers()) {
          this.connections.delete(key);
        }
      }
    };
  }

  disposeAll(): void {
    for (const connection of this.connections.values()) {
      connection.disposeAll();
    }
    this.connections.clear();
  }
}

const hub = new WebSocketHub();

export const subscribeWebSocket = (options: SubscribeOptions): WebSocketSubscription => hub.subscribe(options);

const disposeManagedWebSockets = () => {
  hub.disposeAll();
};

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', disposeManagedWebSockets);
  window.addEventListener('beforeunload', disposeManagedWebSockets);
}
