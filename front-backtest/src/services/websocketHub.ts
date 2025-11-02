import { resolveWsUrl } from './config.js';

export const MANAGED_WS_HEARTBEAT_INTERVAL_MS = 30000;
const DEBUG_LOGGING_ENABLED = Boolean(import.meta?.env?.DEV);

const AUTH_FAILURE_CLOSE_CODES = new Set([1008, 4401, 4403]);
const AUTH_FAILURE_REASON_PATTERN = /token (?:expired|invalid)|authentication failed/i;

export const isAuthenticationFailureCloseEvent = (event: CloseEvent | null | undefined): boolean => {
  if (!event) {
    return false;
  }
  if (AUTH_FAILURE_CLOSE_CODES.has(event.code)) {
    return true;
  }
  if (!event.reason) {
    return false;
  }
  return AUTH_FAILURE_REASON_PATTERN.test(event.reason);
};

type MessageHandler = (data: string) => void;

type EventHandler = (event: Event) => void;

type CloseHandler = (event: CloseEvent) => void;

type TokenProvider = () => string | null;

interface SubscriberHandlers {
  tokenProvider: TokenProvider;
  onOpen?: EventHandler;
  onMessage?: MessageHandler;
  onError?: EventHandler;
  onClose?: CloseHandler;
}

interface SubscribeOptions extends Omit<SubscriberHandlers, 'tokenProvider'> {
  name: string;
  path?: string;
  tokenProvider: TokenProvider;
}

export interface WebSocketSubscription {
  send: (message: unknown) => boolean;
  isOpen: () => boolean;
  dispose: () => void;
}

interface ManagedSubscriber extends SubscriberHandlers {
  id: number;
}

class ManagedWebSocket {
  private readonly name: string;

  private readonly path: string;

  private socket: WebSocket | null = null;

  private subscribers = new Map<number, ManagedSubscriber>();

  private nextSubscriberId = 1;

  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private readonly baseReconnectDelay = 5000;

  private reconnectDelayMs = this.baseReconnectDelay;

  private readonly maxReconnectDelay = 60000;

  private readonly failureCooldownMs = 60000;

  private consecutiveFailures = 0;

  private hadSuccessfulOpen = false;

  private failureCooldownTimer: number | null = null;

  private lastResolvedToken: string | null = null;

  private inFailureCooldown = false;

  private heartbeatTimer: number | null = null;

  private readonly heartbeatInterval = MANAGED_WS_HEARTBEAT_INTERVAL_MS;

  private shouldReconnect = true;

  constructor(name: string, path: string) {
    this.name = name;
    this.path = path;
    this.log('constructed with path', path);
  }

  subscribe(handlers: SubscriberHandlers): WebSocketSubscription {
    this.log('registering subscriber', this.nextSubscriberId);
    const id = this.nextSubscriberId++;
    const managed: ManagedSubscriber = { id, ...handlers };
    this.subscribers.set(id, managed);
    this.ensureConnection();
    if (this.isOpen()) {
      const invoke = () => {
        const subscriber = this.subscribers.get(id);
        if (subscriber?.onOpen) {
          subscriber.onOpen(new Event('open'));
        }
      };
      if (typeof queueMicrotask === 'function') {
        queueMicrotask(invoke);
      } else {
        globalThis.setTimeout(invoke, 0);
      }
    }
    return {
      send: (message: unknown) => this.send(message),
      isOpen: () => this.isOpen(),
      dispose: () => {
        this.removeSubscriber(id);
      }
    };
  }

  private ensureConnection() {
    this.log('ensureConnection invoked with socket state', this.socket?.readyState);
    if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
      this.log('socket already open or connecting, skipping new connection');
      return;
    }
    this.log('opening socket');
    this.open();
  }

  private open() {
    if (this.socket) {
      this.log('open called but socket already exists, aborting');
      return;
    }

    this.log('resolving token for connection');
    const token = this.resolveToken();
    if (!token) {
      this.log('no token available, scheduling reconnect');
      this.scheduleReconnect();
      return;
    }

    if (this.lastResolvedToken !== token) {
      this.resetFailureState();
      this.lastResolvedToken = token;
    }

    if (!this.shouldReconnect || this.inFailureCooldown) {
      this.log('skipping open due to reconnect guard', {
        shouldReconnect: this.shouldReconnect,
        inFailureCooldown: this.inFailureCooldown
      });
      this.scheduleReconnect();
      return;
    }

    const resolved = this.resolveSocketUrl(token);
    this.log('attempting to open websocket', {
      url: this.redactTokenFromUrl(resolved)
    });
    let socket: WebSocket;
    try {
      socket = new WebSocket(resolved);
    } catch (error) {
      this.log('failed to synchronously construct WebSocket', error);
      this.socket = null;
      this.handleEarlyFailure();
      this.scheduleReconnect();
      return;
    }
    this.socket = socket;
    this.log('WebSocket instance created');
    this.hadSuccessfulOpen = false;
    socket.addEventListener('open', this.handleOpen);
    socket.addEventListener('message', this.handleMessage);
    socket.addEventListener('error', this.handleError);
    socket.addEventListener('close', this.handleClose);
  }

  private handleOpen = (event: Event) => {
    this.log('received open event');
    this.hadSuccessfulOpen = true;
    this.consecutiveFailures = 0;
    this.reconnectDelayMs = this.baseReconnectDelay;
    this.clearFailureCooldown();
    this.subscribers.forEach((subscriber) => {
      subscriber.onOpen?.(event);
    });
    this.startHeartbeat();
  };

  private handleMessage = (event: MessageEvent<string>) => {
    this.log('received message event');
    const data = typeof event.data === 'string' ? event.data : String(event.data ?? '');
    this.subscribers.forEach((subscriber) => {
      subscriber.onMessage?.(data);
    });
  };

  private handleError = (event: Event) => {
    this.log('received error event', event);
    this.subscribers.forEach((subscriber) => {
      subscriber.onError?.(event);
    });
  };

  private handleClose = (event: CloseEvent) => {
    this.log('received close event', { code: event.code, reason: event.reason, wasClean: event.wasClean });
    this.socket = null;
    this.stopHeartbeat();
    const fatal = isAuthenticationFailureCloseEvent(event);
    const closedBeforeOpen = !this.hadSuccessfulOpen;
    this.hadSuccessfulOpen = false;
    if (fatal) {
      this.shouldReconnect = false;
      if (this.reconnectTimer !== null) {
        window.clearTimeout(this.reconnectTimer);
        this.reconnectTimer = null;
      }
      this.clearFailureCooldown();
      this.consecutiveFailures = 0;
      this.reconnectDelayMs = this.baseReconnectDelay;
    }
    this.subscribers.forEach((subscriber) => {
      subscriber.onClose?.(event);
    });
    if (this.subscribers.size && !fatal) {
      if (closedBeforeOpen) {
        this.handleEarlyFailure();
      } else {
        this.consecutiveFailures = 0;
        this.reconnectDelayMs = this.baseReconnectDelay;
      }
      this.scheduleReconnect();
    }
  };

  private scheduleReconnect() {
    this.log('scheduleReconnect called', {
      shouldReconnect: this.shouldReconnect,
      inFailureCooldown: this.inFailureCooldown,
      reconnectTimer: this.reconnectTimer,
      delay: this.reconnectDelayMs
    });
    if (!this.shouldReconnect || this.inFailureCooldown) {
      return;
    }
    if (this.reconnectTimer !== null) {
      this.log('reconnect already scheduled, skipping');
      return;
    }
    const delay = this.reconnectDelayMs;
    this.reconnectTimer = globalThis.setTimeout(() => {
      this.log('reconnect timer fired');
      this.reconnectTimer = null;
      if (this.subscribers.size && !this.socket) {
        this.log('attempting reconnect after timer');
        this.open();
      }
    }, delay);
  }

  private resolveToken(): string | null {
    this.log('resolving token from subscribers');
    for (const subscriber of this.subscribers.values()) {
      const token = subscriber.tokenProvider();
      if (token) {
        this.log('resolved token for connection');
        return token;
      }
    }
    this.log('no subscribers provided a token');
    return null;
  }

  private resolveSocketUrl(token: string): string {
    this.log('resolving socket url for token');
    const baseUrl = resolveWsUrl(this.path);
    try {
      const origin =
        typeof window !== 'undefined' && window.location
          ? window.location.href
          : 'ws://localhost/';
      const url = new URL(baseUrl, origin);
      url.searchParams.set('token', token);
      this.log('resolved url via URL constructor', this.redactTokenFromUrl(url.toString()));
      return url.toString();
    } catch (error) {
      this.log('failed to resolve url with URL constructor, falling back', error);
      const separator = baseUrl.includes('?') ? '&' : '?';
      return `${baseUrl}${separator}token=${encodeURIComponent(token)}`;
    }
  }

  private redactTokenFromUrl(url: string): string {
    try {
      const parsed = new URL(url);
      if (parsed.searchParams.has('token')) {
        parsed.searchParams.set('token', '***');
      }
      return parsed.toString();
    } catch {
      return url.replace(/token=[^&]+/g, 'token=***');
    }
  }

  private teardown() {
    this.log('teardown called');
    if (this.socket) {
      try {
        this.socket.removeEventListener('open', this.handleOpen);
        this.socket.removeEventListener('message', this.handleMessage);
        this.socket.removeEventListener('error', this.handleError);
        this.socket.removeEventListener('close', this.handleClose);
        this.socket.close();
      } catch {}
      this.socket = null;
    }
    this.stopHeartbeat();
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private removeSubscriber(id: number) {
    this.subscribers.delete(id);
    if (!this.subscribers.size) {
      this.log('no subscribers remain; tearing down connection');
      this.teardown();
    }
  }

  private send(message: unknown): boolean {
    const serialized = JSON.stringify(message);
    const open = this.isOpen();
    if (!open) {
      this.log('send skipped: socket not open');
      return false;
    }
    try {
      this.socket!.send(serialized);
      return true;
    } catch (error) {
      this.log('send errored', error);
      return false;
    }
  }

  private isOpen(): boolean {
    return Boolean(this.socket && this.socket.readyState === WebSocket.OPEN);
  }

  hasSubscribers(): boolean {
    return this.subscribers.size > 0;
  }

  private startHeartbeat() {
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
    const interval = Math.max(10_000, this.heartbeatInterval);
    this.heartbeatTimer = window.setInterval(() => {
      if (!this.socket || this.socket.readyState !== WebSocket.OPEN) {
        return;
      }
      try {
        this.socket.send(JSON.stringify({ action: 'ping' }));
      } catch {}
    }, interval);
  }

  private stopHeartbeat() {
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private handleEarlyFailure() {
    this.consecutiveFailures += 1;
    const delay = Math.min(this.maxReconnectDelay, this.baseReconnectDelay * 2 ** this.consecutiveFailures);
    this.reconnectDelayMs = delay;
    this.beginFailureCooldown();
  }

  private beginFailureCooldown() {
    if (this.inFailureCooldown) {
      return;
    }
    this.inFailureCooldown = true;
    if (this.failureCooldownTimer !== null) {
      window.clearTimeout(this.failureCooldownTimer);
      this.failureCooldownTimer = null;
    }
    this.failureCooldownTimer = window.setTimeout(() => {
      this.inFailureCooldown = false;
    }, this.failureCooldownMs);
  }

  private clearFailureCooldown() {
    if (this.failureCooldownTimer !== null) {
      window.clearTimeout(this.failureCooldownTimer);
      this.failureCooldownTimer = null;
    }
    this.inFailureCooldown = false;
  }

  private resetFailureState() {
    this.clearFailureCooldown();
    this.consecutiveFailures = 0;
    this.reconnectDelayMs = this.baseReconnectDelay;
    this.shouldReconnect = true;
  }

  private log(message: string, ...args: unknown[]) {
    if (!DEBUG_LOGGING_ENABLED) return;
    // eslint-disable-next-line no-console
    console.debug(`[ws:${this.name}] ${message}`, ...args);
  }
}

class WebSocketHub {
  private readonly connections = new Map<string, ManagedWebSocket>();

  subscribe(options: SubscribeOptions): WebSocketSubscription {
    const path = options.path ?? '/ws';
    const key = `ws:${path}`;
    let connection = this.connections.get(key);
    if (!connection) {
      connection = new ManagedWebSocket(options.name, path);
      this.connections.set(key, connection);
    }
    return connection.subscribe(options);
  }
}

const hub = new WebSocketHub();

export const subscribeWebSocket = (options: SubscribeOptions): WebSocketSubscription => hub.subscribe(options);