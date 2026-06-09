import { resolveWsUrl } from './config';

type EventHandler = (event: Event) => void;
type MessageHandler = (data: string) => void;
type CloseHandler = (event: CloseEvent) => void;

interface SubscribeOptions {
  name: string;
  path?: string;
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
    const socket = new WebSocket(resolveWsUrl(this.path));
    this.socket = socket;
    socket.addEventListener('open', this.handleOpen);
    socket.addEventListener('message', this.handleMessage);
    socket.addEventListener('error', this.handleError);
    socket.addEventListener('close', this.handleClose);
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
    if (socket && (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CLOSING)) {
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
