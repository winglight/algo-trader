import { resolveWsUrl } from './config.js';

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

  private reconnectTimer: number | null = null;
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

  private readonly heartbeatInterval = 30000;

  private shouldReconnect = true;

  constructor(name: string, path: string) {
    this.name = name;
    this.path = path;
  }

  subscribe(handlers: SubscriberHandlers): WebSocketSubscription {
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
    if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.open();
  }

  private open() {
    if (this.socket) {
      return;
    }

    const token = this.resolveToken();
    if (!token) {
      this.scheduleReconnect();
      return;
    }

    if (this.lastResolvedToken !== token) {
      this.resetFailureState();
      this.lastResolvedToken = token;
    }

    if (!this.shouldReconnect || this.inFailureCooldown) {
      this.scheduleReconnect();
      return;
    }

    const resolved = this.resolveSocketUrl(token);
    let socket: WebSocket;
    try {
      socket = new WebSocket(resolved);
    } catch (error) {
      console.warn('Failed to open WebSocket connection on', this.name, error);
      this.socket = null;
      this.handleEarlyFailure();
      this.scheduleReconnect();
      return;
    }
    this.socket = socket;
    this.hadSuccessfulOpen = false;
    socket.addEventListener('open', this.handleOpen);
    socket.addEventListener('message', this.handleMessage);
    socket.addEventListener('error', this.handleError);
    socket.addEventListener('close', this.handleClose);
  }

  private handleOpen = (event: Event) => {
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
    const data = typeof event.data === 'string' ? event.data : String(event.data ?? '');
    this.subscribers.forEach((subscriber) => {
      subscriber.onMessage?.(data);
    });
  };

  private handleError = (event: Event) => {
    this.subscribers.forEach((subscriber) => {
      subscriber.onError?.(event);
    });
  };

  private handleClose = (event: CloseEvent) => {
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
    if (!this.shouldReconnect || this.inFailureCooldown) {
      return;
    }
    if (this.reconnectTimer !== null) {
      return;
    }
    const delay = this.reconnectDelayMs;
    this.reconnectTimer = globalThis.setTimeout(() => {
      this.reconnectTimer = null;
      if (this.subscribers.size && !this.socket) {
        this.open();
      }
    }, delay);
  }

  private resolveToken(): string | null {
    for (const subscriber of this.subscribers.values()) {
      const token = subscriber.tokenProvider();
      if (token) {
        return token;
      }
    }
    return null;
  }

  private resolveSocketUrl(token: string): string {
    const baseUrl = resolveWsUrl(this.path);
    try {
      const origin =
        typeof window !== 'undefined' && window.location
          ? window.location.href
          : 'ws://localhost/';
      const url = new URL(baseUrl, origin);
      url.searchParams.set('token', token);
      return url.toString();
    } catch (error) {
      const separator = baseUrl.includes('?') ? '&' : '?';
      return `${baseUrl}${separator}token=${encodeURIComponent(token)}`;
    }
  }

  private teardown() {
    this.stopHeartbeat();
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.clearFailureCooldown();
    this.shouldReconnect = true;
    this.consecutiveFailures = 0;
    this.reconnectDelayMs = this.baseReconnectDelay;
    if (this.socket) {
      const socket = this.socket;
      const { readyState } = socket;

      if (readyState === WebSocket.CONNECTING) {
        const abortPendingConnection = () => {
          socket.removeEventListener('open', abortPendingConnection);
          try {
            socket.close();
          } catch (error) {
            console.warn('Failed to close WebSocket during pending teardown on', this.name, error);
          }
        };
        socket.addEventListener('open', abortPendingConnection);
      }

      socket.removeEventListener('open', this.handleOpen);
      socket.removeEventListener('message', this.handleMessage);
      socket.removeEventListener('error', this.handleError);
      socket.removeEventListener('close', this.handleClose);

      if (readyState === WebSocket.OPEN || readyState === WebSocket.CLOSING) {
        socket.close();
      }

      this.socket = null;
    }
  }

  private removeSubscriber(id: number) {
    this.subscribers.delete(id);
    if (!this.subscribers.size) {
      this.teardown();
    }
  }

  private send(message: unknown): boolean {
    if (!this.socket || this.socket.readyState !== WebSocket.OPEN) {
      return false;
    }
    try {
      if (typeof message === 'string') {
        this.socket.send(message);
      } else {
        this.socket.send(JSON.stringify(message));
      }
      return true;
    } catch (error) {
      console.warn('Failed to send WebSocket message on', this.name, error);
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
    this.stopHeartbeat();
    const sendPing = () => {
      if (!this.socket || this.socket.readyState !== WebSocket.OPEN) {
        return;
      }
      try {
        this.socket.send(JSON.stringify({ action: 'ping' }));
      } catch (error) {
        console.warn('Failed to send WebSocket heartbeat on', this.name, error);
        return;
      }
      this.heartbeatTimer = window.setTimeout(sendPing, this.heartbeatInterval);
    };
    sendPing();
  }

  private stopHeartbeat() {
    if (this.heartbeatTimer !== null) {
      window.clearTimeout(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private handleEarlyFailure() {
    this.consecutiveFailures += 1;
    this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, this.maxReconnectDelay);
    if (this.consecutiveFailures >= 3) {
      this.beginFailureCooldown();
    }
  }

  private beginFailureCooldown() {
    if (this.inFailureCooldown) {
      return;
    }
    this.inFailureCooldown = true;
    this.shouldReconnect = false;
    console.warn(
      `WebSocket "${this.name}" failed to establish a connection multiple times. Switching to polling mode temporarily.`
    );
    this.failureCooldownTimer = window.setTimeout(() => {
      this.failureCooldownTimer = null;
      this.inFailureCooldown = false;
      this.shouldReconnect = true;
      this.consecutiveFailures = 0;
      this.reconnectDelayMs = this.baseReconnectDelay;
      if (this.subscribers.size && !this.socket) {
        this.ensureConnection();
      }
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
    this.hadSuccessfulOpen = false;
    this.shouldReconnect = true;
  }
}

class WebSocketHub {
  private readonly connections = new Map<string, ManagedWebSocket>();

  subscribe(options: SubscribeOptions): WebSocketSubscription {
    const path = options.path ?? '/ws/events';
    const name = options.name || 'ws';
    let connection = this.connections.get(name);
    if (!connection) {
      connection = new ManagedWebSocket(name, path);
      this.connections.set(name, connection);
    }
    const subscription = connection.subscribe({
      tokenProvider: options.tokenProvider,
      onOpen: options.onOpen,
      onMessage: options.onMessage,
      onError: options.onError,
      onClose: (event) => {
        options.onClose?.(event);
        if (!connection?.hasSubscribers()) {
          this.connections.delete(name);
        }
      }
    });
    return {
      send: subscription.send,
      isOpen: subscription.isOpen,
      dispose: () => {
        subscription.dispose();
        if (!connection?.hasSubscribers()) {
          this.connections.delete(name);
        }
      }
    };
  }
}

const hub = new WebSocketHub();

export const subscribeWebSocket = (options: SubscribeOptions): WebSocketSubscription => hub.subscribe(options);

