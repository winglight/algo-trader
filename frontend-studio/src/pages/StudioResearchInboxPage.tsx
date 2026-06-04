import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  applyResearchSourceAction,
  createManualResearchSource,
  evaluateResearchSource,
  fetchResearchSettings,
  fetchResearchSources,
  generateResearchPreset,
  saveResearchSettings,
  type StudioResearchSettings,
  type StudioResearchSource
} from '@services/studioApi';
import { useAppDispatch } from '@store/hooks';
import { setActiveView } from '@store/studioShellSlice';
import { addToast } from '@store/toastSlice';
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

const scoreValue = (evaluation: Record<string, unknown> | null | undefined, key: string): string => {
  const value = evaluation?.[key];
  return typeof value === 'number' ? value.toFixed(0) : 'n/a';
};

const jsonText = (value: unknown): string => JSON.stringify(value ?? {}, null, 2);

function StudioResearchInboxPage() {
  const dispatch = useAppDispatch();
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
  const [filters, setFilters] = useState({
    status: '',
    sourceType: '',
    query: ''
  });
  const [noteText, setNoteText] = useState('');
  const [duplicateOfSourceId, setDuplicateOfSourceId] = useState('');
  const [presetDraft, setPresetDraft] = useState({ presetId: '', name: '' });

  const selected = useMemo(
    () => sources.find((item) => item.sourceId === selectedId) ?? sources[0] ?? null,
    [selectedId, sources]
  );

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [sourcePayload, settingsPayload] = await Promise.all([
        fetchResearchSources({
          status: filters.status || undefined,
          sourceType: filters.sourceType || undefined,
          query: filters.query || undefined
        }),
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
  }, [filters.query, filters.sourceType, filters.status]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (!feedback) {
      return;
    }
    dispatch(addToast({ message: feedback, variant: 'success', duration: 3000 }));
  }, [dispatch, feedback]);

  useEffect(() => {
    if (!error) {
      return;
    }
    dispatch(addToast({ message: error, variant: 'error', duration: 3000 }));
  }, [dispatch, error]);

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

  const addNote = async (sourceId: string) => {
    if (!noteText.trim()) {
      setError('Note is required.');
      return;
    }
    setError(null);
    await applyResearchSourceAction(sourceId, { actionType: 'add_note', note: noteText.trim() });
    setNoteText('');
    setFeedback('Note saved.');
    await refresh();
  };

  const markDuplicate = async (sourceId: string) => {
    if (!duplicateOfSourceId.trim()) {
      setError('Duplicate source id is required.');
      return;
    }
    setError(null);
    await applyResearchSourceAction(sourceId, {
      actionType: 'mark_duplicate',
      duplicateOfSourceId: duplicateOfSourceId.trim()
    });
    setDuplicateOfSourceId('');
    setFeedback('Duplicate link saved.');
    await refresh();
  };

  const generatePreset = async (source: StudioResearchSource) => {
    setError(null);
    setFeedback(null);
    try {
      const result = await generateResearchPreset(source.sourceId, {
        presetId: presetDraft.presetId || null,
        name: presetDraft.name || source.title,
        category: 'research',
        conflictPolicy: 'version'
      });
      setPresetDraft({ presetId: '', name: '' });
      setFeedback(`Preset generated: ${result.preset.presetId}`);
      await refresh();
      dispatch(setActiveView('workspace'));
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to generate preset.');
    }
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
            <div className={styles.filters}>
              <input
                placeholder="Search"
                value={filters.query}
                onChange={(event) => setFilters({ ...filters, query: event.target.value })}
              />
              <select value={filters.status} onChange={(event) => setFilters({ ...filters, status: event.target.value })}>
                <option value="">All status</option>
                <option value="collected">Collected</option>
                <option value="evaluated">Evaluated</option>
                <option value="duplicate">Duplicate</option>
                <option value="llm_disabled">LLM disabled</option>
                <option value="llm_not_configured">LLM not configured</option>
                <option value="llm_request_failed">LLM failed</option>
              </select>
              <select value={filters.sourceType} onChange={(event) => setFilters({ ...filters, sourceType: event.target.value })}>
                <option value="">All sources</option>
                <option value="manual">Manual</option>
                <option value="github">GitHub</option>
                <option value="youtube">YouTube</option>
                <option value="reddit">Reddit</option>
                <option value="tradingview">TradingView</option>
              </select>
              <button type="button" onClick={() => void refresh()}>Apply</button>
            </div>
            {sources.map((source) => (
              <button key={source.sourceId} type="button" className={source.sourceId === selected?.sourceId ? styles.selectedItem : styles.item} onClick={() => setSelectedId(source.sourceId)}>
                <strong>{source.title}</strong>
                <span>{source.sourceType} · {source.processingStatus}</span>
                <span>Score {scoreValue(source.latestEvaluation, 'overallScore')}</span>
              </button>
            ))}
          </div>
          <div className={styles.detail}>
            {selected ? (
              <>
                <h3>{selected.title}</h3>
                <p>{String(selected.source.description || '')}</p>
                <div className={styles.metaGrid}>
                  <span>Source ID</span>
                  <strong>{selected.sourceId}</strong>
                  <span>Status</span>
                  <strong>{selected.processingStatus}</strong>
                  <span>Action</span>
                  <strong>{String(selected.latestAction?.actionType || 'none')}</strong>
                  <span>Recommended</span>
                  <strong>{String(selected.latestEvaluation?.recommendedAction || 'n/a')}</strong>
                </div>
                <div className={styles.scoreGrid}>
                  <div><span>Overall</span><strong>{scoreValue(selected.latestEvaluation, 'overallScore')}</strong></div>
                  <div><span>Research</span><strong>{scoreValue(selected.latestEvaluation, 'researchValueScore')}</strong></div>
                  <div><span>Clarity</span><strong>{scoreValue(selected.latestEvaluation, 'clarityScore')}</strong></div>
                  <div><span>Risk</span><strong>{scoreValue(selected.latestEvaluation, 'riskScore')}</strong></div>
                </div>
                <div className={styles.tags}>
                  {selected.symbolsMentioned.map((item) => <span key={item}>{item}</span>)}
                  {selected.timeframesMentioned.map((item) => <span key={item}>{item}</span>)}
                </div>
                <div className={styles.actions}>
                  <button type="button" onClick={() => void runEvaluation(selected.sourceId)}>Evaluate</button>
                  <button type="button" onClick={() => void applyAction(selected.sourceId, 'watch')}>Watch</button>
                  <button type="button" onClick={() => void applyAction(selected.sourceId, 'review')}>Review</button>
                  <button type="button" onClick={() => void applyAction(selected.sourceId, 'reject')}>Reject</button>
                </div>
                <div className={styles.inlineForm}>
                  <textarea placeholder="Add note" value={noteText} onChange={(event) => setNoteText(event.target.value)} />
                  <button type="button" onClick={() => void addNote(selected.sourceId)}>Add Note</button>
                </div>
                <div className={styles.inlineForm}>
                  <input placeholder="Duplicate of source id" value={duplicateOfSourceId} onChange={(event) => setDuplicateOfSourceId(event.target.value)} />
                  <button type="button" onClick={() => void markDuplicate(selected.sourceId)}>Mark Duplicate</button>
                </div>
                <div className={styles.generateBox}>
                  <h4>Generate Preset</h4>
                  <input placeholder="Preset id optional" value={presetDraft.presetId} onChange={(event) => setPresetDraft({ ...presetDraft, presetId: event.target.value })} />
                  <input placeholder="Preset name" value={presetDraft.name} onChange={(event) => setPresetDraft({ ...presetDraft, name: event.target.value })} />
                  <button type="button" className={styles.primary} onClick={() => void generatePreset(selected)}>Generate Preset</button>
                </div>
                <pre>{jsonText({ evaluation: selected.latestEvaluation, action: selected.latestAction, source: selected.source })}</pre>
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
