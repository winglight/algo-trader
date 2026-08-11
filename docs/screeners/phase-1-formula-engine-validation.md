# Screeners Phase 1 共享 Formula Feature Engine 验证结果

状态：**COMPLETED**
完成时间：2026-08-11
范围：共享公式解析、编译、求值、Registry、RVOL 会话函数及 Workflow 兼容

## 1. 阶段结论

Phase 1 Exit Gate 已满足。公式能力由 `ati-shared-sdk` 中的 consumer-neutral 引擎统一提供，Workflow 与未来 Screeners 不再需要分别解释公式。DSL 版本继续使用 `formula_feature_expression.v1`。

RVOL 没有增加 `rvol` 名称判断或 Screener 专属计算分支，而是组合公共字段与公共函数：

```text
sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)
```

## 2. 共享引擎输出

新增 `formula_feature_engine.py`，公开：

- Formula parser、compiler、topological dependency planner 和 evaluator；
- `FormulaFeatureLimits` 与稳定错误码；
- `FormulaSessionContext`；
- `mean_by_session_time()`；
- `evaluate_formula_features()`，供 Workflow 与 Screeners 共同调用；
- Field/Function metadata search DTO；
- `formula_feature_expression.v1` contract。

现有 Workflow 私有 import 名保留为兼容 alias；Indicator Pack 的实际公式执行已切换为共享 `evaluate_formula_features()`。Feature Config Registry 也改为读取同一个 contract 和 compiler，不再维护第二份函数清单。

## 3. 公式与安全语义

支持：

- 数值、布尔和字符串常量；
- 括号、`+ - * /`；
- `< <= > >= == !=` 与 `and/or/not`；
- 因果历史引用 `feature[-N]`；
- `min`、`max`、`abs`、`clamp`、`highest`、`lowest`、`mean_by_session_time`；
- 派生字段前向引用、拓扑排序和完整 cycle path；
- raw field、已声明 feature output 与派生字段类型检查。

拒绝：

- import/任意函数调用；
- attribute escape；
- lambda；
- comprehension；
- assignment expression；
- 正向/动态历史 offset；
- 未声明字段；
- 不兼容类型；
- 超出 expression length、AST node、feature count、dependency、bar/session lookback 上限的公式。

除零、数值缺失和历史不足返回 `None`。比较任一侧缺失时返回 `False`。不会用 `0` 填充缺失历史。

## 4. Session/RVOL 语义

`FormulaSessionContext` 要求每行提供由交易所日历产生的：

- `sessionId`；
- `sessionBucket`；
- timezone；
- session mode。

`mean_by_session_time(series, sessions)`：

1. 排除当前 session；
2. 只取相同 exchange-local bucket；
3. 每个历史 session 最多贡献一个值；
4. 早收市等不存在该 bucket 的 session 视为不可比较并跳过；
5. 只取最近 N 个可比较 session；
6. 不足 N 个时返回 `None`；
7. DST 由 exchange calendar 产生的稳定 bucket 隔离，不按 UTC 时钟匹配。

因此调用方必须先用明确的 `RTH` 或 `EXTENDED` 日历给行情行标注 session，公式引擎不猜测假日、早收市或交易所边界。

## 5. Registry 契约

Field DTO 返回：

```text
key / name / description / resultType / isSeries
```

Function DTO 返回：

```text
key / name / description / signature / argumentTypes / resultType
```

Registry 支持 query 搜索；未来 Screeners Catalog 只需做统一分页、三字符门槛和 Adapter capability 合并，不需要复制公式元数据。

## 6. 验证结果

| 检查 | 结果 |
|---|---|
| Shared SDK 全量测试 | PASS，335 passed |
| Phase 1 + Feature Registry 定向测试 | PASS，25 passed |
| 安全语法拒绝测试 | PASS |
| arithmetic/type/missing/zero division | PASS |
| A → B → C 与 cycle path | PASS |
| RVOL 20-session known fixture | PASS |
| early close / DST / insufficient sessions | PASS |
| Workflow compatibility alias 与 Screeners consumer parity | PASS |
| cost/lookback budget | PASS |
| 本地 Runtime Workflow consumer | PASS，12 passed |
| Cloud Formula/Workflow 精确定向 consumer | PASS，9 passed |
| Ruff（改动文件） | PASS |
| `compileall` / `git diff --check` | PASS |

Cloud 整个 `test_workflow_engine.py` 未作为本阶段 Gate：使用现有通用后端镜像执行时存在与本次公式变更无关的镜像/仓库版本差异和只读数据目录失败。为隔离噪声，已运行其中 9 个直接覆盖公式编译、执行、时间字段、依赖、错误码和 API contract 的测试，全部通过；未修改 Cloud `main`。

## 7. Exit Gate 审核

- [x] RVOL 没有 Screeners 特殊分支；
- [x] Workflow 实际使用共享 evaluator；
- [x] `formula_feature_expression.v1` 保持兼容；
- [x] Workflow 现有公式定向与共享 SDK 全量测试无回归；
- [x] Registry 返回 key/name/description/signature/types；
- [x] session history、DST、early close 和缺失策略有可执行测试；
- [x] AST/cost/lookback 限制有稳定错误码。

Phase 2 可以开始：Broker SDK、IB Adapter 与 Broker Runner 只负责提供标准化 scanner/market/news/session 数据，不得重新实现公式或 RVOL。
