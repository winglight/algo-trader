# Strategy Studio Risk/EE V2 操作与验收手册

本文档用于 Risk/EE V2 上线后的本地操作、迁移审查与 Phase 7 验收。

## 1. 适用范围

- Strategy Studio workflow / preset 的 `runtimeSpecs.riskSpec`、`runtimeSpecs.eeSpec`、`runtimeSpecs.orderSpec`。
- 本地主程序 `/spec-runtime` 的 Risk/EE overlay 查看、编辑、验证与应用。
- Risk 服务中的 Strategy Spec runtime registry、order evaluate v2、exit evaluate v2。
- Orders 服务中的 `workflowId / strategyId / specHash / decisionTraceId` 追踪字段。

## 2. 启动与健康检查

后端：

```bash
docker compose -f docker/docker-compose.yml restart
```

或本地命令行：

```bash
conda activate py311
./scripts/run/backend.sh restart
```

主前端：

```bash
./scripts/run/frontend.sh dev
```

Studio 前端：

```bash
./cloud/scripts/run/frontend_studio.sh dev
```

基础检查：

```bash
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8112/healthz
curl -sS http://127.0.0.1:8103/healthz
curl -sS http://127.0.0.1:8101/healthz
```

## 3. 迁移操作

Dry-run，仅生成报告：

```bash
conda run -n py311 python scripts/maintenance/migrate_strategy_studio_risk_ee_v2.py
```

应用本地 JSON 迁移：

```bash
conda run -n py311 python scripts/maintenance/migrate_strategy_studio_risk_ee_v2.py --apply
```

同时检查数据库对象：

```bash
conda run -n py311 python scripts/maintenance/migrate_strategy_studio_risk_ee_v2.py --database
```

如需指定数据库：

```bash
conda run -n py311 python scripts/maintenance/migrate_strategy_studio_risk_ee_v2.py --database --database-url "$MARIADB_URL"
```

迁移输出：

- 报告：`data/strategy_studio/risk_ee_v2_migration_report.json`
- 文件备份：`data/strategy_studio/presets.json.bak`、`data/strategy_studio/workflow context.json.bak`
- 每条记录包含 `migrationId / sourceVersion / targetVersion / changedPaths / warnings / requiresReview / beforeSpecHash / afterSpecHash`

迁移审查规则：

- `requiresReview=true` 的 preset/workflow 需要人工确认 risk/EE 参数后再发布。
- 缺失策略级 EE 且允许 fallback 时，保留 `legacyAssetEESpec`。
- 缺失策略级 EE 且不允许 fallback 时，Risk/EE validator 必须拒绝。
- active workflow 生成 Minimal Guardrails 时必须标记 review。

## 4. Studio 工作流验收

1. 打开 Studio 前端。
2. 安装或创建 preset。
3. 确认 workflow payload 中存在：
   - `runtimeSpecs.riskSpec.schemaVersion = risk.v2`
   - `runtimeSpecs.eeSpec.schemaVersion = ee.v2`
   - `runtimeSpecs.orderSpec.schemaVersion = order.v2`
4. 对 `requiresReview=true` 的对象，人工检查 `riskSpec.rules` 与 `eeSpec.strategyEESpec/legacyAssetEESpec`。
5. 保存 workflow 后，运行导出或发布流程，确认 SPEC V2 validator 通过。

## 5. 本地 `/spec-runtime` 操作

入口：

```text
http://127.0.0.1:5173/spec-runtime
```

指定 deployment 与 Risk/EE 面板：

```text
http://127.0.0.1:5173/spec-runtime?deploymentId=<id>&panel=risk-ee
```

操作顺序：

1. 选择 deployment。
2. 查看 Runtime Rules 中的 Risk / EE effective spec。
3. 点击 `Edit Risk` 或 `Edit EE`。
4. 修改结构化字段或 Raw JSON/YAML。
5. 点击校验，确认无 error。
6. 应用 overlay；变更只写入 deployment 的 `runtimeOverride.riskEeOverlay`。
7. 重新打开 deployment，确认 `effective-risk-ee` 反映 overlay。

相关接口：

```bash
curl -sS http://127.0.0.1:8000/specs/deployments
curl -sS http://127.0.0.1:8000/spec/deployments/<id>/effective-risk-ee
curl -sS -X POST http://127.0.0.1:8000/spec/deployments/<id>/risk-ee/validate
```

## 6. Risk / Orders 链路验收

Risk runtime 注册：

- 启动 deployment 后，Strategy Spec Service 会向 Risk 注册：
  - `workflowId`
  - `strategyId`
  - `specHash`
  - `riskManagementSpec`
  - `exitEngineSpec`

Spec runtime 身份：

- live/runtime 交易链路中的 canonical owner 固定为 `spec-deployment:<deploymentId>`。
- `workflowId` 只用于链路追踪和版本定位，不得写入订单 `strategy`，不得作为 Risk/EE owner 或绩效 owner。
- Risk runtime record 必须携带 `deploymentId`；缺失时 Risk/EE 必须拒绝生成保护止损、止盈、平仓或减仓订单，不能回退到 `workflowId`、旧 `strategyId` 或任何占位 identity。

Order evaluate v2：

- 请求携带 `workflowId / strategyId / specHash` 时优先使用策略级 Risk spec。
- 策略级 Risk spec 会 shadow 旧资产级规则，并产生审计信息。
- 缺少策略级 Risk 且未允许 fallback 时应拒绝。

Orders 落库：

- 订单记录必须保存：
  - `workflow_id`
  - `strategy`
  - `metrics_owner_id`
  - `spec_hash`
  - `decision_trace_id`
  - 风控降级后的最终订单参数
- 对 Spec deployment 订单，`strategy` 与 `metrics_owner_id` 必须同时等于 `spec-deployment:<deploymentId>`。
- Risk/EE 生成的 close/reduce order metadata 必须包含：
  - `close_position=true`
  - `reduce_only=true`
  - `metrics_owner_id=spec-deployment:<deploymentId>`
  - `strategy_id=spec-deployment:<deploymentId>`
- 如果提交 payload 同时出现 workflow id 形式的 `strategy` 和 canonical `metrics_owner_id`，Orders 持久化必须以 `metrics_owner_id` 为准；该规则只适用于 live runtime 写入，不代表对历史数据做兼容修复。
- active exit order 检测必须依赖订单状态、方向、数量、账户和上述 close/reduce metadata。已有 active exit order 时，即使 close guard 已超过短期窗口，也不得重复提交同方向退出单。

示例查询：

```bash
curl -sS 'http://127.0.0.1:8101/orders?decision_trace_id=<decisionTraceId>'
```

验收断言：

- 查询到的 Spec deployment 订单中，`strategy == metrics_owner_id == spec-deployment:<deploymentId>`。
- `workflow_id` 保留原 workflow id，但不得出现在 `strategy` 或 `metrics_owner_id` 中。
- 风控保护单、止盈单和平仓单都带有 close/reduce metadata，可被 active exit order 检测识别。
- 缺少 `deploymentId` 的 runtime record 不产生 Risk/EE 订单，并记录明确错误日志。

## 7. Phase 7 验收清单

- 云端 Studio 不连接本地 Risk/Simulation，也能创建完整 SPEC V2 workflow。
- 新 preset 安装后包含 Risk/EE spec。
- Agent 创建 preset 时包含 Risk/EE spec。
- 策略级 Risk 覆盖资产级 Risk。
- 策略级 EE 覆盖资产级 EE。
- 缺少策略级 EE 且 fallback 允许时走 legacy asset EE。
- 缺少策略级 EE 且 fallback 不允许时拒绝运行。
- `/spec-runtime` 可显示并编辑本地 Risk/EE，且必须通过 deployment 生效。
- Spec deployment 订单身份统一：`strategy`、`metrics_owner_id`、Risk/EE owner、绩效 owner 均为 `spec-deployment:<deploymentId>`。
- `workflowId` 只用于追踪字段，不参与交易归因。
- 主页面 spec 策略详情弹窗展示 compact 基础信息、绩效、Risk、EE 与相关日志。
- 本地修改 symbol 后可生成 overlay 并调整 Risk/EE。
- 旧 preset/workflow 可迁移，且 migration report 可审查。

## 8. 回滚

本地 JSON：

```bash
cp data/strategy_studio/presets.json.bak data/strategy_studio/presets.json
cp data/strategy_studio/workflow context.json.bak data/strategy_studio/workflow context.json
```

Preset 回滚：

- 使用 preset revision 列表选择上一 revision。

Workflow 回滚：

- 使用 workflow version 列表选择上一 version。

Runtime overlay 回滚：

- 删除 deployment 的 `runtimeOverride.riskEeOverlay`，即可恢复 base spec。
