# Debug Session: spy-qqq-fee

Status: OPEN

## Symptom
- SPY/QQQ 回测手续费在重新运行相同回测后依然计算错误。

## Expected
- ETF/股票在 `IBKR_DEFAULT` 下应按每股收费，而不是继续落入期货/按合约收费路径。

## Hypotheses
1. 回测任务实际运行的不是当前磁盘上的修复代码，而是旧服务/旧进程。
2. SPY/QQQ 在当前回测请求里被识别成了错误资产类型，仍然走了 `per_contract` 分支。
3. 回测任务读取了缓存的旧结果或旧 execution 配置，导致同样的 run 复用了错误手续费。
4. 前端/后端某处把 `commission_model`、symbol 或 execution 参数在提交时改写了，实际落库值与 UI 不一致。
5. 修复只覆盖了 compare/summary 或某一条计算路径，实际订单成交手续费在另一条未修复路径里计算。

## Plan
1. 找到实际回测手续费计算入口与当前运行服务。
2. 仅添加运行时日志打点，记录 symbol、commission model、资产分类、费用分支和单笔手续费。
3. 复现一次 SPY/QQQ 回测并收集日志。
4. 基于日志确认根因后再做最小修复。
