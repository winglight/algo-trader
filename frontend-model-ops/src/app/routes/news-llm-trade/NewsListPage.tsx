import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNews,
  scoreNewsSentiment,
  triggerNewsSourceRefresh,
  type NewsArticle
} from '@services/newsService';
import { fetchNewsLlmConfig } from '@services/newsLlmTrade';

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
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [news, setNews] = useState<NewsArticle[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [scoring, setScoring] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [availableSymbols, setAvailableSymbols] = useState<string[]>([]);

  const loadSymbols = useCallback(async () => {
    try {
      const response = await fetchNewsLlmConfig();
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

  const loadNews = useCallback(async (refreshSources = false) => {
    setLoading(true);
    setError(null);
    try {
      if (refreshSources) {
        await triggerNewsSourceRefresh({
          symbols: symbol.trim() ? [symbol.trim()] : undefined,
          limit: Math.max(page * pageSize, 20)
        });
      }
      const result = await fetchNews({ symbol: symbol.trim(), limit: page * pageSize });
      setNews(result.items);
      setTotal(result.total);
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取新闻失败');
    } finally {
      setLoading(false);
    }
  }, [symbol, page, pageSize]);

  useEffect(() => {
    void loadSymbols();
  }, [loadSymbols]);

  useEffect(() => {
    void loadNews(false);
  }, [loadNews]);

  const handleSymbolChange = (value: string) => {
    setSymbol(value);
    setPage(1);
  };

  const totalPages = useMemo(() => {
    if (pageSize <= 0) {
      return 1;
    }
    const computed = Math.ceil(total / pageSize);
    return computed > 0 ? computed : 1;
  }, [total, pageSize]);

  const visibleNews = useMemo(() => {
    const start = (page - 1) * pageSize;
    return news.slice(start, start + pageSize);
  }, [news, page, pageSize]);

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
              void loadNews(true);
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
                    limit: Math.max(page * pageSize, 20)
                  });
                  await loadNews(false);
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
              <label className={styles.label}>每页数量</label>
              <select
                className={styles.select}
                value={pageSize}
                onChange={(event) => {
                  setPageSize(Number(event.target.value));
                  setPage(1);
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
                {visibleNews.length === 0 && !loading ? (
                  <tr>
                    <td colSpan={5} className={styles.emptyCell}>
                      暂无新闻记录，调整筛选条件后重试。
                    </td>
                  </tr>
                ) : null}
                {visibleNews.map((item) => (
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
