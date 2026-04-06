import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNewsJob,
  fetchNews,
  listRecentNewsJobs,
  scoreNewsSentiment,
  startNewsRefreshJob,
  subscribeToNewsEvents,
  type NewsArticle,
  type NewsJobStatus
} from '@services/newsService';
import { fetchNewsLlmConfig, saveNewsLlmConfig, type NewsLlmConfig } from '@services/newsLlmTrade';

const REFRESH_JOB_STORAGE_KEY = 'news-llm-trade:active-refresh-job-id';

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

const formatDurationEstimate = (value: unknown): string | null => {
  const seconds = typeof value === 'number' ? Math.max(0, Math.round(value)) : Number.NaN;
  if (!Number.isFinite(seconds)) {
    return null;
  }
  if (seconds < 60) {
    return `约 ${seconds} 秒`;
  }
  const minutes = Math.floor(seconds / 60);
  const remainingSeconds = seconds % 60;
  return remainingSeconds > 0 ? `约 ${minutes} 分 ${remainingSeconds} 秒` : `约 ${minutes} 分钟`;
};

const formatRefreshProgress = (payload: Record<string, unknown>): string => {
  const progress = typeof payload.progress === 'number' ? payload.progress : 0;
  const result = payload.result && typeof payload.result === 'object' ? (payload.result as Record<string, unknown>) : {};
  const currentSymbol = typeof result.current_symbol === 'string' ? result.current_symbol : typeof payload.symbol === 'string' ? payload.symbol : '';
  const currentSource = typeof result.current_source_name === 'string' ? result.current_source_name : '';
  const totalFetched = typeof result.total_fetched === 'number' ? result.total_fetched : null;
  const totalIngested = typeof result.total_ingested === 'number' ? result.total_ingested : null;
  const etaLabel = formatDurationEstimate(result.eta_seconds);
  const segments = [`${Math.round(progress * 100)}%`];
  if (currentSymbol || currentSource) {
    segments.push([currentSymbol, currentSource].filter(Boolean).join(' / '));
  }
  if (totalFetched !== null || totalIngested !== null) {
    segments.push(`累计抓取 ${totalFetched ?? 0} / 入库 ${totalIngested ?? 0}`);
  }
  if (etaLabel) {
    segments.push(etaLabel);
  }
  const message = typeof payload.message === 'string' ? payload.message : '';
  if (message) {
    segments.push(message);
  }
  return segments.join(' · ');
};

const getRefreshMetrics = (job: NewsJobStatus | null) => {
  const result = job?.result ?? {};
  return {
    symbol: typeof result.current_symbol === 'string' ? result.current_symbol : job?.symbol ?? '—',
    source: typeof result.current_source_name === 'string' ? result.current_source_name : '—',
    currentFetched:
      typeof result.current_fetched_count === 'number' ? result.current_fetched_count : 0,
    totalFetched: typeof result.total_fetched === 'number' ? result.total_fetched : 0,
    totalIngested: typeof result.total_ingested === 'number' ? result.total_ingested : 0,
    completedSources:
      typeof result.completed_sources === 'number' ? result.completed_sources : 0,
    totalSources: typeof result.total_sources === 'number' ? result.total_sources : 0,
    eta: formatDurationEstimate(result.eta_seconds) ?? '—'
  };
};

const getFailedSourceDetails = (job: NewsJobStatus | null) => {
  const result = job?.result ?? {};
  const sourceResults = Array.isArray(result.source_results) ? result.source_results : [];
  return sourceResults
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
    .filter((entry) => {
      const status = String(entry.status ?? '').toLowerCase();
      return status === 'error' || status === 'empty';
    })
    .map((entry) => {
      const status = String(entry.status ?? '').toLowerCase();
      const errorClass = String(entry.error_class ?? '').trim();
      const rawMessage = String(entry.error_message ?? entry.message ?? '').trim();
      const emptyReason = String(
        (entry.diagnostics as Record<string, unknown> | undefined)?.empty_reason ?? ''
      ).trim();
      const errorMessage = rawMessage || (emptyReason === 'no_recent_provider_results'
        ? '最近窗口内没有可用新闻'
        : emptyReason === 'providers_returned_only_stale_or_bodyless_news'
          ? '上游只返回了陈旧或无正文的新闻'
          : '未返回详细错误信息');
      let suggestion = '查看该源的抓取日志并重新测试来源配置。';
      if (status === 'empty' && emptyReason === 'no_recent_provider_results') {
        suggestion = '该来源当前没有最近新闻，可等待下一次有新稿件时再刷新，或检查 symbol/来源是否合理。';
      } else if (status === 'empty' && emptyReason === 'providers_returned_only_stale_or_bodyless_news') {
        suggestion = '该来源当前只有陈旧或无正文新闻。建议保留该源用于标题级监控，并结合其他来源补正文。';
      } else if (errorClass.toLowerCase() === 'blocked_by_antibot') {
        suggestion = '上游站点触发反爬。建议禁用该自定义源，或改用可稳定访问的新闻源。';
      } else if (errorClass.toLowerCase() === 'connecterror' || errorClass.toLowerCase() === 'marketdataclientunavailable') {
        suggestion = '检查 market_data 服务与 IB 网关连通性，再重新刷新。';
      } else if (errorClass.toLowerCase() === 'timeout' || errorClass.toLowerCase() === 'readtimeout') {
        suggestion = '上游响应超时。建议先单独测试该来源，确认 provider 或 URL 是否可用。';
      }
      return {
        sourceName: String(entry.source_name ?? entry.source_id ?? '未知来源'),
        errorClass: errorClass || (status === 'empty' ? 'empty' : 'unknown_error'),
        errorMessage: errorMessage || '未返回详细错误信息',
        suggestion
      };
    });
};

function NewsLlmTradeNewsListPage() {
  const [symbol, setSymbol] = useState('');
  const [source, setSource] = useState('');
  const [page, setPage] = useState(1);
  const [pageInput, setPageInput] = useState('1');
  const [pageSize, setPageSize] = useState(20);
  const [sortBy, setSortBy] = useState<'published_at' | 'title'>('published_at');
  const [sortOrder, setSortOrder] = useState<'asc' | 'desc'>('desc');
  const [news, setNews] = useState<NewsArticle[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [scoring, setScoring] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refreshStatus, setRefreshStatus] = useState<string | null>(null);
  const [availableSymbols, setAvailableSymbols] = useState<string[]>([]);
  const [config, setConfig] = useState<NewsLlmConfig | null>(null);
  const [activeRefreshJobId, setActiveRefreshJobId] = useState<string | null>(null);
  const [activeRefreshJob, setActiveRefreshJob] = useState<NewsJobStatus | null>(null);
  const enabledSourceCount = useMemo(
    () => (config?.sources ?? []).filter((entry) => entry.enabled).length,
    [config]
  );
  const perSourceLimit = useMemo(
    () =>
      (config?.sources ?? [])
        .filter((entry) => entry.enabled)
        .reduce((max, entry) => Math.max(max, Math.max(1, entry.limitPerSymbol || 20)), 20),
    [config]
  );
  const fetchLimit = useMemo(
    () => Math.max(20, Math.min(200, enabledSourceCount * perSourceLimit)),
    [enabledSourceCount, perSourceLimit]
  );

  const loadSymbols = useCallback(async () => {
    try {
      const response = await fetchNewsLlmConfig();
      setConfig(response.config ?? null);
      const options = (response.config?.symbols ?? [])
        .filter((entry) => entry.enabled && typeof entry.symbol === 'string')
        .map((entry) => entry.symbol.trim().toUpperCase())
        .filter((entry) => entry.length > 0);
      const unique = Array.from(new Set(options));
      setAvailableSymbols(unique);
    } catch (_error) {
      setAvailableSymbols([]);
    }
  }, []);

  const loadNews = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await fetchNews({
        symbol: symbol.trim(),
        source: source.trim(),
        page,
        pageSize,
        sortBy,
        sortOrder,
        limit: fetchLimit
      });
      setNews(result.items);
      setTotal(result.total);
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取新闻失败');
    } finally {
      setLoading(false);
    }
  }, [fetchLimit, page, pageSize, sortBy, sortOrder, source, symbol]);

  useEffect(() => {
    void loadSymbols();
  }, [loadSymbols]);

  useEffect(() => {
    void loadNews();
  }, [loadNews]);

  useEffect(() => {
    const subscription = subscribeToNewsEvents({
      topics: ['news_service.jobs'],
      onEvent: (event) => {
        if (event.channel !== 'news_service.jobs') {
          return;
        }
        const payload = event.payload as Record<string, unknown>;
        const jobId = typeof payload.job_id === 'string' ? payload.job_id : '';
        const status = typeof payload.status === 'string' ? payload.status : '';
        const message = typeof payload.message === 'string' ? payload.message : '';
        if (!activeRefreshJobId || jobId !== activeRefreshJobId) {
          return;
        }
        const jobSnapshot: NewsJobStatus = {
          jobId,
          jobType: typeof payload.job_type === 'string' ? payload.job_type : 'refresh',
          status,
          symbol: typeof payload.symbol === 'string' ? payload.symbol : undefined,
          limit: typeof payload.limit === 'number' ? payload.limit : 20,
          progress: typeof payload.progress === 'number' ? payload.progress : 0,
          processed: typeof payload.processed === 'number' ? payload.processed : 0,
          total: typeof payload.total === 'number' ? payload.total : 0,
          message,
          result:
            payload.result && typeof payload.result === 'object'
              ? (payload.result as Record<string, unknown>)
              : {},
          createdAt: typeof payload.created_at === 'string' ? payload.created_at : new Date().toISOString(),
          updatedAt: typeof payload.updated_at === 'string' ? payload.updated_at : new Date().toISOString()
        };
        setActiveRefreshJob(jobSnapshot);
        setRefreshStatus(`刷新进度：${formatRefreshProgress(payload)}`);
        if (status === 'completed') {
          setActiveRefreshJobId(null);
          setLoading(false);
          setRefreshStatus(`刷新完成：${formatRefreshProgress(payload)}`);
          if (typeof window !== 'undefined') {
            window.sessionStorage.removeItem(REFRESH_JOB_STORAGE_KEY);
          }
          void loadNews();
        } else if (status === 'failed') {
          setActiveRefreshJobId(null);
          setLoading(false);
          setError(message || '刷新新闻失败');
          setRefreshStatus(message || '刷新新闻失败');
          if (typeof window !== 'undefined') {
            window.sessionStorage.removeItem(REFRESH_JOB_STORAGE_KEY);
          }
        }
      }
    });
    return () => {
      subscription.dispose();
    };
  }, [activeRefreshJobId, loadNews]);

  const handleSymbolChange = (value: string) => {
    setSymbol(value);
    setPage(1);
    setPageInput('1');
  };

  const availableSources = useMemo(() => {
    const configured = (config?.sources ?? [])
      .map((entry) => entry.name.trim())
      .filter((entry) => entry.length > 0);
    const observed = news
      .map((entry) => String(entry.source ?? '').trim())
      .filter((entry) => entry.length > 0);
    return Array.from(new Set([...configured, ...observed])).sort((left, right) => left.localeCompare(right));
  }, [config, news]);

  const totalPages = useMemo(() => {
    if (pageSize <= 0) {
      return 1;
    }
    const computed = Math.ceil(total / pageSize);
    return computed > 0 ? computed : 1;
  }, [total, pageSize]);

  const handleRefresh = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      if (config) {
        const saved = await saveNewsLlmConfig(config);
        setConfig(saved.config ?? config);
      }
      const job = await startNewsRefreshJob({
        symbol: symbol.trim() || undefined,
        limit: perSourceLimit
      });
      setActiveRefreshJobId(job.jobId);
      setActiveRefreshJob(job);
      setRefreshStatus('刷新进度：0% · 已提交任务');
      if (typeof window !== 'undefined') {
        window.sessionStorage.setItem(REFRESH_JOB_STORAGE_KEY, job.jobId);
      }
    } catch (err) {
      setLoading(false);
      setError(err instanceof Error ? err.message : '刷新新闻失败');
    }
  }, [config, perSourceLimit, symbol]);

  useEffect(() => {
    const restoreRefreshState = async () => {
      try {
        const storedJobId = typeof window !== 'undefined'
          ? window.sessionStorage.getItem(REFRESH_JOB_STORAGE_KEY)
          : null;
        let job: NewsJobStatus | null = null;
        if (storedJobId) {
          try {
            job = await fetchNewsJob(storedJobId);
          } catch {
            job = null;
          }
        }
        if (!job) {
          const jobs = await listRecentNewsJobs(10);
          job = jobs.find((entry) => entry.jobType === 'refresh' && entry.status !== 'completed' && entry.status !== 'failed') ?? null;
        }
        if (!job) {
          return;
        }
        setActiveRefreshJobId(job.jobId);
        setActiveRefreshJob(job);
        setRefreshStatus(`刷新进度：${formatRefreshProgress({
          progress: job.progress,
          result: job.result,
          symbol: job.symbol,
          message: job.message
        })}`);
        if (job.status !== 'completed' && job.status !== 'failed') {
          setLoading(true);
        } else if (typeof window !== 'undefined') {
          window.sessionStorage.removeItem(REFRESH_JOB_STORAGE_KEY);
        }
      } catch {
        return;
      }
    };
    void restoreRefreshState();
  }, []);

  useEffect(() => {
    setPageInput(String(page));
  }, [page]);

  const refreshMetrics = useMemo(() => getRefreshMetrics(activeRefreshJob), [activeRefreshJob]);
  const failedSources = useMemo(() => getFailedSourceDetails(activeRefreshJob), [activeRefreshJob]);

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="News LLM Trade"
        description="按 symbol 查看订阅新闻列表与最新情绪摘要。"
        actions={[
          {
            label: loading ? '刷新中…' : '刷新数据',
            variant: 'outline',
            onClick: () => {
              void handleRefresh();
            },
            disabled: loading || scoring
          },
          {
            label: scoring ? 'AI评分中…' : '提交AI评分',
            variant: 'outline',
            onClick: () => {
              void (async () => {
                setScoring(true);
                setError(null);
                try {
                  await scoreNewsSentiment({
                    symbol: symbol.trim() || undefined,
                    limit: Math.max(page * pageSize, fetchLimit)
                  });
                  await loadNews();
                } catch (err) {
                  setError(err instanceof Error ? err.message : '提交新闻 AI 评分失败');
                } finally {
                  setScoring(false);
                }
              })();
            },
            disabled: loading || scoring
          }
        ]}
      />
      <div className={styles.pageContent}>
        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>新闻筛选</h2>
              <div className={styles.sectionHint}>支持按 symbol 过滤与分页查看。</div>
            </div>
          </div>
          <div className={styles.formGrid}>
            <div className={styles.field}>
              <label className={styles.label}>Symbol</label>
              <select
                className={styles.select}
                value={symbol}
                onChange={(event) => handleSymbolChange(event.target.value)}
              >
                <option value="">全部已订阅</option>
                {availableSymbols.map((entry) => (
                  <option key={entry} value={entry}>
                    {entry}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>来源</label>
              <select
                className={styles.select}
                value={source}
                onChange={(event) => {
                  setSource(event.target.value);
                  setPage(1);
                  setPageInput('1');
                }}
              >
                <option value="">全部来源</option>
                {availableSources.map((entry) => (
                  <option key={entry} value={entry}>
                    {entry}
                  </option>
                ))}
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>标题排序</label>
              <select
                className={styles.select}
                value={`${sortBy}:${sortOrder}`}
                onChange={(event) => {
                  const [nextSortBy, nextSortOrder] = event.target.value.split(':');
                  setSortBy(nextSortBy === 'title' ? 'title' : 'published_at');
                  setSortOrder(nextSortOrder === 'asc' ? 'asc' : 'desc');
                  setPage(1);
                  setPageInput('1');
                }}
              >
                <option value="published_at:desc">发布时间：最新优先</option>
                <option value="published_at:asc">发布时间：最早优先</option>
                <option value="title:asc">标题：A-Z</option>
                <option value="title:desc">标题：Z-A</option>
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>每页数量</label>
              <select
                className={styles.select}
                value={pageSize}
                onChange={(event) => {
                  setPageSize(Number(event.target.value));
                  setPage(1);
                  setPageInput('1');
                }}
              >
                {[10, 20, 50].map((size) => (
                  <option key={size} value={size}>
                    {size}
                  </option>
                ))}
              </select>
            </div>
          </div>
          {refreshStatus ? (
            <div className={styles.progressPanel}>
              <div className={styles.progressTitle}>刷新进度</div>
              <div className={styles.progressSummary}>{refreshStatus}</div>
              <div className={styles.progressGrid}>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>Symbol</span>
                  <strong>{refreshMetrics.symbol}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>来源</span>
                  <strong>{refreshMetrics.source}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>当前来源条数</span>
                  <strong>{refreshMetrics.currentFetched}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>累计抓取 / 入库</span>
                  <strong>{refreshMetrics.totalFetched} / {refreshMetrics.totalIngested}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>来源进度</span>
                  <strong>{refreshMetrics.completedSources} / {refreshMetrics.totalSources}</strong>
                </div>
                <div className={styles.progressMetric}>
                  <span className={styles.progressMetricLabel}>剩余时间</span>
                  <strong>{refreshMetrics.eta}</strong>
                </div>
              </div>
              {failedSources.length > 0 ? (
                <div className={styles.failureList}>
                  {failedSources.map((entry) => (
                    <div key={`${entry.sourceName}-${entry.errorClass}`} className={styles.failureItem}>
                      <div className={styles.failureTitle}>{entry.sourceName}</div>
                      <div className={styles.failureText}>{entry.errorClass}: {entry.errorMessage}</div>
                      <div className={styles.failureHint}>建议：{entry.suggestion}</div>
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
          {!loading && news.length === 0 ? (
            <div className={styles.sectionHint}>
              当前没有可展示的近期新闻。已确认新闻缓存文件存在于 `/data/cache/news/news_items.json`，但现有样本发布时间早于最近 7 天保留窗口，因此查询结果会被裁剪为 0。请查看最近一次刷新任务的来源结果，确认上游是否返回了最近新闻。
            </div>
          ) : null}
          {error ? <div className={`${styles.statusMessage} ${styles.statusError}`}>{error}</div> : null}
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>订阅新闻</h2>
              <div className={styles.sectionHint}>共 {total} 条记录，当前第 {page} 页。</div>
            </div>
          </div>
          <div className={styles.tableWrapper}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>时间</th>
                  <th>来源</th>
                  <th>标题</th>
                  <th>Symbol</th>
                  <th>情绪</th>
                </tr>
              </thead>
              <tbody>
                {news.length === 0 && !loading ? (
                  <tr>
                    <td colSpan={5} className={styles.emptyCell}>
                      暂无新闻记录，调整筛选条件后重试。
                    </td>
                  </tr>
                ) : null}
                {news.map((item) => (
                  <tr key={item.id}>
                    <td>{formatTimestamp(item.publishedAt)}</td>
                    <td>{item.source ?? '—'}</td>
                    <td>{item.title}</td>
                    <td>{item.symbols.join(', ')}</td>
                    <td>{item.sentiment.toFixed(2)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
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
                  const nextPage = Math.max(1, Math.min(totalPages, Number.parseInt(pageInput, 10) || 1));
                  setPage(nextPage);
                  setPageInput(String(nextPage));
                }}
                aria-label="跳转页码"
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

export default NewsLlmTradeNewsListPage;
