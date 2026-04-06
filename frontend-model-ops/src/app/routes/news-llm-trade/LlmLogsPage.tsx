import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNewsLlmLogs,
  fetchNewsLlmRuns,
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

const normalizeAction = (value: unknown): 'buy' | 'sell' | 'hold' | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const normalized = value.trim().toLowerCase();
  if (normalized === 'buy' || normalized === 'sell' || normalized === 'hold') {
    return normalized;
  }
  return null;
};

const formatFieldValue = (key: string, value: unknown): string => {
  if (key.toLowerCase() === 'confidence') {
    return formatConfidence(typeof value === 'number' ? value : null);
  }
  if (value == null) {
    return '—';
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

const shouldHidePayloadField = (key: string): boolean => {
  const normalized = key.trim().toLowerCase();
  return normalized === 'signalid' || normalized === 'signal_id' || normalized === 'type';
};

const isWidePayloadField = (key: string): boolean => {
  const normalized = key.trim().toLowerCase();
  return (
    normalized === 'strategy' ||
    normalized === 'executionreason' ||
    normalized === 'responsepayload' ||
    normalized === 'requestpayload' ||
    normalized === 'attachments' ||
    normalized === 'prompt'
  );
};

const formatTrigger = (value: string): string => {
  switch (value.trim().toLowerCase()) {
    case 'scheduler':
      return '调度';
    case 'retry_llm':
      return '重请求 AI';
    case 'regenerate_signals':
      return '重解析信号';
    case 'resend_strategy':
      return '重发策略';
    case 'api_generate':
      return '手动生成';
    default:
      return value || '未知';
  }
};

const extractStrategyDispatchPayloads = (run: NewsLlmRunEntry): Record<string, unknown>[] => {
  const requestPayload = run.requestPayload as { strategy_dispatch_payloads?: unknown } | undefined;
  if (!requestPayload || !Object.prototype.hasOwnProperty.call(requestPayload, 'strategy_dispatch_payloads')) {
    return [];
  }
  const raw = requestPayload.strategy_dispatch_payloads;
  if (!Array.isArray(raw)) {
    return [];
  }
  return raw.filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object');
};

const buildStrategyRequestPayloads = (run: NewsLlmRunEntry): Record<string, unknown>[] => {
  const dispatched = extractStrategyDispatchPayloads(run);
  const requestPayload = run.requestPayload as { strategy_dispatch_payloads?: unknown } | undefined;
  if (requestPayload && Object.prototype.hasOwnProperty.call(requestPayload, 'strategy_dispatch_payloads')) {
    return dispatched;
  }
  return run.signals.map((signal) => ({
    symbol: signal.symbol,
    action: signal.action,
    qty: signal.qty ?? null,
    sl: signal.sl ?? null,
    tp: signal.tp ?? null,
    confidence: signal.confidence ?? null,
    prompt_id: run.promptId ?? null,
    strategy: signal.strategy ?? null,
    requested_symbol: run.symbol ?? null
  }));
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

const toObjectArray = (value: unknown): Record<string, unknown>[] => {
  if (Array.isArray(value)) {
    return value.filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object');
  }
  if (value && typeof value === 'object') {
    return [value as Record<string, unknown>];
  }
  return [];
};

const renderPayloadCard = (payload: Record<string, unknown>, keyPrefix: string) => {
  const action = normalizeAction(payload.action);
  return (
    <article key={keyPrefix} className={styles.payloadCard}>
      <div className={styles.payloadFieldGrid}>
        {Object.entries(payload)
          .filter(([key]) => !shouldHidePayloadField(key))
          .map(([key, value]) => (
            <div
              key={`${keyPrefix}-${key}`}
              className={`${styles.payloadItem} ${isWidePayloadField(key) ? styles.payloadItemWide : ''}`.trim()}
            >
              <span className={styles.payloadKey}>{key}</span>
              <span
                className={`${styles.payloadValue} ${key === 'action' && action ? actionClassName(action) : ''}`.trim()}
              >
                {formatFieldValue(key, value)}
              </span>
            </div>
          ))}
      </div>
    </article>
  );
};

const renderPayloadPanel = (title: string, payloads: Record<string, unknown>[], emptyText: string, keyPrefix: string) => (
  <section className={styles.payloadSection}>
    <div className={styles.payloadLabel}>{title}</div>
    <div className={styles.payloadCardList}>
      {payloads.length === 0 ? (
        <div className={styles.payloadCardEmpty}>{emptyText}</div>
      ) : (
        payloads.map((payload, index) => renderPayloadCard(payload, `${keyPrefix}-${index}`))
      )}
    </div>
  </section>
);

const inferLogTitle = (entry: NewsLlmLogEntry): string => {
  const promptId = String(entry.promptId ?? '').trim().toLowerCase();
  if (promptId.includes('sentiment')) {
    return 'AI 情绪评分';
  }
  if (promptId.includes('trade')) {
    return 'AI 交易分析';
  }
  return entry.promptId ?? 'LLM 请求';
};

const buildLogRequestPayloads = (entry: NewsLlmLogEntry): Record<string, unknown>[] => {
  const parsedRequest = safeJsonParse(entry.request);
  if (!parsedRequest || typeof parsedRequest !== 'object') {
    return entry.request ? [{ prompt: entry.request }] : [];
  }
  const record = parsedRequest as Record<string, unknown>;
  const cards: Record<string, unknown>[] = [];
  const variables = record.variables;
  if (variables && typeof variables === 'object') {
    cards.push(variables as Record<string, unknown>);
  }
  const prompt = typeof record.prompt === 'string' ? record.prompt.trim() : '';
  const attachmentNames = extractAttachmentNames(parsedRequest);
  if (prompt || attachmentNames.length > 0) {
    cards.push({
      prompt: prompt || null,
      attachments: attachmentNames.length > 0 ? attachmentNames.join(', ') : null
    });
  }
  return cards.filter((item) => Object.values(item).some((value) => value != null && value !== ''));
};

const buildLogResponsePayloads = (entry: NewsLlmLogEntry): Record<string, unknown>[] => {
  const parsedResponse = safeJsonParse(entry.response);
  if (parsedResponse && typeof parsedResponse === 'object') {
    const responseRecord = parsedResponse as Record<string, unknown>;
    const cards: Record<string, unknown>[] = [];
    if (responseRecord.json && typeof responseRecord.json === 'object') {
      cards.push(responseRecord.json as Record<string, unknown>);
    }
    const text = typeof responseRecord.text === 'string' ? responseRecord.text.trim() : '';
    if (text && cards.length === 0) {
      cards.push({ text });
    }
    if (cards.length > 0) {
      return cards;
    }
  }
  if (!entry.response) {
    return [];
  }
  return [{ response: stringifyPayload(parsedResponse ?? entry.response) }];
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
        {actionStatus ? <div className={styles.sectionHint}>{actionStatus}</div> : null}
        <div className={styles.logCardList}>
          {runs.length === 0 ? <div className={styles.emptyCell}>暂无任务记录。</div> : null}
          {visibleRuns.map((run) => {
              const dispatchPayloads = buildStrategyRequestPayloads(run);
              const executionPayloads = buildExecutionPayloads(run.signals);
              const llmRequestPayload = toObjectArray(
                (run.requestPayload as { llm_request_payload?: unknown } | undefined)?.llm_request_payload ?? run.requestPayload
              );
              const llmResponsePayload = toObjectArray(
                (run.responsePayload as { llm_response_payload?: unknown } | undefined)?.llm_response_payload ?? run.responsePayload
              );
              return (
                <article key={run.runId} className={styles.logCard}>
                  <div className={styles.logCardHeader}>
                    <div className={styles.logCardTitleBlock}>
                      <div className={styles.logCardTitle}>
                        {run.symbol ?? '未指定标的'} · {formatTrigger(run.trigger)}
                      </div>
                      <div className={styles.logCardMeta}>
                        <span>{formatTimestamp(run.updatedAt ?? run.createdAt)}</span>
                        {run.promptId ? <span>模板 {run.promptId}</span> : null}
                        <span>信号 {run.signals.length}</span>
                      </div>
                    </div>
                    <span className={`${styles.badge} ${statusBadgeClass(run.status)}`}>{run.status}</span>
                  </div>

                  <div className={styles.logLineMeta}>
                    <span><strong>调度</strong> {formatTrigger(run.trigger)}</span>
                    <span><strong>状态</strong> {run.status}</span>
                    <span><strong>时间</strong> {formatTimestamp(run.updatedAt ?? run.createdAt)}</span>
                  </div>

                  <div className={styles.logStepList}>
                    {run.signals.length > 0
                      ? run.signals.map((signal) => (
                          <div key={signal.signalId} className={styles.logStepRow}>
                            <div className={styles.logStepHeader}>
                              <span className={styles.logStepLabel}>信号</span>
                              <span className={`${styles.payloadChip} ${actionClassName(signal.action)}`.trim()}>
                                {signal.symbol} · {signal.action}
                              </span>
                            </div>
                            <div className={styles.logLineMeta}>
                              <span>置信度 {formatConfidence(signal.confidence)}</span>
                              <span>QTY {formatNumeric(signal.qty)}</span>
                              <span>SL {formatNumeric(signal.sl)}</span>
                              <span>TP {formatNumeric(signal.tp)}</span>
                            </div>
                            <div className={styles.logStepText}>{signal.strategy ?? run.message ?? '—'}</div>
                          </div>
                        ))
                      : (
                          <div className={styles.logStepRow}>
                            <div className={styles.logStepHeader}>
                              <span className={styles.logStepLabel}>信号</span>
                              <span className={styles.logStepValue}>未生成有效信号</span>
                            </div>
                            <div className={styles.logStepText}>{run.message ?? '—'}</div>
                          </div>
                        )}

                    <details className={styles.detailDisclosure}>
                      <summary className={styles.detailSummary}>
                        <span>策略处理</span>
                        <span>
                          {run.signals.some((signal) => signal.executionStatus)
                            ? run.signals.map((signal) => `${signal.symbol} ${signal.executionStatus ?? 'pending'}`).join(' · ')
                            : '待处理'}
                        </span>
                      </summary>
                      <div className={`${styles.payloadStack} ${styles.payloadStackTwoColumn}`}>
                        {renderPayloadPanel('发送给策略的信号', dispatchPayloads, '暂无已发送信号。', `${run.runId}-dispatch`)}
                        {renderPayloadPanel('策略处理结果', executionPayloads, '暂无处理结果。', `${run.runId}-execution`)}
                      </div>
                    </details>

                    <details className={styles.detailDisclosure}>
                      <summary className={styles.detailSummary}>
                        <span>LLM 请求 / 响应</span>
                        <span>{run.trigger === 'regenerate_signals' ? '本次仅复用已有 AI 响应，不会重新请求 LLM' : '展开查看'}</span>
                      </summary>
                      <div className={`${styles.payloadStack} ${styles.payloadStackTwoColumn}`}>
                        {renderPayloadPanel('LLM Request', llmRequestPayload, '暂无请求载荷。', `${run.runId}-llm-request`)}
                        {renderPayloadPanel('LLM Response', llmResponsePayload, '暂无响应载荷。', `${run.runId}-llm-response`)}
                      </div>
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
              const requestCards = buildLogRequestPayloads(entry);
              const responseCards = buildLogResponsePayloads(entry);
              const showRequest = requestCards.length > 0;
              const showResponse = responseCards.length > 0 || Boolean(entry.error);
              return (
                <article key={entry.id} className={styles.logCard}>
                  <div className={styles.logCardHeader}>
                    <div className={styles.logCardTitleBlock}>
                      <div className={styles.logCardTitle}>{inferLogTitle(entry)}</div>
                      <div className={styles.logCardMeta}>
                        <span>{formatTimestamp(entry.createdAt)}</span>
                        <span>耗时 {formatDuration(entry.durationMs)}</span>
                        {entry.promptId ? <span>模板 {entry.promptId}</span> : null}
                        {entry.symbol ? <span>Symbol {entry.symbol}</span> : null}
                        {entry.requestId ? <span>RequestId {entry.requestId}</span> : null}
                      </div>
                    </div>
                    <span className={`${styles.badge} ${statusBadgeClass(entry.status)}`}>
                      {entry.status || 'unknown'}
                    </span>
                  </div>

                  {showRequest || showResponse ? (
                    <div className={`${styles.payloadStack} ${showRequest && showResponse ? styles.payloadStackTwoColumn : ''}`.trim()}>
                      {showRequest
                        ? renderPayloadPanel('Request', requestCards, '暂无请求内容。', `${entry.id}-request`)
                        : null}
                      {showResponse
                        ? renderPayloadPanel('Response', responseCards, '暂无响应内容。', `${entry.id}-response`)
                        : null}
                    </div>
                  ) : null}
                  {entry.error ? (
                    <div className={styles.sectionHint}>错误：{entry.error}</div>
                  ) : null}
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
