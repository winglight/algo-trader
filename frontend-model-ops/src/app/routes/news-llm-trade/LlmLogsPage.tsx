import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNewsLlmLogs,
  fetchNewsLlmRuns,
  regenerateNewsLlmRunSignals,
  resendNewsLlmRunToStrategy,
  retryNewsLlmRun,
  type NewsLlmLogEntry,
  type NewsLlmRunEntry,
  type NewsLlmRunSignal
} from '@services/newsLlmTrade';

const formatTimestamp = (value?: string | null): string => {
  if (!value) {
    return '—';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return `${parsed.toLocaleDateString()} ${parsed.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  })}`;
};

const formatDuration = (value?: number | null): string => {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    return '—';
  }
  if (value < 1000) {
    return `${Math.round(value)} ms`;
  }
  return `${(value / 1000).toFixed(1)} s`;
};

const stringifyPayload = (value: unknown): string => {
  if (value == null) {
    return '—';
  }
  if (typeof value === 'string') {
    return value;
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
};

const safeJsonParse = (value?: string | null): unknown => {
  if (!value) {
    return null;
  }
  try {
    return JSON.parse(value);
  } catch {
    return null;
  }
};

const formatConfidence = (value?: number | null): string =>
  typeof value === 'number' && Number.isFinite(value) ? `${(value * 100).toFixed(0)}%` : '—';

const formatNumeric = (value?: number | null): string =>
  typeof value === 'number' && Number.isFinite(value) ? String(value) : '—';

const statusBadgeClass = (value: string): string => {
  const normalized = value.trim().toLowerCase();
  if (!normalized || normalized.includes('fail') || normalized.includes('error')) {
    return styles.badgeMuted;
  }
  return styles.badge;
};

const actionClassName = (value: string): string => {
  const normalized = value.trim().toLowerCase();
  if (normalized === 'buy') {
    return styles.valueBuy;
  }
  if (normalized === 'sell') {
    return styles.valueSell;
  }
  if (normalized === 'hold') {
    return styles.valueHold;
  }
  return '';
};

const extractStrategyDispatchPayloads = (run: NewsLlmRunEntry): Record<string, unknown>[] => {
  const raw = (run.requestPayload as { strategy_dispatch_payloads?: unknown } | undefined)?.strategy_dispatch_payloads;
  if (!Array.isArray(raw)) {
    return [];
  }
  return raw.filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object');
};

const buildExecutionPayloads = (signals: NewsLlmRunSignal[]): Record<string, unknown>[] =>
  signals.map((signal) => ({
    symbol: signal.symbol,
    action: signal.action,
    qty: signal.qty ?? null,
    sl: signal.sl ?? null,
    tp: signal.tp ?? null,
    confidence: signal.confidence ?? null,
    executionStatus: signal.executionStatus ?? null,
    executionOrderId: signal.executionOrderId ?? null,
    executionReason: signal.executionReason ?? null
  }));

const extractAttachmentNames = (request: unknown): string[] => {
  if (!request || typeof request !== 'object') {
    return [];
  }
  const attachments = (request as { attachments?: unknown }).attachments;
  if (!Array.isArray(attachments)) {
    return [];
  }
  return attachments
    .map((entry) =>
      entry && typeof entry === 'object' ? String((entry as { name?: unknown }).name ?? '').trim() : ''
    )
    .filter((entry) => entry.length > 0);
};

const extractPromptText = (request: unknown, fallback: string | null | undefined): string => {
  if (request && typeof request === 'object') {
    const prompt = (request as { prompt?: unknown }).prompt;
    if (typeof prompt === 'string' && prompt.trim()) {
      return prompt;
    }
  }
  return fallback ?? '—';
};

const renderSignalSummary = (signal: NewsLlmRunSignal, fallback: string | null | undefined) => (
  <div className={styles.timelineBlock} key={signal.signalId}>
    <div className={styles.timelineRow}>
      <span className={styles.timelineLabel}>信号</span>
      <span className={`${styles.timelineValue} ${actionClassName(signal.action)}`.trim()}>
        {signal.symbol} · {signal.action}
      </span>
    </div>
    <div className={styles.timelineMeta}>
      <span>置信度 {formatConfidence(signal.confidence)}</span>
      <span>QTY {formatNumeric(signal.qty)}</span>
      <span>SL {formatNumeric(signal.sl)}</span>
      <span>TP {formatNumeric(signal.tp)}</span>
    </div>
    <div className={styles.timelineText}>{signal.strategy ?? fallback ?? '—'}</div>
  </div>
);

function NewsLlmTradeLogsPage() {
  const [page, setPage] = useState(1);
  const [pageSize] = useState(20);
  const [pageInput, setPageInput] = useState('1');
  const [logs, setLogs] = useState<NewsLlmLogEntry[]>([]);
  const [total, setTotal] = useState(0);
  const [runs, setRuns] = useState<NewsLlmRunEntry[]>([]);
  const [runsPage, setRunsPage] = useState(1);
  const [runsPageInput, setRunsPageInput] = useState('1');
  const [actionStatus, setActionStatus] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadLogs = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await fetchNewsLlmLogs({ page, pageSize });
      setLogs(response.items);
      setTotal(response.total);
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取日志失败');
    } finally {
      setLoading(false);
    }
  }, [page, pageSize]);

  const loadRuntime = useCallback(async () => {
    try {
      const response = await fetchNewsLlmRuns(120);
      const sorted = [...response.items].sort((left, right) => {
        const leftValue = Date.parse(left.updatedAt ?? left.createdAt ?? '') || 0;
        const rightValue = Date.parse(right.updatedAt ?? right.createdAt ?? '') || 0;
        return rightValue - leftValue;
      });
      setRuns(sorted);
    } catch (_error) {
      return;
    }
  }, []);

  const runAction = useCallback(
    async (action: () => Promise<unknown>, successMessage: string) => {
      setActionStatus('处理中…');
      try {
        await action();
        setActionStatus(successMessage);
        await loadRuntime();
      } catch (err) {
        setActionStatus(err instanceof Error ? err.message : '操作失败');
      }
    },
    [loadRuntime]
  );

  useEffect(() => {
    void loadLogs();
  }, [loadLogs]);

  useEffect(() => {
    void loadRuntime();
  }, [loadRuntime]);

  const totalPages = useMemo(() => Math.max(1, Math.ceil(total / pageSize)), [pageSize, total]);

  useEffect(() => {
    setPageInput(String(page));
  }, [page]);

  useEffect(() => {
    setRunsPageInput(String(runsPage));
  }, [runsPage]);

  const runsPageSize = 8;
  const runsTotalPages = useMemo(() => Math.max(1, Math.ceil(runs.length / runsPageSize)), [runs.length]);
  const visibleRuns = useMemo(() => {
    const offset = (runsPage - 1) * runsPageSize;
    return runs.slice(offset, offset + runsPageSize);
  }, [runs, runsPage]);

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="News LLM Trade"
        description="查看新闻抓取、AI 分析、信号生成与策略处理日志。"
        actions={[
          {
            label: loading ? '刷新中…' : '刷新日志',
            variant: 'outline',
            onClick: () => {
              void loadLogs();
              void loadRuntime();
            },
            disabled: loading
          }
        ]}
      />
      <div className={styles.pageContent}>
        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>任务与处理日志</h2>
            </div>
          </div>
          {actionStatus ? <div className={styles.sectionHint}>{actionStatus}</div> : null}
          <div className={styles.logCardList}>
            {runs.length === 0 ? <div className={styles.emptyCell}>暂无任务记录。</div> : null}
            {visibleRuns.map((run) => {
              const dispatchPayloads = extractStrategyDispatchPayloads(run);
              const executionPayloads = buildExecutionPayloads(run.signals);
              return (
                <article key={run.runId} className={styles.logCard}>
                  <div className={styles.logCardHeader}>
                    <div className={styles.logCardTitleBlock}>
                      <div className={styles.logCardTitle}>
                        {run.symbol ?? '未指定标的'} · {run.trigger}
                      </div>
                      <div className={styles.logCardMeta}>
                        <span>{formatTimestamp(run.updatedAt ?? run.createdAt)}</span>
                        {run.promptId ? <span>模板 {run.promptId}</span> : null}
                        {run.llmLogId ? <span>LLM Log {run.llmLogId}</span> : null}
                        <span>信号 {run.signals.length}</span>
                      </div>
                    </div>
                    <span className={`${styles.badge} ${statusBadgeClass(run.status)}`}>{run.status}</span>
                  </div>

                  <div className={styles.timelineList}>
                    <div className={styles.timelineBlock}>
                      <div className={styles.timelineRow}>
                        <span className={styles.timelineLabel}>调度</span>
                        <span className={styles.timelineValue}>{run.trigger}</span>
                      </div>
                      <div className={styles.timelineMeta}>
                        <span>状态 {run.status}</span>
                        <span>时间 {formatTimestamp(run.updatedAt ?? run.createdAt)}</span>
                      </div>
                    </div>

                    {run.signals.length > 0
                      ? run.signals.map((signal) => renderSignalSummary(signal, run.message))
                      : (
                        <div className={styles.timelineBlock}>
                          <div className={styles.timelineRow}>
                            <span className={styles.timelineLabel}>分析</span>
                            <span className={styles.timelineValue}>未生成有效信号</span>
                          </div>
                          <div className={styles.timelineText}>{run.message ?? '—'}</div>
                        </div>
                      )}

                    <div className={styles.timelineBlock}>
                      <div className={styles.timelineRow}>
                        <span className={styles.timelineLabel}>策略处理</span>
                        <span className={styles.timelineValue}>
                          {run.signals.some((signal) => signal.executionStatus) ? '已回传处理结果' : '待处理'}
                        </span>
                      </div>
                      <div className={styles.timelineMeta}>
                        {run.signals.map((signal) => (
                          <span key={`${run.runId}-${signal.signalId}-execution`}>
                            {signal.symbol} {signal.executionStatus ?? 'pending'} {signal.executionOrderId != null ? `#${signal.executionOrderId}` : ''}
                          </span>
                        ))}
                      </div>
                      {run.signals.some((signal) => signal.executionReason) ? (
                        <div className={styles.timelineText}>
                          {run.signals
                            .map((signal) => signal.executionReason)
                            .filter((value): value is string => Boolean(value))
                            .join('；')}
                        </div>
                      ) : null}
                    </div>
                  </div>

                  <div className={styles.detailsStack}>
                    <details className={styles.detailDisclosure}>
                      <summary className={styles.detailSummary}>查看策略信号载荷</summary>
                      <pre className={styles.codeBlock}>{stringifyPayload(dispatchPayloads)}</pre>
                    </details>
                    <details className={styles.detailDisclosure}>
                      <summary className={styles.detailSummary}>查看策略处理详情</summary>
                      <pre className={styles.codeBlock}>{stringifyPayload(executionPayloads)}</pre>
                    </details>
                    <details className={styles.detailDisclosure}>
                      <summary className={styles.detailSummary}>查看 LLM 请求/响应</summary>
                      <pre className={styles.codeBlock}>
                        {stringifyPayload({
                          requestPayload: run.requestPayload ?? null,
                          responsePayload: run.responsePayload ?? null
                        })}
                      </pre>
                    </details>
                  </div>

                  <div className={styles.buttonRow}>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => { void runAction(() => retryNewsLlmRun(run.runId), '已重新请求 AI 解析。'); }}
                    >
                      重新请求AI解析
                    </button>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => { void runAction(() => regenerateNewsLlmRunSignals(run.runId), '已重新生成交易信号。'); }}
                    >
                      重新生成交易信号
                    </button>
                    <button
                      type="button"
                      className={styles.primaryButton}
                      onClick={() => { void runAction(() => resendNewsLlmRunToStrategy(run.runId), '已重新发送给策略。'); }}
                    >
                      重新发送给策略
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
          <div className={styles.paginationBar}>
            <div className={styles.paginationInfo}>
              第 {runsPage} / {runsTotalPages} 页 · 共 {runs.length} 条
            </div>
            <div className={styles.paginationControls}>
              <input
                className={styles.pageInput}
                value={runsPageInput}
                onChange={(event) => setRunsPageInput(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key !== 'Enter') {
                    return;
                  }
                  setRunsPage(Math.min(Math.max(Number(runsPageInput) || 1, 1), runsTotalPages));
                }}
              />
              <button
                type="button"
                className={styles.pageButton}
                onClick={() => setRunsPage((prev) => Math.max(prev - 1, 1))}
                disabled={runsPage <= 1}
              >
                上一页
              </button>
              <button
                type="button"
                className={styles.pageButton}
                onClick={() => setRunsPage((prev) => Math.min(prev + 1, runsTotalPages))}
                disabled={runsPage >= runsTotalPages}
              >
                下一页
              </button>
            </div>
          </div>
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>LLM 请求日志</h2>
              <div className={styles.sectionHint}>共 {total} 条记录。</div>
            </div>
          </div>
          {error ? <div className={`${styles.statusMessage} ${styles.statusError}`}>{error}</div> : null}
          <div className={styles.logCardList}>
            {logs.length === 0 && !loading ? (
              <div className={styles.emptyCell}>暂无日志记录，调整筛选条件后重试。</div>
            ) : null}
            {logs.map((entry) => {
              const parsedRequest = safeJsonParse(entry.request);
              const parsedResponse = safeJsonParse(entry.response);
              const attachmentNames = extractAttachmentNames(parsedRequest);
              const renderedPrompt = extractPromptText(parsedRequest, entry.request);
              return (
                <article key={entry.id} className={styles.logCard}>
                  <div className={styles.logCardHeader}>
                    <div className={styles.logCardTitleBlock}>
                      <div className={styles.logCardTitle}>{entry.promptId ?? '未命名模板'}</div>
                      <div className={styles.logCardMeta}>
                        <span>{formatTimestamp(entry.createdAt)}</span>
                        <span>耗时 {formatDuration(entry.durationMs)}</span>
                        {entry.symbol ? <span>Symbol {entry.symbol}</span> : null}
                        {entry.requestId ? <span>RequestId {entry.requestId}</span> : null}
                      </div>
                    </div>
                    <span className={`${styles.badge} ${statusBadgeClass(entry.status)}`}>
                      {entry.status || 'unknown'}
                    </span>
                  </div>

                  <div className={styles.timelineList}>
                    <div className={styles.timelineBlock}>
                      <div className={styles.timelineRow}>
                        <span className={styles.timelineLabel}>Prompt</span>
                        <span className={styles.timelineValue}>已记录请求</span>
                      </div>
                      <div className={styles.timelineText}>{renderedPrompt}</div>
                    </div>
                    <div className={styles.timelineBlock}>
                      <div className={styles.timelineRow}>
                        <span className={styles.timelineLabel}>附件</span>
                        <span className={styles.timelineValue}>
                          {attachmentNames.length > 0 ? attachmentNames.join(' / ') : '未携带附件'}
                        </span>
                      </div>
                    </div>
                    <div className={styles.timelineBlock}>
                      <div className={styles.timelineRow}>
                        <span className={styles.timelineLabel}>响应</span>
                        <span className={styles.timelineValue}>{entry.status || 'unknown'}</span>
                      </div>
                      <div className={styles.timelineText}>{stringifyPayload(parsedResponse ?? entry.response)}</div>
                    </div>
                    {entry.error ? (
                      <div className={styles.timelineBlock}>
                        <div className={styles.timelineRow}>
                          <span className={styles.timelineLabel}>错误</span>
                          <span className={styles.timelineValue}>请求失败</span>
                        </div>
                        <div className={styles.timelineText}>{entry.error}</div>
                      </div>
                    ) : null}
                  </div>
                </article>
              );
            })}
          </div>

          <div className={styles.paginationBar}>
            <div className={styles.paginationInfo}>
              第 {page} / {totalPages} 页 · 每页 {pageSize} 条
            </div>
            <div className={styles.paginationControls}>
              <input
                className={styles.pageInput}
                value={pageInput}
                onChange={(event) => setPageInput(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key !== 'Enter') {
                    return;
                  }
                  setPage(Math.min(Math.max(Number(pageInput) || 1, 1), totalPages));
                }}
              />
              <button
                type="button"
                className={styles.pageButton}
                onClick={() => setPage((prev) => Math.max(prev - 1, 1))}
                disabled={page <= 1 || loading}
              >
                上一页
              </button>
              <button
                type="button"
                className={styles.pageButton}
                onClick={() => setPage((prev) => Math.min(prev + 1, totalPages))}
                disabled={loading || page >= totalPages}
              >
                下一页
              </button>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}

export default NewsLlmTradeLogsPage;
