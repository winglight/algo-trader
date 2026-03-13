import { useCallback, useEffect, useMemo, useState } from 'react';
import PageHeader from './PageHeader';
import layoutStyles from './PageLayout.module.css';
import styles from './NewsLlmTrade.module.css';
import {
  fetchNewsLlmConfig,
  saveNewsLlmConfig,
  testNewsLlmPrompt,
  type NewsLlmConfig,
  type NewsLlmTestResult,
  type NewsLlmPromptTemplate
} from '@services/newsLlmTrade';
import { fetchNews, type NewsArticle } from '@services/newsService';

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
  '你是金融新闻情绪分析器。请按 symbol 批量打分并返回 JSON：{"items":[{"id":"","sentiment":-1~1,"tag":"推荐买入|推荐卖出|看涨|看跌|中性","reason":"简短依据"}]}。数据源：新闻附件 news.csv。';

const TRADE_TEMPLATE_CONTENT =
  '你是新闻交易分析引擎。请读取新闻附件 news.csv、市场数据附件 market_data.csv、持仓附件 positions.json，生成 JSON：{"signals":[{"symbol":"","action":"buy|sell|hold","confidence":0~1,"strategy":"理由"}]}。';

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
  const [testSample, setTestSample] = useState('以 NVDA 为例，输出今日新闻解读。');
  const [testSymbol, setTestSymbol] = useState('');
  const [testStatus, setTestStatus] = useState<string | null>(null);
  const [previewPrompt, setPreviewPrompt] = useState<string>('');
  const [previewAttachments, setPreviewAttachments] = useState<Record<string, string>>({});
  const [testResponse, setTestResponse] = useState<unknown>(null);
  const [newsItems, setNewsItems] = useState<NewsArticle[]>([]);
  const [newsTotal, setNewsTotal] = useState(0);
  const [newsLoading, setNewsLoading] = useState(false);
  const [selectedNewsId, setSelectedNewsId] = useState<string | null>(null);

  const activePrompt = useMemo(
    () => config.prompts.find((prompt) => prompt.id === config.activePromptId) ?? null,
    [config.prompts, config.activePromptId]
  );
  const selectedNews = useMemo(
    () => newsItems.find((entry) => entry.id === selectedNewsId) ?? null,
    [newsItems, selectedNewsId]
  );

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
        symbol: testSymbol.trim() ? testSymbol.trim() : undefined,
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
  }, [testSymbol]);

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
      const result = await testNewsLlmPrompt({
        promptId: config.activePromptId,
        sample: testSample,
        symbol: testSymbol.trim() ? testSymbol.trim().toUpperCase() : undefined,
        maxNewsItems: 20,
        runLlm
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
            <button type="button" className={styles.secondaryButton} onClick={addSymbol}>
              新增标的
            </button>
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
            <label className={styles.label}>测试输入</label>
            <textarea
              className={styles.textarea}
              value={testSample}
              onChange={(event) => setTestSample(event.target.value)}
            />
          </div>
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
            >
              预览真实模板
            </button>
            <button
              type="button"
              className={styles.primaryButton}
              onClick={() => {
                void runPromptTest(true);
              }}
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
                void refreshNews();
              }}
              disabled={newsLoading}
            >
              {newsLoading ? '刷新中…' : '刷新新闻'}
            </button>
          </div>
          <div className={styles.tableWrapper}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>时间</th>
                  <th>来源</th>
                  <th>标题</th>
                  <th>Symbol</th>
                </tr>
              </thead>
              <tbody>
                {newsItems.length === 0 && !newsLoading ? (
                  <tr>
                    <td className={styles.emptyCell} colSpan={4}>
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
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className={styles.field}>
            <label className={styles.label}>新闻详情</label>
            <pre className={styles.codeBlock}>
              {selectedNews
                ? JSON.stringify(
                    {
                      id: selectedNews.id,
                      title: selectedNews.title,
                      summary: selectedNews.summary,
                      source: selectedNews.source,
                      symbols: selectedNews.symbols,
                      sentiment: selectedNews.sentiment,
                      sentimentTag: selectedNews.sentimentTag,
                      sentimentReason: selectedNews.sentimentReason,
                      publishedAt: selectedNews.publishedAt
                    },
                    null,
                    2
                  )
                : '点击新闻行查看详情'}
            </pre>
          </div>
        </section>

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>市场数据与持仓数据（接口快照）</h2>
              <div className={styles.sectionHint}>该区域为主程序接口返回快照，不需要手工编辑。</div>
            </div>
          </div>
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

        <section className={styles.panel}>
          <div className={styles.sectionHeader}>
            <div>
              <h2 className={styles.sectionTitle}>保存配置</h2>
              <div className={styles.sectionHint}>保存后将通过主程序接口同步到新闻服务。</div>
            </div>
          </div>
          <div className={styles.buttonRow}>
            <button type="button" className={styles.primaryButton} onClick={handleSave} disabled={saving}>
              {saving ? '保存中…' : '保存配置'}
            </button>
            <button type="button" className={styles.secondaryButton} onClick={refreshConfig} disabled={loading}>
              重新加载
            </button>
          </div>
          {success ? <div className={`${styles.statusMessage} ${styles.statusSuccess}`}>{success}</div> : null}
          {error ? <div className={`${styles.statusMessage} ${styles.statusError}`}>{error}</div> : null}
        </section>
      </div>
    </div>
  );
}

export default NewsLlmTradeConfigPage;
