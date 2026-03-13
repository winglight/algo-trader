import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNewsLlmConfig,
  fetchNewsLlmRuntimeSnapshot,
  saveNewsLlmConfig,
  testNewsLlmPrompt,
  type NewsLlmConfig,
  type NewsLlmTestResult,
  type NewsLlmPromptTemplate
} from '@services/newsLlmTrade';
import {
  fetchNews,
  getNewsJob,
  startNewsRefreshJob,
  startNewsSentimentJob,
  type NewsArticle,
  type NewsJobStatus
} from '@services/newsService';

const EMPTY_CONFIG: NewsLlmConfig = {
  symbols: [],
  llm: {
    url: '',
    token: '',
    model: '',
    timeoutSeconds: 30
  },
  prompts: [],
  activePromptId: null,
  marketData: null,
  positionData: null
};

const createPromptTemplate = (): NewsLlmPromptTemplate => {
  const suffix = Math.random().toString(16).slice(2, 8);
  return {
    id: `prompt-${Date.now()}-${suffix}`,
    name: '新模板',
    template: '请根据新闻内容输出交易信号，格式为 JSON：{symbol, action, confidence}。',
    updatedAt: new Date().toISOString()
  };
};

const SENTIMENT_TEMPLATE_CONTENT =
  '你是金融新闻情绪分析器。请按 symbol 批量打分并返回 JSON：{"items":[{"sentiment":-1~1,"tag":"推荐买入|推荐卖出|看涨|看跌|中性","reason":"简短依据"}]}。仅使用新闻附件 news.csv（字段：title,published_at,symbol,content）。';

const TRADE_TEMPLATE_CONTENT =
  '你是新闻交易分析引擎。请读取新闻附件 news.csv（title,published_at,symbol,content）、市场数据附件 market_data.csv（timestamp,open,high,low,close,volume，最近4小时5m）、持仓附件 positions.json（symbol,position,avg_cost,market_price），生成 JSON：{"signals":[{"symbol":"","action":"buy|sell|hold","confidence":0~1,"strategy":"理由"}]}。';

const formatJson = (value: Record<string, unknown> | null): string => {
  if (!value) {
    return '';
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return '';
  }
};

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

function NewsLlmTradeConfigPage() {
  const [config, setConfig] = useState<NewsLlmConfig>(EMPTY_CONFIG);
  const [marketDataView, setMarketDataView] = useState('');
  const [positionDataView, setPositionDataView] = useState('');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  const [testSymbol, setTestSymbol] = useState('');
  const [testStatus, setTestStatus] = useState<string | null>(null);
  const [newsRefreshStatus, setNewsRefreshStatus] = useState<string | null>(null);
  const [newsAiStatus, setNewsAiStatus] = useState<string | null>(null);
  const [snapshotStatus, setSnapshotStatus] = useState<string | null>(null);
  const [previewPrompt, setPreviewPrompt] = useState<string>('');
  const [previewAttachments, setPreviewAttachments] = useState<Record<string, string>>({});
  const [testResponse, setTestResponse] = useState<unknown>(null);
  const [newsItems, setNewsItems] = useState<NewsArticle[]>([]);
  const [newsTotal, setNewsTotal] = useState(0);
  const [newsLoading, setNewsLoading] = useState(false);
  const [newsRefreshing, setNewsRefreshing] = useState(false);
  const [newsAiRunning, setNewsAiRunning] = useState(false);
  const [snapshotLoading, setSnapshotLoading] = useState(false);
  const [selectedNewsId, setSelectedNewsId] = useState<string | null>(null);

  const activePrompt = useMemo(
    () => config.prompts.find((prompt) => prompt.id === config.activePromptId) ?? null,
    [config.prompts, config.activePromptId]
  );
  const selectedNews = useMemo(
    () => newsItems.find((entry) => entry.id === selectedNewsId) ?? null,
    [newsItems, selectedNewsId]
  );
  const resolvedSymbol = useMemo(() => {
    const entered = testSymbol.trim().toUpperCase();
    if (entered) {
      return entered;
    }
    const firstEnabled = config.symbols.find((entry) => entry.enabled && entry.symbol.trim());
    return firstEnabled ? firstEnabled.symbol.trim().toUpperCase() : '';
  }, [testSymbol, config.symbols]);

  const refreshConfig = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await fetchNewsLlmConfig();
      setConfig(response.config ?? EMPTY_CONFIG);
      setMarketDataView(formatJson(response.config?.marketData ?? null));
      setPositionDataView(formatJson(response.config?.positionData ?? null));
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取配置失败');
    } finally {
      setLoading(false);
    }
  }, []);

  const refreshNews = useCallback(async () => {
    setNewsLoading(true);
    try {
      const result = await fetchNews({
        symbol: resolvedSymbol || undefined,
        limit: 20
      });
      setNewsItems(result.items);
      setNewsTotal(result.total);
      setSelectedNewsId((prev) => {
        if (!prev) {
          return result.items[0]?.id ?? null;
        }
        return result.items.some((entry) => entry.id === prev) ? prev : result.items[0]?.id ?? null;
      });
    } catch (_error) {
      return;
    } finally {
      setNewsLoading(false);
    }
  }, [resolvedSymbol]);

  const refreshRuntimeSnapshot = useCallback(
    async (showStatus: boolean) => {
      if (!resolvedSymbol) {
        setSnapshotStatus('请先配置或输入有效 symbol。');
        return { marketData: null, positionData: null } as const;
      }
      setSnapshotLoading(true);
      if (showStatus) {
        setSnapshotStatus('正在从主程序拉取市场与持仓数据…');
      }
      try {
        const snapshot = await fetchNewsLlmRuntimeSnapshot(resolvedSymbol);
        setConfig((prev) => ({
          ...prev,
          marketData: snapshot.marketData,
          positionData: snapshot.positionData
        }));
        setMarketDataView(formatJson(snapshot.marketData));
        setPositionDataView(formatJson(snapshot.positionData));
        if (showStatus) {
          setSnapshotStatus('已更新最新市场与持仓数据。');
        }
        return snapshot;
      } catch (err) {
        const message = err instanceof Error ? err.message : '更新市场与持仓数据失败';
        setSnapshotStatus(message);
        return { marketData: null, positionData: null } as const;
      } finally {
        setSnapshotLoading(false);
      }
    },
    [resolvedSymbol]
  );

  const refreshNewsWithIngestion = useCallback(async () => {
    setNewsRefreshing(true);
    setNewsRefreshStatus('正在提交新闻抓取任务…');
    try {
      const job = await startNewsRefreshJob({
        symbol: resolvedSymbol || undefined,
        limit: 20
      });
      await waitForJobCompletion(job, setNewsRefreshStatus, '抓取');
      await refreshNews();
      setNewsRefreshStatus('新闻刷新完成，已拉取最新数据。');
    } catch (err) {
      setNewsRefreshStatus(err instanceof Error ? err.message : '刷新新闻失败');
    } finally {
      setNewsRefreshing(false);
    }
  }, [resolvedSymbol, refreshNews]);

  const sendNewsToAi = useCallback(async () => {
    setNewsAiRunning(true);
    setNewsAiStatus('正在提交 AI 情绪评估任务…');
    try {
      const job = await startNewsSentimentJob({
        symbol: resolvedSymbol || undefined,
        limit: 50
      });
      const done = await waitForJobCompletion(job, setNewsAiStatus, 'AI评估');
      await refreshNews();
      const scored = Number(done.result.scored ?? done.processed ?? 0);
      const total = Number(done.result.total ?? done.total ?? 0);
      setNewsAiStatus(`AI 评估完成：已评估 ${scored}/${total} 条，已同步情绪标签。`);
    } catch (err) {
      setNewsAiStatus(err instanceof Error ? err.message : 'AI 评估失败');
    } finally {
      setNewsAiRunning(false);
    }
  }, [resolvedSymbol, refreshNews]);

  useEffect(() => {
    void refreshConfig();
  }, [refreshConfig]);

  useEffect(() => {
    void refreshNews();
  }, [refreshNews]);

  const updateSymbol = (index: number, updates: Partial<NewsLlmConfig['symbols'][number]>) => {
    setConfig((prev) => {
      const next = [...prev.symbols];
      next[index] = { ...next[index], ...updates };
      return { ...prev, symbols: next };
    });
  };

  const addSymbol = () => {
    setConfig((prev) => ({
      ...prev,
      symbols: [...prev.symbols, { symbol: '', intervalSeconds: 900, enabled: true }]
    }));
  };

  const removeSymbol = (index: number) => {
    setConfig((prev) => ({
      ...prev,
      symbols: prev.symbols.filter((_, idx) => idx !== index)
    }));
  };

  const updatePrompt = (index: number, updates: Partial<NewsLlmPromptTemplate>) => {
    setConfig((prev) => {
      const next = [...prev.prompts];
      next[index] = { ...next[index], ...updates, updatedAt: new Date().toISOString() };
      return { ...prev, prompts: next };
    });
  };

  const applyTemplatePreset = (index: number, mode: 'sentiment' | 'trade') => {
    updatePrompt(index, {
      template: mode === 'sentiment' ? SENTIMENT_TEMPLATE_CONTENT : TRADE_TEMPLATE_CONTENT
    });
  };

  const addPrompt = () => {
    const nextPrompt = createPromptTemplate();
    setConfig((prev) => ({
      ...prev,
      prompts: [...prev.prompts, nextPrompt],
      activePromptId: prev.activePromptId ?? nextPrompt.id
    }));
  };

  const removePrompt = (index: number) => {
    setConfig((prev) => {
      const next = prev.prompts.filter((_, idx) => idx !== index);
      const removed = prev.prompts[index];
      const nextActive = prev.activePromptId === removed?.id ? next[0]?.id ?? null : prev.activePromptId;
      return { ...prev, prompts: next, activePromptId: nextActive };
    });
  };

  const handleSave = async () => {
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      const payload: NewsLlmConfig = {
        ...config
      };
      const response = await saveNewsLlmConfig(payload);
      setConfig(response.config ?? payload);
      setMarketDataView(formatJson((response.config ?? payload).marketData ?? null));
      setPositionDataView(formatJson((response.config ?? payload).positionData ?? null));
      setSuccess('配置已保存并同步。');
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败');
    } finally {
      setSaving(false);
    }
  };

  const runPromptTest = async (runLlm: boolean) => {
    setTestStatus(runLlm ? '正在调用 AI 执行测试…' : '正在生成真实模板预览…');
    try {
      const snapshot = await refreshRuntimeSnapshot(false);
      const result = await testNewsLlmPrompt({
        promptId: config.activePromptId,
        symbol: resolvedSymbol || undefined,
        maxNewsItems: 20,
        runLlm,
        marketData: snapshot.marketData ?? config.marketData,
        positionData: snapshot.positionData ?? config.positionData
      });
      applyTestResult(result, runLlm);
    } catch (err) {
      setTestStatus(err instanceof Error ? err.message : '测试失败');
    }
  };

  const applyTestResult = (result: NewsLlmTestResult, runLlm: boolean) => {
    setPreviewPrompt(result.renderedPrompt ?? result.responseSnippet ?? '');
    setPreviewAttachments(result.attachments ?? {});
    setTestResponse(result.llmResponse ?? null);
    if (result.ok) {
      setTestStatus(runLlm ? '测试完成：已发送真实请求并返回结果。' : '预览完成：占位符已替换为真实数据。');
      return;
    }
    setTestStatus(`测试失败：${result.message}`);
  };

  const waitForJobCompletion = async (
    initial: NewsJobStatus,
    setStatus: (value: string) => void,
    label: string
  ): Promise<NewsJobStatus> => {
    let current = initial;
    const started = Date.now();
    for (let attempt = 0; attempt < 120; attempt += 1) {
      const progress = Math.round((current.progress ?? 0) * 100);
      setStatus(`${label}进度：${progress}% · ${current.message ?? current.status}`);
      if (current.status === 'completed' || current.status === 'failed') {
        return current;
      }
      if (Date.now() - started > 120000) {
        throw new Error(`${label}任务超时，请稍后刷新任务列表查看结果`);
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
      current = await getNewsJob(current.jobId);
    }
    throw new Error(`${label}任务未完成，请稍后重试`);
  };

  return (
    <div className={layoutStyles.page}>
      <PageHeader
        title="News LLM Trade"
        description="配置与测试：模板、新闻明细和真实数据回放在同一页面完成。"
        actions={[
          {
            label: loading ? '刷新中…' : '刷新配置',
            variant: 'outline',
            onClick: refreshConfig,
            disabled: loading
          }
        ]}
      />
      <div className={styles.pageContent}>
        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>订阅标的与抓取频率</h2>
              <div className={styles.sectionHint}>控制新闻订阅 symbol 与抓取间隔（秒）。</div>
            </div>
            <div className={styles.buttonRow}>
              <button type="button" className={styles.secondaryButton} onClick={addSymbol}>
                新增标的
              </button>
              <button type="button" className={styles.primaryButton} onClick={handleSave} disabled={saving}>
                {saving ? '保存中…' : '保存配置'}
              </button>
            </div>
          </div>
          {config.symbols.length === 0 ? (
            <div className={styles.sectionHint}>暂无订阅标的，请点击“新增标的”添加。</div>
          ) : (
            <div className={styles.cardGrid}>
              {config.symbols.map((item, index) => (
                <div key={index} className={styles.card}>
                  <div className={styles.field}>
                    <label className={styles.label}>Symbol</label>
                    <input
                      className={styles.input}
                      value={item.symbol}
                      onChange={(event) => updateSymbol(index, { symbol: event.target.value })}
                      placeholder="AAPL / NVDA"
                    />
                  </div>
                  <div className={styles.field}>
                    <label className={styles.label}>抓取间隔（秒）</label>
                    <input
                      type="number"
                      className={styles.input}
                      value={item.intervalSeconds}
                      onChange={(event) => updateSymbol(index, { intervalSeconds: Number(event.target.value) })}
                    />
                  </div>
                  <div className={styles.symbolRow}>
                    <label className={styles.symbolToggle}>
                      <input
                        type="checkbox"
                        checked={item.enabled}
                        onChange={(event) => updateSymbol(index, { enabled: event.target.checked })}
                      />
                      启用订阅
                    </label>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => removeSymbol(index)}
                    >
                      移除
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
          {success ? <div className={`${styles.statusMessage} ${styles.statusSuccess}`}>{success}</div> : null}
          {error ? <div className={`${styles.statusMessage} ${styles.statusError}`}>{error}</div> : null}
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>Prompt 模板管理</h2>
              <div className={styles.sectionHint}>维护模板内容并指定当前使用模板。</div>
            </div>
            <button type="button" className={styles.secondaryButton} onClick={addPrompt}>
              新增模板
            </button>
          </div>
          {config.prompts.length === 0 ? (
            <div className={styles.sectionHint}>暂无模板，请点击“新增模板”创建。</div>
          ) : (
            <div className={styles.cardGrid}>
              {config.prompts.map((prompt, index) => (
                <div key={prompt.id} className={styles.card}>
                  <div className={styles.field}>
                    <label className={styles.label}>模板名称</label>
                    <input
                      className={styles.input}
                      value={prompt.name}
                      onChange={(event) => updatePrompt(index, { name: event.target.value })}
                    />
                  </div>
                  <div className={styles.field}>
                    <label className={styles.label}>模板内容</label>
                    <textarea
                      className={styles.textarea}
                      value={prompt.template}
                      onChange={(event) => updatePrompt(index, { template: event.target.value })}
                    />
                  </div>
                  <div className={styles.sectionHint}>更新时间：{prompt.updatedAt ? new Date(prompt.updatedAt).toLocaleString() : '—'}</div>
                  <div className={styles.buttonRow}>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => applyTemplatePreset(index, 'sentiment')}
                    >
                      批量情绪模板
                    </button>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => applyTemplatePreset(index, 'trade')}
                    >
                      交易信号模板
                    </button>
                    <button
                      type="button"
                      className={styles.primaryButton}
                      onClick={() => setConfig((prev) => ({ ...prev, activePromptId: prompt.id }))}
                    >
                      {config.activePromptId === prompt.id ? '当前模板' : '设为当前'}
                    </button>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => removePrompt(index)}
                    >
                      删除
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
          <div className={styles.field}>
            <label className={styles.label}>测试 Symbol</label>
            <input
              className={styles.input}
              value={testSymbol}
              onChange={(event) => setTestSymbol(event.target.value)}
              placeholder="留空则使用启用列表中的第一个 symbol"
            />
          </div>
          <div className={styles.buttonRow}>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => {
                void runPromptTest(false);
              }}
              disabled={!resolvedSymbol}
            >
              预览真实模板
            </button>
            <button
              type="button"
              className={styles.primaryButton}
              onClick={() => {
                void runPromptTest(true);
              }}
              disabled={!resolvedSymbol}
            >
              发送到 AI 测试
            </button>
            {testStatus ? <span className={styles.sectionHint}>{testStatus}</span> : null}
          </div>
          <div className={styles.field}>
            <label className={styles.label}>当前模板预览（已替换占位符）</label>
            <pre className={styles.codeBlock}>{previewPrompt || activePrompt?.template || '未选择模板'}</pre>
          </div>
          <div className={styles.formGrid}>
            <div className={styles.field}>
              <label className={styles.label}>新闻附件（CSV）</label>
              <pre className={styles.codeBlock}>{previewAttachments['news.csv'] ?? '暂无'}</pre>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>市场数据附件（CSV）</label>
              <pre className={styles.codeBlock}>{previewAttachments['market_data.csv'] ?? '暂无'}</pre>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>持仓附件（JSON）</label>
              <pre className={styles.codeBlock}>{previewAttachments['positions.json'] ?? '暂无'}</pre>
            </div>
          </div>
          <div className={styles.field}>
            <label className={styles.label}>AI 返回结果</label>
            <pre className={styles.codeBlock}>
              {testResponse ? JSON.stringify(testResponse, null, 2) : '点击“发送到 AI 测试”后展示返回结果'}
            </pre>
          </div>
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>新闻列表（可点击查看详情）</h2>
              <div className={styles.sectionHint}>共 {newsTotal} 条，展示最近 20 条用于模板测试。</div>
            </div>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => {
                void refreshNewsWithIngestion();
              }}
              disabled={newsLoading || newsRefreshing || newsAiRunning}
            >
              {newsRefreshing ? '抓取中…' : newsLoading ? '刷新中…' : '刷新新闻'}
            </button>
            <button
              type="button"
              className={styles.primaryButton}
              onClick={() => {
                void sendNewsToAi();
              }}
              disabled={newsAiRunning || newsRefreshing}
            >
              {newsAiRunning ? 'AI评估中…' : '发送到AI'}
            </button>
          </div>
          {newsRefreshStatus ? <div className={styles.sectionHint}>{newsRefreshStatus}</div> : null}
          {newsAiStatus ? <div className={styles.sectionHint}>{newsAiStatus}</div> : null}
          <div className={styles.tableWrapper}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>时间</th>
                  <th>来源</th>
                  <th>标题</th>
                  <th>Symbol</th>
                  <th>情绪评分</th>
                  <th>情绪标签</th>
                </tr>
              </thead>
              <tbody>
                {newsItems.length === 0 && !newsLoading ? (
                  <tr>
                    <td className={styles.emptyCell} colSpan={6}>
                      暂无新闻记录。
                    </td>
                  </tr>
                ) : null}
                {newsItems.map((item) => (
                  <tr
                    key={item.id}
                    onClick={() => setSelectedNewsId(item.id)}
                    style={{ cursor: 'pointer', opacity: selectedNewsId === item.id ? 1 : 0.92 }}
                  >
                    <td>{formatTimestamp(item.publishedAt)}</td>
                    <td>{item.source ?? '—'}</td>
                    <td>{item.title}</td>
                    <td>{item.symbols.join(', ')}</td>
                    <td>{item.sentiment.toFixed(3)}</td>
                    <td>{item.sentimentTag ?? '未评估'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className={styles.field}>
            <label className={styles.label}>新闻详情</label>
            {selectedNews ? (
              <div className={styles.card}>
                <div className={styles.field}>
                  <label className={styles.label}>标题</label>
                  <div>{selectedNews.title}</div>
                </div>
                <div className={styles.field}>
                  <label className={styles.label}>时间</label>
                  <div>{formatTimestamp(selectedNews.publishedAt)}</div>
                </div>
                <div className={styles.field}>
                  <label className={styles.label}>Symbol</label>
                  <div>{selectedNews.symbols.join(', ') || '—'}</div>
                </div>
                <div className={styles.field}>
                  <label className={styles.label}>情绪标签</label>
                  <div>{selectedNews.sentimentTag ?? '未评估'}</div>
                </div>
                <div className={styles.field}>
                  <label className={styles.label}>详细内容</label>
                  <pre className={styles.codeBlock}>{selectedNews.summary || '暂无内容'}</pre>
                </div>
              </div>
            ) : (
              <pre className={styles.codeBlock}>点击新闻行查看详情</pre>
            )}
          </div>
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>市场数据与持仓数据（接口快照）</h2>
              <div className={styles.sectionHint}>该区域为主程序接口返回快照，不需要手工编辑。</div>
            </div>
            <button
              type="button"
              className={styles.secondaryButton}
              onClick={() => {
                void refreshRuntimeSnapshot(true);
              }}
              disabled={snapshotLoading}
            >
              {snapshotLoading ? '更新中…' : '更新'}
            </button>
          </div>
          {snapshotStatus ? <div className={styles.sectionHint}>{snapshotStatus}</div> : null}
          <div className={styles.formGrid}>
            <div className={styles.field}>
              <label className={styles.label}>市场数据（只读）</label>
              <pre className={styles.codeBlock}>{marketDataView || '暂无接口数据'}</pre>
            </div>
            <div className={styles.field}>
              <label className={styles.label}>持仓数据（只读）</label>
              <pre className={styles.codeBlock}>{positionDataView || '暂无接口数据'}</pre>
            </div>
          </div>
        </section>

      </div>
    </div>
  );
}

export default NewsLlmTradeConfigPage;
