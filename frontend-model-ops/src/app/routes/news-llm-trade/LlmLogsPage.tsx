import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNewsLlmLogs,
  type NewsLlmLogEntry,
  fetchNewsLlmRuns,
  regenerateNewsLlmRunSignals,
  resendNewsLlmRunToStrategy,
  retryNewsLlmRun,
  type NewsLlmRunEntry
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
  const totalMs = Math.round(value);
  if (totalMs < 1000) {
    return `${totalMs} ms`;
  }
  const totalSeconds = Math.floor(totalMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) {
    return `${hours}小时${minutes}分${seconds}秒`;
  }
  if (minutes > 0) {
    return `${minutes}分${seconds}秒`;
  }
  return `${seconds}秒`;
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

const normalizeAction = (value: unknown): 'buy' | 'sell' | 'hold' | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const text = value.trim().toLowerCase();
  if (text === 'buy' || text === 'sell' || text === 'hold') {
    return text;
  }
  return null;
};

const formatFieldValue = (value: unknown): string => {
  if (value == null) {
    return '-';
  }
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
};

const formatConfidencePercent = (value: unknown): string => {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return formatFieldValue(value);
  }
  return `${(value * 100).toFixed(0)}%`;
};

const shouldHidePayloadField = (key: string): boolean => {
  const normalized = key.trim().toLowerCase();
  return normalized === 'signalid' || normalized === 'signal_id' || normalized === 'type';
};

const isWidePayloadField = (key: string): boolean => {
  const normalized = key.trim().toLowerCase();
  return normalized === 'strategy' || normalized === 'executionreason';
};

const extractStrategyDispatchPayloads = (run: NewsLlmRunEntry): Record<string, unknown>[] => {
  const payload = run.requestPayload;
  if (!payload || typeof payload !== 'object') {
    return [];
  }
  const raw = (payload as { strategy_dispatch_payloads?: unknown }).strategy_dispatch_payloads;
  if (!Array.isArray(raw)) {
    return [];
  }
  return raw.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object');
};

const extractExecutionPayloads = (run: NewsLlmRunEntry): Record<string, unknown>[] => {
  return run.signals.map((signal) => ({
    symbol: signal.symbol,
    action: signal.action,
    qty: null,
    confidence: signal.confidence ?? null,
    executionStatus: signal.executionStatus ?? null,
    executionOrderId: signal.executionOrderId ?? null,
    executionReason: signal.executionReason ?? null
  }));
};

const extractAttachmentNames = (request: unknown): string[] => {
  if (!request || typeof request !== 'object') {
    return [];
  }
  const attachments = (request as { attachments?: unknown }).attachments;
  if (!Array.isArray(attachments)) {
    return [];
  }
  return attachments
    .map((item) => {
      if (!item || typeof item !== 'object') {
        return '';
      }
      return String((item as { name?: unknown }).name ?? '').trim();
    })
    .filter((item) => item.length > 0);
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

function NewsLlmTradeLogsPage() {
  const [page, setPage] = useState(1);
  const [pageSize] = useState(20);
  const [pageInput, setPageInput] = useState('1');
  const [logs, setLogs] = useState<NewsLlmLogEntry[]>([]);
  const [total, setTotal] = useState(0);
  const [runs, setRuns] = useState<NewsLlmRunEntry[]>([]);
  const [runsPage, setRunsPage] = useState(1);
  const [runsPageInput, setRunsPageInput] = useState('1');
  const [subscribedSymbols, setSubscribedSymbols] = useState<string[]>([]);
  const [nextRuns, setNextRuns] = useState<Record<string, string>>({});
  const [actionStatus, setActionStatus] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadLogs = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await fetchNewsLlmLogs({
        page,
        pageSize
      });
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
      setRuns(response.items);
      setSubscribedSymbols(response.subscribedSymbols ?? []);
      setNextRuns(response.nextRuns ?? {});
    } catch (_error) {
      return;
    }
  }, []);

  const runAction = useCallback(async (action: () => Promise<unknown>, successMessage: string) => {
    setActionStatus('处理中…');
    try {
      await action();
      setActionStatus(successMessage);
      await loadRuntime();
    } catch (err) {
      setActionStatus(err instanceof Error ? err.message : '操作失败');
    }
  }, [loadRuntime]);

  useEffect(() => {
    void loadLogs();
  }, [loadLogs]);

  useEffect(() => {
    void loadRuntime();
  }, [loadRuntime]);

  const totalPages = useMemo(() => {
    if (pageSize <= 0) {
      return 1;
    }
    const computed = Math.ceil(total / pageSize);
    return computed > 0 ? computed : 1;
  }, [total, pageSize]);

  useEffect(() => {
    setPageInput(String(page));
  }, [page]);

  useEffect(() => {
    setRunsPageInput(String(runsPage));
  }, [runsPage]);

  const runsPageSize = 6;
  const runsTotalPages = useMemo(() => Math.max(1, Math.ceil(runs.length / runsPageSize)), [runs.length]);
  const visibleRuns = useMemo(() => {
    const offset = (runsPage - 1) * runsPageSize;
    return runs.slice(offset, offset + runsPageSize);
  }, [runs, runsPage]);

  const statusBadgeClass = (value: string) => {
    if (!value) {
      return styles.badgeMuted;
    }
    return value.toLowerCase().includes('fail') || value.toLowerCase().includes('error')
      ? styles.badgeMuted
      : styles.badge;
  };

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="News LLM Trade"
        description="查看 LLM 请求/响应日志，支持时间与状态筛选。"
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
              <h2 className={styles.sectionTitle}>任务与下游处理状态</h2>
              <div className={styles.sectionHint}>展示 trade prompt 解析任务、生成的交易信号，以及策略服务的最新处理结果。</div>
              <div className={styles.sectionHint}>
                订阅标的：{subscribedSymbols.length > 0 ? subscribedSymbols.join(', ') : '—'}
              </div>
              <div className={styles.sectionHint}>
                下次执行：
                {subscribedSymbols.length > 0
                  ? subscribedSymbols.map((symbol) => `${symbol} ${formatTimestamp(nextRuns[symbol])}`).join(' · ')
                  : '—'}
              </div>
            </div>
          </div>
          {actionStatus ? <div className={styles.sectionHint}>{actionStatus}</div> : null}
          <div className={styles.logCardList}>
            {runs.length === 0 ? <div className={styles.emptyCell}>暂无任务记录。</div> : null}
            {visibleRuns.map((run) => (
              <article key={run.runId} className={styles.logCard}>
                <div className={styles.logCardHeader}>
                  <div className={styles.logCardTitleBlock}>
                    <div className={styles.logCardTitle}>{run.symbol ?? '未指定标的'} · {run.trigger}</div>
                    <div className={styles.logCardMeta}>
                      <span>{formatTimestamp(run.updatedAt ?? run.createdAt)}</span>
                      {run.promptId ? <span>模板：{run.promptId}</span> : null}
                      {run.llmLogId ? <span>LLM Log：{run.llmLogId}</span> : null}
                      <span>信号数：{run.signals.length}</span>
                    </div>
                  </div>
                  <span className={`${styles.badge} ${statusBadgeClass(run.status)}`}>{run.status}</span>
                </div>
                <div className={styles.signalCardGrid}>
                  {run.signals.map((signal) => (
                    <div key={signal.signalId} className={styles.signalCard}>
                      <div className={styles.signalCardHeader}>
                        <strong>{signal.symbol}</strong>
                        <span className={styles.payloadChip}>{signal.action}</span>
                      </div>
                      <div className={styles.signalMetaRow}>
                        <span>置信度：{signal.confidence != null ? formatConfidencePercent(signal.confidence) : '—'}</span>
                        <span>执行：{signal.executionStatus ?? '待处理'}</span>
                        {signal.executionOrderId != null ? <span>订单：{signal.executionOrderId}</span> : null}
                      </div>
                      <div className={styles.signalReason}>{signal.strategy ?? signal.executionReason ?? run.message ?? '—'}</div>
                    </div>
                  ))}
                </div>
                <div className={`${styles.payloadStack} ${styles.payloadStackTwoColumn}`}>
                  <section className={styles.payloadSection}>
                    <div className={styles.payloadLabel}>发送给策略服务的信号载荷</div>
                    <div className={styles.payloadCardList}>
                      {extractStrategyDispatchPayloads(run).length === 0 ? (
                        <div className={styles.payloadCardEmpty}>[]</div>
                      ) : (
                        extractStrategyDispatchPayloads(run).map((payload, index) => {
                          const action = normalizeAction(payload.action);
                          return (
                            <article key={`${run.runId}-dispatch-${index}`} className={styles.payloadCard}>
                              <div className={styles.payloadFieldGrid}>
                              {Object.entries(payload).filter(([key]) => !shouldHidePayloadField(key)).map(([key, value]) => {
                                const highlight =
                                  (key === 'action' || key === 'qty') && action != null
                                    ? styles[`value${action[0].toUpperCase()}${action.slice(1)}` as const]
                                    : '';
                                const displayValue = key.toLowerCase() === 'confidence'
                                  ? formatConfidencePercent(value)
                                  : formatFieldValue(value);
                                return (
                                  <div
                                    key={key}
                                    className={`${styles.payloadItem} ${isWidePayloadField(key) ? styles.payloadItemWide : ''}`.trim()}
                                  >
                                    <span className={styles.payloadKey}>{key}</span>
                                    <span className={`${styles.payloadValue} ${highlight}`.trim()}>
                                      {displayValue}
                                    </span>
                                  </div>
                                );
                              })}
                              </div>
                            </article>
                          );
                        })
                      )}
                    </div>
                  </section>
                  <section className={styles.payloadSection}>
                    <div className={styles.payloadLabel}>策略服务处理结果</div>
                    <div className={styles.payloadCardList}>
                      {extractExecutionPayloads(run).length === 0 ? (
                        <div className={styles.payloadCardEmpty}>[]</div>
                      ) : (
                        extractExecutionPayloads(run).map((payload, index) => {
                          const action = normalizeAction(payload.action);
                          return (
                            <article key={`${run.runId}-execution-${index}`} className={styles.payloadCard}>
                              <div className={styles.payloadFieldGrid}>
                              {Object.entries(payload).filter(([key]) => !shouldHidePayloadField(key)).map(([key, value]) => {
                                const highlight =
                                  (key === 'action' || key === 'qty') && action != null
                                    ? styles[`value${action[0].toUpperCase()}${action.slice(1)}` as const]
                                    : '';
                                const displayValue = key.toLowerCase() === 'confidence'
                                  ? formatConfidencePercent(value)
                                  : formatFieldValue(value);
                                return (
                                  <div
                                    key={key}
                                    className={`${styles.payloadItem} ${isWidePayloadField(key) ? styles.payloadItemWide : ''}`.trim()}
                                  >
                                    <span className={styles.payloadKey}>{key}</span>
                                    <span className={`${styles.payloadValue} ${highlight}`.trim()}>
                                      {displayValue}
                                    </span>
                                  </div>
                                );
                              })}
                              </div>
                            </article>
                          );
                        })
                      )}
                    </div>
                  </section>
                </div>
                <div className={styles.buttonRow}>
                  <button type="button" className={styles.secondaryButton} onClick={() => { void runAction(() => retryNewsLlmRun(run.runId), '已重新请求 AI 解析。'); }}>
                    重新请求AI解析
                  </button>
                  <button type="button" className={styles.secondaryButton} onClick={() => { void runAction(() => regenerateNewsLlmRunSignals(run.runId), '已重新生成交易信号。'); }}>
                    重新生成交易信号
                  </button>
                  <button type="button" className={styles.primaryButton} onClick={() => { void runAction(() => resendNewsLlmRunToStrategy(run.runId), '已重新发送给策略。'); }}>
                    重新发送给策略
                  </button>
                </div>
              </article>
            ))}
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
                  const next = Math.min(Math.max(Number(runsPageInput) || 1, 1), runsTotalPages);
                  setRunsPage(next);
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
                        <span>耗时：{formatDuration(entry.durationMs)}</span>
                        {entry.symbol ? <span>Symbol：{entry.symbol}</span> : null}
                        {entry.requestId ? <span>RequestId：{entry.requestId}</span> : null}
                      </div>
                    </div>
                    <span className={`${styles.badge} ${statusBadgeClass(entry.status)}`}>
                      {entry.status || 'unknown'}
                    </span>
                  </div>
                  <div className={styles.payloadStack}>
                    <section className={styles.payloadSection}>
                      <div className={styles.payloadLabel}>Prompt</div>
                      <pre className={styles.codeBlock}>{renderedPrompt}</pre>
                    </section>
                    <section className={styles.payloadSection}>
                      <div className={styles.payloadLabel}>附件</div>
                      <div className={styles.payloadMeta}>
                        {attachmentNames.length > 0 ? (
                          attachmentNames.map((name) => (
                            <span key={`${entry.id}-${name}`} className={styles.payloadChip}>
                              {name}
                            </span>
                          ))
                        ) : (
                          <span className={styles.payloadChip}>未携带附件</span>
                        )}
                      </div>
                    </section>
                    <section className={styles.payloadSection}>
                      <div className={styles.payloadLabel}>响应</div>
                      <pre className={styles.codeBlock}>{stringifyPayload(parsedResponse ?? entry.response)}</pre>
                    </section>
                    {entry.error ? (
                      <section className={styles.payloadSection}>
                        <div className={styles.payloadLabel}>错误</div>
                        <pre className={styles.codeBlock}>{entry.error}</pre>
                      </section>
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
                  const next = Math.min(Math.max(Number(pageInput) || 1, 1), totalPages);
                  setPage(next);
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
