import { useEffect, useRef } from 'react';
import { useStore } from 'react-redux';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import type { RootState } from '@store/index';
import {
  handleStreamEvent,
  incrementReconnectAttempt,
  setStreamState
} from '@store/slices/backtestSlice';
import {
  MANAGED_WS_HEARTBEAT_INTERVAL_MS,
  isAuthenticationFailureCloseEvent,
  subscribeWebSocket,
  type WebSocketSubscription
} from '@services/websocketHub';
import type {
  BacktestStreamEnvelope,
  BacktestStreamEvent,
  BacktestStreamEventType,
  BacktestStreamState
} from '../types';

const HEARTBEAT_INTERVAL = MANAGED_WS_HEARTBEAT_INTERVAL_MS;

const resolveEventType = (envelope: BacktestStreamEnvelope): BacktestStreamEventType => {
  const rawType = (envelope.event ?? envelope.type ?? envelope.action ?? '').toString().toLowerCase();
  switch (rawType) {
    case 'log':
    case 'logs':
      return 'log';
    case 'metric':
    case 'metrics':
      return Array.isArray(envelope.payload) ? 'metrics' : 'metric';
    case 'account':
    case 'position':
      return 'account';
    case 'bar':
    case 'candlestick':
    case 'kline':
      return 'bar';
    case 'bars':
    case 'candlesticks':
    case 'klines':
      return 'bars';
    case 'artifact':
    case 'artifacts':
      return Array.isArray(envelope.payload) ? 'artifacts' : 'artifact';
    case 'history':
      return 'history';
    case 'heartbeat':
    case 'ping':
    case 'pong':
      return 'heartbeat';
    case 'status':
    default:
      return 'status';
  }
};

const normalizeEvent = (
  data: string,
  fallbackRunId: string | null
): BacktestStreamEvent | null => {
  let parsed: BacktestStreamEnvelope;
  try {
    parsed = JSON.parse(data) as BacktestStreamEnvelope;
  } catch (error) {
    return null;
  }
  const runId =
    (typeof parsed.runId === 'string' && parsed.runId) ||
    (typeof parsed.run_id === 'string' && parsed.run_id) ||
    fallbackRunId;
  if (!runId) {
    return null;
  }
  const payload = parsed.payload ?? parsed.data ?? parsed;
  const type = resolveEventType(parsed);
  return {
    runId,
    type,
    payload,
    receivedAt: Date.now()
  };
};

type SubscribeFn = typeof subscribeWebSocket;

const resolveSubscriber = (): SubscribeFn => {
  const override = (globalThis as {
    __ALGOTRADER_BACKTEST_SUBSCRIBE__?: SubscribeFn;
  }).__ALGOTRADER_BACKTEST_SUBSCRIBE__;
  return typeof override === 'function' ? override : subscribeWebSocket;
};

interface UseBacktestStreamResult extends BacktestStreamState {}

export function useBacktestStream(runId: string | null): UseBacktestStreamResult {
  const dispatch = useAppDispatch();
  const store = useStore<RootState>();
  const streamState = useAppSelector((state) => state.backtest.stream);
  const subscriptionRef = useRef<WebSocketSubscription | null>(null);
  const heartbeatRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const lastSubscribedRunIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (!runId) {
      lastSubscribedRunIdRef.current = null;
      if (subscriptionRef.current) {
        subscriptionRef.current.dispose();
        subscriptionRef.current = null;
      }
      if (heartbeatRef.current) {
        clearInterval(heartbeatRef.current);
        heartbeatRef.current = null;
      }
      dispatch(setStreamState({ status: 'idle', runId: null }));
      return;
    }

    dispatch(setStreamState({ status: 'connecting', runId, error: undefined }));

    const subscribe = resolveSubscriber();
    const subscription = subscribe({
      name: 'backtest-events',
      path: '/ws/backtests',
      tokenProvider: () => store.getState().auth.token,
      onOpen: () => {
        dispatch(setStreamState({ status: 'connected', runId, error: undefined }));
        lastSubscribedRunIdRef.current = runId;
        const payload = {
          action: 'subscribe',
          topic: 'backtest',
          runId
        };
        if (subscription.isOpen()) {
          subscription.send(payload);
        }
        if (heartbeatRef.current) {
          clearInterval(heartbeatRef.current);
        }
        heartbeatRef.current = setInterval(() => {
          if (subscriptionRef.current?.isOpen()) {
            subscriptionRef.current.send({ action: 'ping', runId });
          }
        }, HEARTBEAT_INTERVAL);
      },
      onMessage: (message) => {
        const event = normalizeEvent(message, runId);
        if (event) {
          dispatch(handleStreamEvent(event));
        }
      },
      onClose: (event) => {
        if (heartbeatRef.current) {
          clearInterval(heartbeatRef.current);
          heartbeatRef.current = null;
        }
        const isAuthFailure = isAuthenticationFailureCloseEvent(event);
        dispatch(
          setStreamState({
            status: isAuthFailure ? 'disconnected' : 'connecting',
            error: isAuthFailure ? 'authentication-failed' : undefined
          })
        );
        dispatch(incrementReconnectAttempt());
      },
      onError: () => {
        dispatch(setStreamState({ status: 'disconnected', error: 'stream-error' }));
      }
    });

    subscriptionRef.current = subscription;

    return () => {
      subscription.dispose();
      subscriptionRef.current = null;
      if (heartbeatRef.current) {
        clearInterval(heartbeatRef.current);
        heartbeatRef.current = null;
      }
      dispatch(setStreamState({ status: 'disconnected', runId: null }));
    };
  }, [dispatch, runId, store]);

  useEffect(() => {
    if (!runId || runId === lastSubscribedRunIdRef.current) {
      return;
    }
    const subscriber = subscriptionRef.current;
    if (subscriber?.isOpen()) {
      subscriber.send({ action: 'subscribe', topic: 'backtest', runId });
      lastSubscribedRunIdRef.current = runId;
      dispatch(setStreamState({ runId }));
    }
  }, [dispatch, runId]);

  return streamState;
}

export default useBacktestStream;