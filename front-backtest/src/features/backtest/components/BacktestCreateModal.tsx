import { useCallback, useEffect, useMemo, useState } from 'react';
import { z } from 'zod';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { fetchStrategies } from '@store/thunks/strategy';
import { startBacktestRun } from '@store/thunks/backtest';
import {
  fetchMarketDataRangesThunk,
  requestMarketDataBackfillThunk
} from '@store/thunks/marketData';
import {
  selectStrategies,
  selectStrategiesStatus,
  selectStrategiesError
} from '@store/slices/strategySlice';
import {
  selectMarketDataState,
  resetBackfillState
} from '@store/slices/marketDataSlice';
import { selectBacktestRun, setBacktestFormDefaults } from '@store/slices/backtestSlice';
import type { BacktestDataOptions, BacktestFormValues, StrategySummary } from '../types';
import BacktestDataPreviewStep from './BacktestDataPreviewStep';
import styles from './BacktestCreateModal.module.css';

export interface BacktestCreateModalProps {
  open: boolean;
  onClose: () => void;
  initialStrategyId?: string | null;
  initialSymbol?: string | null;
}

type FieldErrors = Partial<Record<keyof BacktestFormValues, string>>;

const formSchema = z.object({
  strategyId: z.string().min(1, '请选择策略'),
  name: z.string().min(1, '请填写名称'),
  symbol: z.string().min(1, '请输入交易品种'),
  timeframe: z.string().min(1, '请选择周期'),
  startDate: z.string().min(1, '请选择开始日期'),
  endDate: z.string().min(1, '请选择结束日期'),
  initialCapital: z.coerce.number().min(0, '初始资金不能为负数'),
  slippageBps: z.coerce.number().min(0, '滑点不能为负数').optional(),
  notes: z.string().optional(),
  dataOptions: z.any().optional()
});

const todayIso = (): string => new Date().toISOString().slice(0, 10);
const weekAgoIso = (): string => new Date(Date.now() - 7 * 24 * 3600 * 1000).toISOString().slice(0, 10);

const buildInitialValues = (defaults?: Partial<BacktestFormValues>): BacktestFormValues => ({
  strategyId: defaults?.strategyId ?? '',
  name: defaults?.name ?? '',
  symbol: defaults?.symbol ?? '',
  timeframe: defaults?.timeframe ?? '1h',
  startDate: defaults?.startDate ?? weekAgoIso(),
  endDate: defaults?.endDate ?? todayIso(),
  initialCapital: defaults?.initialCapital ?? 100000,
  slippageBps: defaults?.slippageBps ?? 0,
  notes: defaults?.notes ?? '',
  dataOptions: defaults?.dataOptions ?? {}
});

const toIsoDateTime = (date: string, endOfDay = false): string => {
  const trimmed = date?.trim();
  if (!trimmed) {
    return new Date().toISOString();
  }
  const suffix = endOfDay ? 'T23:59:59Z' : 'T00:00:00Z';
  return new Date(`${trimmed}${suffix}`).toISOString();
};

const uniqueStreams = (strategy: StrategySummary | null): string[] => {
  if (!strategy) {
    return [];
  }
  const set = new Set<string>();
  for (const stream of strategy.marketDataStreams ?? []) {
    if (stream) {
      set.add(stream);
    }
  }
  for (const stream of strategy.requiredMarketDataStreams ?? []) {
    if (stream) {
      set.add(stream);
    }
  }
  return Array.from(set);
};

export function BacktestCreateModal({
  open,
  onClose,
  initialStrategyId,
  initialSymbol
}: BacktestCreateModalProps) {
  const dispatch = useAppDispatch();
  const strategies = useAppSelector(selectStrategies);
  const strategyStatus = useAppSelector(selectStrategiesStatus);
  const strategyError = useAppSelector(selectStrategiesError);
  const marketDataState = useAppSelector(selectMarketDataState);
  const formDefaults = useAppSelector((state) => state.backtest.formDefaults ?? null);

  const [step, setStep] = useState(0);
  const [formValues, setFormValues] = useState<BacktestFormValues>(() => buildInitialValues(formDefaults ?? undefined));
  const [dataOptions, setDataOptions] = useState<BacktestDataOptions>(() => formDefaults?.dataOptions ?? {});
  const [errors, setErrors] = useState<FieldErrors>({});
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [isNameAuto, setIsNameAuto] = useState<boolean>(() => !(formDefaults?.name && formDefaults?.name.length > 0));

  const selectedStrategy = useMemo<StrategySummary | null>(() => {
    if (!formValues.strategyId) {
      return null;
    }
    return strategies.find((item) => item.id === formValues.strategyId) ?? null;
  }, [formValues.strategyId, strategies]);

  const strategyStreams = useMemo(() => uniqueStreams(selectedStrategy), [selectedStrategy]);
  const suggestedBarStreams = useMemo(
    () => strategyStreams.filter((stream) => stream.toLowerCase().startsWith('bar_')),
    [strategyStreams]
  );

  useEffect(() => {
    if (!open) {
      return;
    }
    setStep(0);
    setErrors({});
    setSubmitError(null);
    setSubmitting(false);
    setFormValues(buildInitialValues(formDefaults ?? undefined));
    setDataOptions(formDefaults?.dataOptions ?? {});
    setIsNameAuto(!(formDefaults?.name && formDefaults?.name.length > 0));
  }, [open, formDefaults]);

  useEffect(() => {
    if (strategyStatus === 'idle' && open) {
      void dispatch(fetchStrategies());
    }
  }, [dispatch, strategyStatus, open]);

  useEffect(() => {
    if (!open) {
      return;
    }
    setFormValues((prev) => {
      const next = { ...prev } as BacktestFormValues;
      if (initialStrategyId && !next.strategyId) {
        next.strategyId = initialStrategyId;
      }
      if (initialSymbol && !next.symbol) {
        next.symbol = initialSymbol;
      }
      return next;
    });
  }, [initialStrategyId, initialSymbol, open]);

  useEffect(() => {
    if (selectedStrategy?.symbol && !formValues.symbol) {
      setFormValues((prev) => ({ ...prev, symbol: selectedStrategy.symbol ?? '' }));
    }
  }, [selectedStrategy, formValues.symbol]);

  useEffect(() => {
    if (!open) {
      return;
    }
    if (!suggestedBarStreams.length) {
      return;
    }
    setDataOptions((prev) => {
      if (prev.backfillDataType) {
        return prev;
      }
      return { ...prev, backfillDataType: suggestedBarStreams[0] };
    });
  }, [open, suggestedBarStreams]);

  useEffect(() => {
    if (!open) {
      return;
    }
    if (!isNameAuto) {
      return;
    }
    const baseName = selectedStrategy?.title ?? selectedStrategy?.name ?? selectedStrategy?.id ?? '';
    if (!baseName || !formValues.symbol.trim()) {
      return;
    }
    const generated = `${baseName} ${formValues.symbol}`.trim();
    if (generated && generated !== formValues.name) {
      setFormValues((prev) => ({ ...prev, name: generated }));
    }
  }, [open, selectedStrategy, formValues.symbol, formValues.name, isNameAuto]);

  useEffect(() => {
    if (!open) {
      return;
    }
    if (!formValues.strategyId || !formValues.symbol) {
      return;
    }
    if (step < 1) {
      return;
    }
    const normalizedSymbol = formValues.symbol.trim();
    if (!normalizedSymbol) {
      return;
    }
    if (marketDataState.lastQuery?.symbol === normalizedSymbol && marketDataState.status !== 'failed') {
      return;
    }
    void dispatch(fetchMarketDataRangesThunk({ symbol: normalizedSymbol }));
  }, [dispatch, open, formValues.strategyId, formValues.symbol, step, marketDataState.lastQuery, marketDataState.status]);

  useEffect(
    () => () => {
      dispatch(resetBackfillState());
    },
    [dispatch]
  );

  const stepTitles = ['选择策略', '数据覆盖', '确认摘要'];

  const stepFieldMap = useMemo<Array<Array<keyof BacktestFormValues>>>(
    () => [
      ['strategyId', 'symbol'],
      [],
      ['name', 'timeframe', 'startDate', 'endDate', 'initialCapital', 'slippageBps']
    ],
    []
  );

  const validateStep = useCallback(
    (index: number) => {
      const fields = stepFieldMap[index] ?? [];
      if (!fields.length) {
        return true;
      }
      const parseResult = formSchema.safeParse({ ...formValues, dataOptions });
      if (parseResult.success) {
        setErrors((prev) => {
          const next = { ...prev } as FieldErrors;
          for (const field of fields) {
            next[field] = undefined;
          }
          return next;
        });
        return true;
      }
      const fieldErrors: FieldErrors = {};
      for (const issue of parseResult.error.issues) {
        const key = issue.path[0] as keyof BacktestFormValues;
        if (fields.includes(key)) {
          fieldErrors[key] = issue.message;
        }
      }
      setErrors((prev) => ({ ...prev, ...fieldErrors }));
      return false;
    },
    [formValues, dataOptions, stepFieldMap]
  );

  const handleChange = (field: keyof BacktestFormValues, value: string | number) => {
    setFormValues((prev) => ({
      ...prev,
      [field]: typeof prev[field] === 'number' ? Number(value) : String(value)
    }) as BacktestFormValues);
    setErrors((prev) => ({ ...prev, [field]: undefined }));
    if (field === 'name') {
      setIsNameAuto(false);
    }
  };

  const handleNameAutoToggle = (checked: boolean) => {
    setIsNameAuto(checked);
  };

  const handleNext = () => {
    if (!validateStep(step)) {
      return;
    }
    setStep((prev) => Math.min(prev + 1, stepTitles.length - 1));
  };

  const handlePrev = () => {
    setStep((prev) => Math.max(prev - 1, 0));
  };

  const handleRefreshRanges = () => {
    const symbol = formValues.symbol.trim();
    if (!symbol) {
      return;
    }
    void dispatch(fetchMarketDataRangesThunk({ symbol, refresh: true }));
  };

  const handleOptionsChange = (options: BacktestDataOptions) => {
    setDataOptions(options);
  };

  const handleSubmit = async () => {
    if (!validateStep(stepTitles.length - 1)) {
      return;
    }
    setSubmitting(true);
    setSubmitError(null);
    try {
      const symbol = formValues.symbol.trim();
      const payload: BacktestFormValues = {
        ...formValues,
        dataOptions
      };

      if (dataOptions.backfillRequested && dataOptions.backfillDataType) {
        await dispatch(
          requestMarketDataBackfillThunk({
            symbol,
            dataType: dataOptions.backfillDataType,
            start: toIsoDateTime(formValues.startDate),
            end: toIsoDateTime(formValues.endDate, true),
            metadata: { source: 'ui-backtest' }
          })
        ).unwrap();
      }

      const result = await dispatch(startBacktestRun(payload)).unwrap();
      dispatch(setBacktestFormDefaults(payload));
      dispatch(selectBacktestRun(result.id));
      onClose();
    } catch (error) {
      const message = error instanceof Error ? error.message : '提交失败，请稍后再试';
      setSubmitError(message);
    } finally {
      setSubmitting(false);
    }
  };

  if (!open) {
    return null;
  }

  const canGoPrev = step > 0;
  const canGoNext = step < stepTitles.length - 1;

  const renderStepOne = () => (
    <div className={styles.formGrid}>
      <div className={styles.formRow}>
        <label htmlFor="strategyId">策略</label>
        <select
          id="strategyId"
          className={styles.formControl}
          value={formValues.strategyId}
          onChange={(event) => handleChange('strategyId', event.target.value)}
        >
          <option value="">请选择策略</option>
          {strategies.map((strategy) => (
            <option key={strategy.id} value={strategy.id}>
              {strategy.title ?? strategy.name}
            </option>
          ))}
        </select>
        {strategyStatus === 'loading' ? <span className={styles.noteText}>正在加载策略...</span> : null}
        {strategyError ? <span className={styles.dangerText}>加载失败：{strategyError}</span> : null}
        {errors.strategyId ? <span className={styles.errorText}>{errors.strategyId}</span> : null}
      </div>
      <div className={styles.formRow}>
        <label htmlFor="symbol">交易品种</label>
        <input
          id="symbol"
          className={styles.formControl}
          value={formValues.symbol}
          onChange={(event) => handleChange('symbol', event.target.value)}
          placeholder="例如：ESU4"
        />
        {errors.symbol ? <span className={styles.errorText}>{errors.symbol}</span> : null}
      </div>
    </div>
  );

  const renderStepThree = () => (
    <div className={styles.formRow}>
      <div className={styles.summaryList}>
        <div className={styles.summaryItem}>
          <span>策略</span>
          <strong>{selectedStrategy?.title ?? selectedStrategy?.name ?? selectedStrategy?.id ?? '未选择'}</strong>
        </div>
        <div className={styles.summaryItem}>
          <span>品种</span>
          <strong>{formValues.symbol || '未填写'}</strong>
        </div>
        <div className={styles.summaryItem}>
          <span>时间范围</span>
          <strong>
            {formValues.startDate} - {formValues.endDate}
          </strong>
        </div>
        <div className={styles.summaryItem}>
          <span>资金 / 滑点</span>
          <strong>
            {formValues.initialCapital.toLocaleString()} / {formValues.slippageBps ?? 0} bps
          </strong>
        </div>
      </div>

      <div className={styles.formGrid}>
        <div className={styles.formRow}>
          <label htmlFor="name">回测名称</label>
          <input
            id="name"
            className={styles.formControl}
            value={formValues.name}
            onChange={(event) => handleChange('name', event.target.value)}
            placeholder="策略名称 + 品种"
          />
          <label className={styles.checkboxOption}>
            <input
              type="checkbox"
              checked={isNameAuto}
              onChange={(event) => handleNameAutoToggle(event.target.checked)}
            />
            <span>根据策略与品种自动命名</span>
          </label>
          {errors.name ? <span className={styles.errorText}>{errors.name}</span> : null}
        </div>
        <div className={styles.formRow}>
          <label htmlFor="timeframe">回测周期</label>
          <select
            id="timeframe"
            className={styles.formControl}
            value={formValues.timeframe}
            onChange={(event) => handleChange('timeframe', event.target.value)}
          >
            <option value="1m">1 分钟</option>
            <option value="5m">5 分钟</option>
            <option value="15m">15 分钟</option>
            <option value="30m">30 分钟</option>
            <option value="1h">1 小时</option>
            <option value="4h">4 小时</option>
            <option value="1d">1 天</option>
          </select>
          {errors.timeframe ? <span className={styles.errorText}>{errors.timeframe}</span> : null}
        </div>
        <div className={styles.formRow}>
          <label htmlFor="startDate">开始日期</label>
          <input
            id="startDate"
            type="date"
            className={styles.formControl}
            value={formValues.startDate}
            onChange={(event) => handleChange('startDate', event.target.value)}
          />
          {errors.startDate ? <span className={styles.errorText}>{errors.startDate}</span> : null}
        </div>
        <div className={styles.formRow}>
          <label htmlFor="endDate">结束日期</label>
          <input
            id="endDate"
            type="date"
            className={styles.formControl}
            value={formValues.endDate}
            onChange={(event) => handleChange('endDate', event.target.value)}
          />
          {errors.endDate ? <span className={styles.errorText}>{errors.endDate}</span> : null}
        </div>
        <div className={styles.formRow}>
          <label htmlFor="initialCapital">初始资金</label>
          <input
            id="initialCapital"
            type="number"
            min={0}
            className={styles.formControl}
            value={formValues.initialCapital}
            onChange={(event) => handleChange('initialCapital', event.target.value)}
          />
          {errors.initialCapital ? <span className={styles.errorText}>{errors.initialCapital}</span> : null}
        </div>
        <div className={styles.formRow}>
          <label htmlFor="slippageBps">滑点（bps）</label>
          <input
            id="slippageBps"
            type="number"
            min={0}
            className={styles.formControl}
            value={formValues.slippageBps ?? 0}
            onChange={(event) => handleChange('slippageBps', event.target.value)}
          />
          {errors.slippageBps ? <span className={styles.errorText}>{errors.slippageBps}</span> : null}
        </div>
        <div className={styles.formRow}>
          <label htmlFor="notes">备注</label>
          <textarea
            id="notes"
            className={styles.formControl}
            value={formValues.notes ?? ''}
            onChange={(event) => handleChange('notes', event.target.value)}
            rows={3}
          />
        </div>
      </div>
      {submitError ? <span className={styles.dangerText}>{submitError}</span> : null}
    </div>
  );

  const renderStepTwo = () => (
    <BacktestDataPreviewStep
      strategy={selectedStrategy}
      symbol={formValues.symbol}
      ranges={marketDataState.ranges}
      status={marketDataState.status}
      error={marketDataState.error}
      preferredSymbol={marketDataState.preferredSymbol ?? undefined}
      lastRefreshed={marketDataState.lastRefreshed ?? undefined}
      onRefresh={handleRefreshRanges}
      options={dataOptions}
      onOptionsChange={handleOptionsChange}
      suggestedBarStreams={suggestedBarStreams}
      backfillStatus={marketDataState.backfillStatus}
      backfillJob={marketDataState.lastBackfillJob ?? undefined}
      backfillError={marketDataState.backfillError}
    />
  );

  return (
    <div className={styles.modalBackdrop} role="dialog" aria-modal="true">
      <div className={styles.modal}>
        <div className={styles.modalHeader}>
          <h2>新建回测</h2>
          <p>{stepTitles[step]}</p>
        </div>
        <div className={styles.modalBody}>
          {step === 0 ? renderStepOne() : null}
          {step === 1 ? renderStepTwo() : null}
          {step === 2 ? renderStepThree() : null}
        </div>
        <div className={styles.modalFooter}>
          <div className={styles.stepIndicator}>
            <strong>
              步骤 {step + 1} / {stepTitles.length}
            </strong>
            <div className={styles.stepDots}>
              {stepTitles.map((_, index) => (
                <span
                  key={index}
                  className={`${styles.stepDot} ${index === step ? styles.stepDotActive : ''}`}
                />
              ))}
            </div>
          </div>
          <div className={styles.actions}>
            <button type="button" className={styles.secondaryButton} onClick={onClose} disabled={submitting}>
              取消
            </button>
            {canGoPrev ? (
              <button type="button" className={styles.secondaryButton} onClick={handlePrev} disabled={submitting}>
                上一步
              </button>
            ) : null}
            {canGoNext ? (
              <button type="button" className={styles.primaryButton} onClick={handleNext} disabled={submitting}>
                下一步
              </button>
            ) : (
              <button
                type="button"
                className={styles.primaryButton}
                onClick={handleSubmit}
                disabled={submitting}
              >
                {submitting ? '提交中...' : '创建并启动'}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

export default BacktestCreateModal;

