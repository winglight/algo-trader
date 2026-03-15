import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNews,
  scoreNewsSentiment,
  startNewsRefreshJob,
  subscribeToNewsEvents,
  type NewsArticle
} from '@services/newsService';
import { fetchNewsLlmConfig, saveNewsLlmConfig, type NewsLlmConfig } from '@services/newsLlmTrade';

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
  const [availableSymbols, setAvailableSymbols] = useState<string[]>([]);
  const [config, setConfig] = useState<NewsLlmConfig | null>(null);
  const [activeRefreshJobId, setActiveRefreshJobId] = useState<string | null>(null);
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
        if (status === 'completed') {
          setActiveRefreshJobId(null);
          void loadNews();
        } else if (status === 'failed') {
          setActiveRefreshJobId(null);
          setLoading(false);
          setError(message || '刷新新闻失败');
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
    } catch (err) {
      setLoading(false);
      setError(err instanceof Error ? err.message : '刷新新闻失败');
    }
  }, [config, perSourceLimit, symbol]);

  useEffect(() => {
    setPageInput(String(page));
  }, [page]);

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
