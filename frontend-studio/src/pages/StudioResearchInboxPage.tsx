import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  applyResearchSourceAction,
  createManualResearchSource,
  evaluateResearchSource,
  fetchResearchSettings,
  fetchResearchSources,
  saveResearchSettings,
  type StudioResearchSettings,
  type StudioResearchSource
} from '@services/studioApi';
import styles from './StudioResearchInboxPage.module.css';

const defaultSettings: StudioResearchSettings = {
  collectEnabled: false,
  allowedSources: ['manual', 'github', 'youtube', 'reddit', 'tradingview'],
  manualEntryAutoEvaluate: true,
  collectCron: '0 8 * * *',
  maxSourcesPerRun: 100,
  dedup: { enabled: true, titleSimilarityThreshold: 0.86, contentHashEnabled: true },
  llm: {
    enabled: true,
    summaryTemplateId: 'strategy-research-summary-default',
    evaluationTemplateId: 'strategy-research-evaluation-default'
  },
  thresholds: { rejectBelow: 40, watchBelow: 60, reviewBelow: 75 },
  researchDailyReportEnabled: true
};

const splitList = (value: string): string[] =>
  value
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean);

function StudioResearchInboxPage() {
  const [sources, setSources] = useState<StudioResearchSource[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [settings, setSettings] = useState<StudioResearchSettings>(defaultSettings);
  const [mode, setMode] = useState<'inbox' | 'settings'>('inbox');
  const [feedback, setFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [draft, setDraft] = useState({
    title: '',
    description: '',
    symbols: '',
    timeframes: '',
    tags: '',
    note: ''
  });

  const selected = useMemo(
    () => sources.find((item) => item.sourceId === selectedId) ?? sources[0] ?? null,
    [selectedId, sources]
  );

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [sourcePayload, settingsPayload] = await Promise.all([
        fetchResearchSources(),
        fetchResearchSettings()
      ]);
      setSources(sourcePayload.items);
      setSettings(settingsPayload.settings);
      setSelectedId((current) =>
        current && sourcePayload.items.some((item) => item.sourceId === current)
          ? current
          : sourcePayload.items[0]?.sourceId ?? null
      );
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to load research inbox.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const submitManualIdea = async () => {
    if (!draft.description.trim()) {
      setError('Description is required.');
      return;
    }
    setError(null);
    setFeedback(null);
    try {
      const response = await createManualResearchSource({
        title: draft.title || null,
        description: draft.description,
        symbolsMentioned: splitList(draft.symbols),
        timeframesMentioned: splitList(draft.timeframes),
        tags: splitList(draft.tags),
        note: draft.note || null
      });
      setDraft({ title: '', description: '', symbols: '', timeframes: '', tags: '', note: '' });
      setFeedback('Manual idea saved.');
      await refresh();
      setSelectedId(response.source.sourceId);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to save manual idea.');
    }
  };

  const runEvaluation = async (sourceId: string) => {
    setError(null);
    setFeedback(null);
    const result = await evaluateResearchSource(sourceId);
    if (!result.ok) {
      setError(result.error || 'Evaluation failed.');
      await refresh();
      return;
    }
    setFeedback('Evaluation completed.');
    await refresh();
  };

  const applyAction = async (sourceId: string, actionType: 'reject' | 'watch' | 'review') => {
    setError(null);
    await applyResearchSourceAction(sourceId, { actionType });
    setFeedback(`Marked ${actionType}.`);
    await refresh();
  };

  const saveSettings = async () => {
    setError(null);
    setFeedback(null);
    try {
      const result = await saveResearchSettings(settings);
      setSettings(result.settings);
      setFeedback('Settings saved.');
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to save settings.');
    }
  };

  return (
    <section className={styles.shell}>
      <div className={styles.header}>
        <div>
          <h2>Research Inbox</h2>
          <p>Manual Strategy Ideas and AI triage for the Strategy Studio flow.</p>
        </div>
        <div className={styles.segmented}>
          <button type="button" className={mode === 'inbox' ? styles.active : ''} onClick={() => setMode('inbox')}>Inbox</button>
          <button type="button" className={mode === 'settings' ? styles.active : ''} onClick={() => setMode('settings')}>Settings</button>
        </div>
      </div>
      {feedback ? <div className={styles.success}>{feedback}</div> : null}
      {error ? <div className={styles.error}>{error}</div> : null}
      {mode === 'settings' ? (
        <div className={styles.settingsGrid}>
          <label>
            <span>Collect enabled</span>
            <input type="checkbox" checked={settings.collectEnabled} onChange={(event) => setSettings({ ...settings, collectEnabled: event.target.checked })} />
          </label>
          <label>
            <span>Manual auto evaluate</span>
            <input type="checkbox" checked={settings.manualEntryAutoEvaluate} onChange={(event) => setSettings({ ...settings, manualEntryAutoEvaluate: event.target.checked })} />
          </label>
          <label>
            <span>LLM enabled</span>
            <input type="checkbox" checked={settings.llm.enabled} onChange={(event) => setSettings({ ...settings, llm: { ...settings.llm, enabled: event.target.checked } })} />
          </label>
          <label>
            <span>Collect cron</span>
            <input value={settings.collectCron} onChange={(event) => setSettings({ ...settings, collectCron: event.target.value })} />
          </label>
          <label>
            <span>Max sources per run</span>
            <input type="number" value={settings.maxSourcesPerRun} onChange={(event) => setSettings({ ...settings, maxSourcesPerRun: Number(event.target.value) || 1 })} />
          </label>
          <label>
            <span>Reject below</span>
            <input type="number" value={settings.thresholds.rejectBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, rejectBelow: Number(event.target.value) } })} />
          </label>
          <label>
            <span>Watch below</span>
            <input type="number" value={settings.thresholds.watchBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, watchBelow: Number(event.target.value) } })} />
          </label>
          <label>
            <span>Review below</span>
            <input type="number" value={settings.thresholds.reviewBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, reviewBelow: Number(event.target.value) } })} />
          </label>
          <button type="button" className={styles.primary} onClick={saveSettings}>Save settings</button>
        </div>
      ) : (
        <div className={styles.layout}>
          <form className={styles.form} onSubmit={(event) => { event.preventDefault(); void submitManualIdea(); }}>
            <h3>New Manual Idea</h3>
            <input placeholder="Title" value={draft.title} onChange={(event) => setDraft({ ...draft, title: event.target.value })} />
            <textarea placeholder="Strategy description" value={draft.description} onChange={(event) => setDraft({ ...draft, description: event.target.value })} />
            <input placeholder="Symbols, comma separated" value={draft.symbols} onChange={(event) => setDraft({ ...draft, symbols: event.target.value })} />
            <input placeholder="Timeframes, comma separated" value={draft.timeframes} onChange={(event) => setDraft({ ...draft, timeframes: event.target.value })} />
            <input placeholder="Tags, comma separated" value={draft.tags} onChange={(event) => setDraft({ ...draft, tags: event.target.value })} />
            <textarea placeholder="Note" value={draft.note} onChange={(event) => setDraft({ ...draft, note: event.target.value })} />
            <button type="submit" className={styles.primary}>Save idea</button>
          </form>
          <div className={styles.list}>
            <h3>Ideas {loading ? '...' : `(${sources.length})`}</h3>
            {sources.map((source) => (
              <button key={source.sourceId} type="button" className={source.sourceId === selected?.sourceId ? styles.selectedItem : styles.item} onClick={() => setSelectedId(source.sourceId)}>
                <strong>{source.title}</strong>
                <span>{source.sourceType} · {source.processingStatus}</span>
              </button>
            ))}
          </div>
          <div className={styles.detail}>
            {selected ? (
              <>
                <h3>{selected.title}</h3>
                <p>{String(selected.source.description || '')}</p>
                <div className={styles.tags}>
                  {selected.symbolsMentioned.map((item) => <span key={item}>{item}</span>)}
                  {selected.timeframesMentioned.map((item) => <span key={item}>{item}</span>)}
                </div>
                <pre>{JSON.stringify(selected.latestEvaluation ?? selected.latestAction ?? selected.source, null, 2)}</pre>
                <div className={styles.actions}>
                  <button type="button" onClick={() => void runEvaluation(selected.sourceId)}>Evaluate</button>
                  <button type="button" onClick={() => void applyAction(selected.sourceId, 'watch')}>Watch</button>
                  <button type="button" onClick={() => void applyAction(selected.sourceId, 'review')}>Review</button>
                  <button type="button" onClick={() => void applyAction(selected.sourceId, 'reject')}>Reject</button>
                </div>
              </>
            ) : (
              <div className={styles.empty}>No strategy ideas yet.</div>
            )}
          </div>
        </div>
      )}
    </section>
  );
}

export default StudioResearchInboxPage;
