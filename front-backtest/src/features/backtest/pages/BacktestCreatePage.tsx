import { useMemo, useState } from 'react';
import { z } from 'zod';
import { useNavigate } from 'react-router-dom';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { startBacktestRun } from '@store/thunks/backtest';
import { selectBacktestRun, setBacktestFormDefaults } from '@store/slices/backtestSlice';
import type { BacktestFormValues } from '@features/backtest/types';
import type { RootState } from '@store/index';

// 多步骤/分组表单的校验规则
const schema = z.object({
  strategyId: z.string().min(1, '请选择或输入策略 ID'),
  name: z.string().min(1, '请输入回测名称'),
  symbol: z.string().min(1, '请输入交易品种代码'),
  timeframe: z.string().min(1, '请选择或输入周期'),
  startDate: z.string().min(1, '请选择开始日期'),
  endDate: z.string().min(1, '请选择结束日期'),
  initialCapital: z.coerce.number().min(0, '初始资金不能为负数'),
  slippageBps: z.coerce.number().min(0, '滑点不能为负数').optional(),
  notes: z.string().optional()
});

const buildInitialValues = (defaults?: Partial<BacktestFormValues>): BacktestFormValues => ({
  strategyId: defaults?.strategyId ?? '',
  name: defaults?.name ?? '',
  symbol: defaults?.symbol ?? '',
  timeframe: defaults?.timeframe ?? '1h',
  startDate: defaults?.startDate ?? '',
  endDate: defaults?.endDate ?? '',
  initialCapital: defaults?.initialCapital ?? 100000,
  slippageBps: defaults?.slippageBps ?? 0,
  notes: defaults?.notes ?? ''
});

function FieldError({ message }: { message?: string }) {
  if (!message) return null;
  return <div style={{ color: '#c00', fontSize: 12, marginTop: 4 }}>{message}</div>;
}

export function BacktestCreatePage() {
  const dispatch = useAppDispatch();
  const navigate = useNavigate();
  const defaults = useAppSelector((s: RootState) => s.backtest.formDefaults ?? null);
  const [step, setStep] = useState(0);
  const [values, setValues] = useState<BacktestFormValues>(() => buildInitialValues(defaults ?? undefined));
  const [errors, setErrors] = useState<Partial<Record<keyof BacktestFormValues, string>>>({});

  const stepTitles = ['策略', '市场', '资金与参数'];

  const currentStepFields: Array<(keyof BacktestFormValues)> = useMemo(() => {
    if (step === 0) return ['strategyId', 'name'];
    if (step === 1) return ['symbol', 'timeframe', 'startDate', 'endDate'];
    return ['initialCapital', 'slippageBps', 'notes'];
  }, [step]);

  const validateStep = (): boolean => {
    const parse = schema.safeParse(values);
    if (parse.success) {
      setErrors({});
      return true;
    }
    const fieldErrors: Partial<Record<keyof BacktestFormValues, string>> = {};
    for (const issue of parse.error.issues) {
      const pathKey = issue.path[0] as keyof BacktestFormValues;
      if (currentStepFields.includes(pathKey)) {
        fieldErrors[pathKey] = issue.message;
      }
    }
    setErrors((prev) => ({ ...prev, ...fieldErrors }));
    return false;
  };

  const canPrev = step > 0;
  const canNext = step < stepTitles.length - 1;

  const goNext = () => {
    if (!validateStep()) return;
    if (canNext) setStep((s) => s + 1);
  };
  const goPrev = () => {
    if (canPrev) setStep((s) => s - 1);
  };

  const onChange = (field: keyof BacktestFormValues) =>
    (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
      const t = e.target;
      setValues((v) => ({ ...v, [field]: t.type === 'number' ? Number(t.value) : t.value }));
      setErrors((prev) => ({ ...prev, [field]: undefined }));
    };

  const onSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const parse = schema.safeParse(values);
    if (!parse.success) {
      const fieldErrors: Partial<Record<keyof BacktestFormValues, string>> = {};
      for (const issue of parse.error.issues) {
        const pathKey = issue.path[0] as keyof BacktestFormValues;
        fieldErrors[pathKey] = issue.message;
      }
      setErrors(fieldErrors);
      alert('请完善必填项后再提交');
      return;
    }
    try {
      const result = await dispatch(startBacktestRun(values)).unwrap();
      dispatch(setBacktestFormDefaults(values));
      dispatch(selectBacktestRun(result.id));
      alert('回测已创建并开始运行');
      navigate(`/backtest/runs/${result.id}`);
      setValues(buildInitialValues(values));
      setStep(0);
    } catch (error) {
      const message = error instanceof Error && error.message ? error.message : '创建回测失败';
      alert(message);
    }
  };

  return (
    <div style={{ padding: 24 }} data-testid="backtest-create-page">
      <h2>新建回测</h2>
      <p>步骤：{step + 1} / {stepTitles.length}（{stepTitles[step]}）</p>
      <form onSubmit={onSubmit} style={{ display: 'grid', gap: 16, maxWidth: 520 }}>
        {step === 0 && (
          <>
            <label>
              策略 ID
              <input type="text" name="strategyId" value={values.strategyId} onChange={onChange('strategyId')} />
              <FieldError message={errors.strategyId} />
            </label>
            <label>
              回测名称
              <input type="text" name="name" value={values.name} onChange={onChange('name')} />
              <FieldError message={errors.name} />
            </label>
          </>
        )}
        {step === 1 && (
          <>
            <label>
              交易品种
              <input type="text" name="symbol" value={values.symbol} onChange={onChange('symbol')} />
              <FieldError message={errors.symbol} />
            </label>
            <label>
              周期
              <select name="timeframe" value={values.timeframe} onChange={onChange('timeframe')}>
                <option value="1m">1m</option>
                <option value="5m">5m</option>
                <option value="15m">15m</option>
                <option value="1h">1h</option>
                <option value="1d">1d</option>
              </select>
              <FieldError message={errors.timeframe} />
            </label>
            <label>
              开始日期
              <input type="date" name="startDate" value={values.startDate} onChange={onChange('startDate')} />
              <FieldError message={errors.startDate} />
            </label>
            <label>
              结束日期
              <input type="date" name="endDate" value={values.endDate} onChange={onChange('endDate')} />
              <FieldError message={errors.endDate} />
            </label>
          </>
        )}
        {step === 2 && (
          <>
            <label>
              初始资金
              <input type="number" name="initialCapital" value={values.initialCapital} onChange={onChange('initialCapital')} min={0} step={1000} />
              <FieldError message={errors.initialCapital} />
            </label>
            <label>
              滑点（bps）
              <input type="number" name="slippageBps" value={values.slippageBps ?? 0} onChange={onChange('slippageBps')} min={0} />
              <FieldError message={errors.slippageBps} />
            </label>
            <label>
              备注
              <input type="text" name="notes" value={values.notes ?? ''} onChange={onChange('notes')} />
            </label>
          </>
        )}

        <div style={{ display: 'flex', gap: 8 }}>
          <button type="button" onClick={goPrev} disabled={!canPrev}>上一步</button>
          {canNext ? (
            <button type="button" onClick={goNext}>下一步</button>
          ) : (
            <button type="submit">创建并运行</button>
          )}
        </div>
      </form>
    </div>
  );
}

export default BacktestCreatePage;