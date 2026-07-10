import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { ToastDebugPayload, removeToast } from '@store/toastSlice';
import { getRecentStudioApiFailures, submitStudioIssueReport, StudioIssueReportPayload } from '@services/studioApi';
import styles from './ToastCenter.module.css';

interface ToastCenterProps {
  position?: 'top-right';
}

interface ToastMessageProps {
  id: string;
  title?: string;
  message: string;
  variant: 'success' | 'error' | 'info' | 'warning';
  statusCode?: number;
  debug?: ToastDebugPayload;
  duration?: number;
  onDismiss: (id: string) => void;
}

const recentConsoleMessages: string[] = [];
const MAX_CONSOLE_MESSAGES = 30;

const recordConsole = (level: string, args: unknown[]) => {
  const rendered = args.map((item) => {
    if (item instanceof Error) return `${item.name}: ${item.message}\n${item.stack ?? ''}`.trim();
    if (typeof item === 'string') return item;
    try {
      return JSON.stringify(item);
    } catch {
      return String(item);
    }
  }).join(' ');
  recentConsoleMessages.push(`[${new Date().toISOString()}] ${level}: ${rendered}`);
  if (recentConsoleMessages.length > MAX_CONSOLE_MESSAGES) {
    recentConsoleMessages.splice(0, recentConsoleMessages.length - MAX_CONSOLE_MESSAGES);
  }
};

(['error', 'warn'] as const).forEach((level) => {
  const original = console[level].bind(console);
  console[level] = (...args: unknown[]) => {
    recordConsole(level, args);
    original(...args);
  };
});

window.addEventListener('error', (event) => {
  const target = event.target;
  if (target && target !== window && target instanceof HTMLElement) {
    const resourceUrl = target.getAttribute('src') || target.getAttribute('href') || target.getAttribute('data') || '';
    recordConsole('error', [`resource load failed: ${target.tagName.toLowerCase()} ${resourceUrl || '(unknown resource)'}`]);
    return;
  }
  recordConsole('error', [
    event.error ?? event.message,
    event.filename ? `at ${event.filename}:${event.lineno}:${event.colno}` : ''
  ]);
}, true);
window.addEventListener('unhandledrejection', (event) => {
  recordConsole('error', [event.reason]);
});

const priorityFromStatus = (statusCode?: number): string => {
  if (!statusCode) return 'runtime';
  if (statusCode >= 400 && statusCode < 500) return '4xx';
  return String(statusCode);
};

const buildIssuePayload = (
  message: string,
  title: string | undefined,
  statusCode: number | undefined,
  debug: ToastDebugPayload | undefined
): StudioIssueReportPayload => {
  const path = window.location.pathname || '/';
  const segments = path.split('/').filter(Boolean);
  const recentApiFailures = getRecentStudioApiFailures();
  const latestApiFailure = recentApiFailures[recentApiFailures.length - 1] ?? null;
  return {
    source: 'studio',
    origin: 'user_submitted',
    categorySystem: 'studio',
    categoryModule: segments[0] ?? 'workflows',
    categoryPage: path,
    priority: priorityFromStatus(statusCode),
    page: debug?.page || window.location.href,
    action: debug?.action || title || message,
    message,
    frontendError: debug?.result || message,
    backendError: debug?.response ?? null,
    consoleTrace: debug?.console || recentConsoleMessages.slice(-10).join('\n') || null,
    backendTrace: debug?.backendTrace ?? null,
    request: debug?.request
      ? { text: debug.request }
      : latestApiFailure
        ? { method: latestApiFailure.method, url: latestApiFailure.url, path: latestApiFailure.path }
        : {},
    response: debug?.response
      ? { status: statusCode, text: debug.response }
      : latestApiFailure
        ? { status: latestApiFailure.status, text: latestApiFailure.responseText, message: latestApiFailure.message }
        : {},
    context: {
      expected: debug?.expected ?? null,
      recentApiFailures,
      userAgent: window.navigator.userAgent,
      timestamp: new Date().toISOString()
    }
  };
};

const issueText = (payload: StudioIssueReportPayload): string => [
  ['页面', payload.page],
  ['来源', payload.origin],
  ['分类', [payload.categorySystem, payload.categoryModule, payload.categoryPage].filter(Boolean).join(' / ')],
  ['优先级', payload.priority],
  ['操作', payload.action],
  ['错误信息', payload.message],
  ['前端错误', payload.frontendError],
  ['后端错误', payload.backendError],
  ['Console Trace', payload.consoleTrace],
  ['后端 Trace', payload.backendTrace],
  ['请求', JSON.stringify(payload.request ?? {}, null, 2)],
  ['响应', JSON.stringify(payload.response ?? {}, null, 2)]
]
  .filter(([, value]) => typeof value === 'string' && value.trim().length > 0)
  .map(([label, value]) => `${label}: ${String(value).trim()}`)
  .join('\n\n');

const ToastMessage = ({ id, title, message, variant, statusCode, debug, onDismiss }: ToastMessageProps) => {
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [submitFailed, setSubmitFailed] = useState(false);
  const issuePayload = useMemo(
    () => buildIssuePayload(message, title, statusCode, debug),
    [debug, message, statusCode, title]
  );
  const detailText = useMemo(() => issueText(issuePayload), [issuePayload]);
  const handleCopy = async () => {
    await navigator.clipboard.writeText(detailText);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1200);
  };

  const handleSubmit = async () => {
    try {
      await submitStudioIssueReport(issuePayload);
      setSubmitted(true);
      setSubmitFailed(false);
    } catch (error) {
      recordConsole('error', [error]);
      setSubmitFailed(true);
    }
  };

  return (
    <div className={`${styles.toast} ${styles[variant]}`}>
      <div className={styles.header}>
        <div className={styles.title}>{title || variant.toUpperCase()}</div>
        <button type="button" className={styles.close} onClick={() => onDismiss(id)} aria-label="Dismiss notification">×</button>
      </div>
      <div className={styles.body}>
        <div className={styles.content}>
          <div className={styles.message}>
          {typeof statusCode === 'number' ? <span className={styles.statusCode}>{statusCode}</span> : null}
          <span>{message}</span>
          </div>
          {variant === 'error' ? (
            <div className={styles.actions}>
              <button type="button" onClick={() => setExpanded((value) => !value)}>{expanded ? '隐藏调试信息' : '显示调试信息'}</button>
              <button type="button" onClick={() => void handleCopy()}>{copied ? '已复制' : '复制错误信息'}</button>
              <button type="button" onClick={() => void handleSubmit()}>{submitted ? '已提交' : submitFailed ? '提交失败' : '一键提交 issue'}</button>
            </div>
          ) : null}
          {expanded && variant === 'error' ? <pre className={styles.debug}>{detailText}</pre> : null}
        </div>
      </div>
    </div>
  );
};

const ToastCenter = ({ position = 'top-right' }: ToastCenterProps) => {
  const dispatch = useAppDispatch();
  const toasts = useAppSelector((state) => state.toast.items);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const handleDismiss = useCallback((id: string) => {
    dispatch(removeToast(id));
  }, [dispatch]);

  useEffect(() => {
    if (!toasts.length) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        handleDismiss(toasts[toasts.length - 1].id);
      }
    };
    const onPointerDown = (event: PointerEvent) => {
      if (event.target instanceof Node && containerRef.current?.contains(event.target)) return;
      toasts.forEach((toast) => handleDismiss(toast.id));
    };
    window.addEventListener('keydown', onKeyDown);
    document.addEventListener('pointerdown', onPointerDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('pointerdown', onPointerDown);
    };
  }, [handleDismiss, toasts]);

  if (!toasts.length) {
    return null;
  }

  return (
    <div ref={containerRef} className={`${styles.toastContainer} ${styles[position]}`}>
      {toasts.map((toast) => (
        <ToastMessage
          key={toast.id}
          id={toast.id}
          title={toast.title}
          message={toast.message}
          variant={toast.variant}
          statusCode={toast.statusCode}
          debug={toast.debug}
          duration={toast.duration}
          onDismiss={handleDismiss}
        />
      ))}
    </div>
  );
};

export default ToastCenter;
