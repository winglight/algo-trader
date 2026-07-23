# Strategy Studio Upgrade 4 开发进度

更新时间：2026-06-03

## 1. 当前结论

当前已按阶段完成 Phase 1、Phase 2、Phase 3 和 Phase 4：

1. Phase 1：Research Inbox MVP。
2. Phase 2：Research 到 Preset 衔接。
3. Phase 3：Backtest LLM Evaluation。
4. Phase 4：本地 SPEC Runtime Baseline、设置与日报。

当前实现遵循以下边界：

1. Strategy Ideas 先支持 `manual` 手工录入。
2. 本地运行侧接入新的 `strategy_spec_service`，不接入旧 `strategy` 服务。
3. 云端 Studio 的新参数设置已放入 Research 页面内的 Settings 面板。
4. 本地 SPEC Runtime 的新参数设置已放入 `/spec-runtime` 的 Settings tab，deployment detail 负责 baseline 和报告操作。
5. LLM 不可用或未启用时不伪造评估结果，返回明确状态。
6. Phase 1/2/3/4 已使用真实 MariaDB、真实 Redis registry、真实 API 做 smoke test。
7. `/spec-runtime` 的 Runtime Evaluation 调用已统一改为正式 `GET /spec/runtime/evaluation/settings`；主程序 API 网关新增 `/spec/*` 代理入口，转发到新的 `strategy_spec_service` 下游 `/spec/*`，认证后接口返回 200。

## 2. 已完成开发项

### 2.1 云端 Studio Research 后端

新增模块：

1. `cloud/backend/src/strategy_studio_service/research_schemas.py`
2. `cloud/backend/src/strategy_studio_service/research_repository.py`
3. `cloud/backend/src/strategy_studio_service/research_service.py`
4. `cloud/backend/src/strategy_studio_service/research_api.py`

已接入：

1. `cloud/backend/src/strategy_studio_service/application.py`

已提供 API：

1. `GET /strategy-studio/research/settings`
2. `PUT /strategy-studio/research/settings`
3. `GET /strategy-studio/research/sources`
4. `POST /strategy-studio/research/sources/manual`
5. `GET /strategy-studio/research/sources/{source_id}`
6. `POST /strategy-studio/research/sources/{source_id}/actions`
7. `POST /strategy-studio/research/sources/{source_id}/evaluate`
8. `POST /strategy-studio/research/sources/{source_id}/generate-preset`

已实现能力：

1. 手工录入 Strategy Idea。
2. 基于内容 hash 去重。
3. Watch / Review / Reject / Note / Mark Duplicate 行为记录。
4. Research 参数保存与读取。
5. LLM 评估触发入口。
6. LLM 未启用、模板缺失或调用失败时返回明确失败状态。
7. 从 Research source 显式生成人工审核 draft preset。
8. 生成 preset 时写入 `researchSourceId` / `researchEvaluationId` metadata。
9. 生成 preset 走现有 preset validate/import 流程，校验失败时直接返回错误。
10. 生成 preset 内显式包含 `risk.v2`、`ee.v2`、`order.v2`、disabled `simulation.v0`，不依赖 validate 兜底补全。

### 2.2 Research / Backtest LLM 模板

已在 `packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py` 增加默认模板：

1. `strategy-research-evaluation-default`
2. `strategy-backtest-evaluation-default`

### 2.3 Backtest AI Evaluation 后端

新增模块：

1. `cloud/backend/src/strategy_studio_service/backtest_evaluation_schemas.py`
2. `cloud/backend/src/strategy_studio_service/backtest_evaluation_repository.py`
3. `cloud/backend/src/strategy_studio_service/backtest_evaluation_service.py`

已接入：

1. `cloud/backend/src/strategy_studio_service/application.py`
2. `cloud/backend/src/strategy_studio_service/backtest_api.py`

已提供 API：

1. `GET /strategy-studio/backtests/runs/{run_id}/ai-evaluation`
2. `POST /strategy-studio/backtests/runs/{run_id}/ai-evaluation`

已实现能力：

1. 只允许 completed backtest run 触发 AI evaluation。
2. 基于现有 backtest runner 构造 report / trades / curves 摘要。
3. 调用 LLM 模板 `strategy-backtest-evaluation-default`。
4. LLM 成功时保存结构化 evaluation JSON。
5. LLM 未配置、请求失败或解析失败时保存明确状态，不伪造评价。
6. evaluation 结果写入真实 MariaDB 表 `studio_backtest_ai_evaluations`。

Backtest evaluation 输出约定：

1. summary。
2. strengths。
3. weaknesses。
4. riskWarnings。
5. overfittingConcerns。
6. paperTestRecommendation。
7. confidenceScore。
8. nextActions。

### 2.4 SPEC Runtime Evaluation 后端

新增模块：

1. `src/strategy_spec_service/runtime_evaluation_schemas.py`
2. `src/strategy_spec_service/runtime_evaluation_repository.py`
3. `src/strategy_spec_service/runtime_evaluation_service.py`

已接入：

1. `src/strategy_spec_service/application.py`
2. `src/strategy_spec_service/api.py`

已提供 API：

1. `GET /spec/runtime/evaluation/settings`
2. `PUT /spec/runtime/evaluation/settings`
3. `GET /spec/deployments/{deployment_id}/evaluation/baseline`
4. `PUT /spec/deployments/{deployment_id}/evaluation/baseline`
5. `POST /spec/runtime/evaluation/reports/generate`
6. `GET /spec/runtime/evaluation/reports`
7. `GET /spec/runtime/evaluation/reports/{report_id}`
8. `GET /spec/deployments/{deployment_id}/evaluation/drift`
9. `POST /spec/deployments/{deployment_id}/evaluation/evaluate`
10. `GET /spec/deployments/{deployment_id}/evaluation/recommendation`

已实现能力：

1. SPEC Runtime Evaluation 参数保存与读取。
2. deployment 级 baseline 保存与读取。
3. 基于 `strategy_spec_service` deployment performance 生成 daily / weekly / monthly report。
4. 写入 daily performance snapshot。
5. 生成 deterministic recommendation：
   - 样本不足：`insufficient_data`
   - 亏损且 profit factor 小于 1：`pause_suggested`
   - 其他：`continue_observation`
6. 生成 drift 状态：
   - 无交易：`insufficient_data`
   - 无 baseline：`baseline_missing`
   - 有 baseline：`random_variation`

### 2.5 数据库 Schema

已更新：

1. `data/algo_trader.sql`
2. `cloud/data/cloud_platform.sql`

边界：

1. `data/algo_trader.sql` 包含本地 SPEC Runtime Evaluation 表。
2. `cloud/data/cloud_platform.sql` 包含云端 Research 表和 Backtest AI Evaluation 表。

新增表：

1. `studio_strategy_sources`
2. `studio_strategy_ai_evaluations`
3. `studio_strategy_idea_actions`
4. `studio_research_settings`
5. `studio_backtest_ai_evaluations`
6. `spec_runtime_backtest_baselines`
7. `spec_runtime_daily_performance`
8. `spec_runtime_performance_reports`
9. `spec_runtime_evaluation_settings`

### 2.6 云端 Studio 前端

已更新：

1. `cloud/frontend-studio/src/store/studioShellSlice.ts`
2. `cloud/frontend-studio/src/services/studioApi.ts`
3. `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx`

新增：

1. `cloud/frontend-studio/src/pages/StudioResearchInboxPage.tsx`
2. `cloud/frontend-studio/src/pages/StudioResearchInboxPage.module.css`

已实现 UI：

1. Workbench 新增 `Research` 导航入口。
2. Research Inbox 展示 sources 列表和详情。
3. 支持手工录入 Strategy Idea。
4. 支持 Evaluate / Watch / Review / Reject 操作。
5. 支持 Add Note / Mark Duplicate 操作。
6. 支持筛选：status / source type / query。
7. 支持评分展示：overall / research / clarity / risk。
8. 支持 Generate Preset，成功后切换回工作台继续现有 Preset/Workflow 流程。
9. 支持 Research Settings 参数设置：
   - collection enabled
   - manual source auto evaluation
   - LLM enabled
   - daily report enabled
   - daily report time
   - max sources per day
   - min novelty score
   - min feasibility score
10. Backtests 页面新增 AI Evaluation panel。
11. 支持生成 Backtest AI Evaluation。
12. 支持展示 recommendation、confidence、LLM log、summary、strengths、weaknesses、risk warnings、next actions。

### 2.7 本地 SPEC Runtime 前端

已更新：

1. `frontend/src/services/specApi.ts`
2. `frontend/src/pages/SpecRuntimePage.tsx`
3. `frontend/src/pages/SpecRuntimePage.module.css`

已实现 UI：

1. `/spec-runtime` 新增页面级 `Runtime / Settings` tab。
2. `Settings` tab 支持读取和保存 SPEC Runtime Evaluation 设置。
3. `Settings` tab 支持配置 enabled、LLM enabled、baseline requirements、daily/weekly/monthly report 时间参数、min paper trades、drift thresholds。
4. deployment detail 的 Runtime Evaluation 面板支持读取 baseline。
5. deployment detail 支持手工录入并保存 baseline JSON。
6. deployment detail 支持手动生成 deterministic daily report。
7. deployment detail 展示最近 daily report 摘要、recommendation、drift reason、LLM status。

## 3. 未完成项

以下内容没有在本轮完成，不能视为已交付：

1. 外部平台自动采集器未实现，当前只有 `manual` 手工录入。
2. Research Daily Report 的定时任务未实现，属于后续阶段。
3. SPEC Runtime report 的 LLM 文本解释未实现，当前 report 中 `llmStatus` 为 `not_requested` 或 `not_implemented`。
4. SPEC Runtime drift analysis 仍是 MVP 状态，尚未实现严格的 backtest vs paper 统计归因。
5. Cloud Studio Settings 当前实现为 Research 页面内 Settings 面板，不是独立全局设置页面。
6. 浏览器 UI 点击验证已尝试，但 Browser 插件启动 Chrome 失败，未形成有效页面点击结果。

## 4. 验证结果

已通过：

1. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m compileall -q cloud/backend/src/strategy_studio_service packages/ati-shared-sdk/src/ati_shared_sdk/llm`
2. `npm run build` in `frontend-studio`
3. `npm run build` in `frontend`
4. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m pytest tests/strategy_studio_service/test_research_phase1_phase2_integration.py`
5. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m pytest tests/strategy_studio_service/test_backtest_ai_evaluation_phase3_integration.py`
6. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m compileall -q src/server/routes/strategy_spec.py src/strategy_spec_service/api.py`
7. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m pytest tests/test_server_license_route_guards.py tests/strategy_studio_service/test_research_phase1_phase2_integration.py tests/strategy_studio_service/test_backtest_ai_evaluation_phase3_integration.py`
8. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m compileall -q src/strategy_spec_service src/server/routes/strategy_spec.py`
9. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m pytest tests/strategy_spec_service/test_runtime_evaluation_phase4_integration.py tests/test_server_license_route_guards.py`
10. `npm --prefix frontend run build`

真实服务 smoke test：

1. MariaDB 表结构已在真实 `algo_trader` 数据库确认存在：
   - `studio_strategy_sources`
   - `studio_strategy_ai_evaluations`
   - `studio_strategy_idea_actions`
   - `studio_research_settings`
   - `studio_preset`
   - `studio_backtest_ai_evaluations`
2. Redis `services:registry` 已确认 `strategy-studio` 在线。
3. `PUT /strategy-studio/research/settings` 已真实写入 settings。
4. `POST /strategy-studio/research/sources/manual` 已真实创建 source：`src_20989103c17542c1`。
5. `POST /strategy-studio/research/sources/{source_id}/actions` 已真实写入 Watch 和 Add Note action。
6. `POST /strategy-studio/research/sources/{source_id}/evaluate` 在当前 LLM 不可用时返回明确失败：`LLM request failed`。
7. `POST /strategy-studio/research/sources/{source_id}/generate-preset` 已真实生成 preset：`research_phase_2_generated_momentum_preset_7542c1`，返回 `issues=[]`。
8. MariaDB 已确认该 source、action、preset 真实落库。
9. Strategy Studio 容器已重启并确认 `GET /healthz` 返回 ok。
10. `POST /strategy-studio/backtests/runs/sbt_a80e19f7f9da/ai-evaluation` 已真实执行。
11. 当前 LLM 请求失败时，接口返回并保存明确状态：`llm_request_failed`。
12. `GET /strategy-studio/backtests/runs/sbt_a80e19f7f9da/ai-evaluation` 已能读取最新 evaluation。
13. MariaDB 已确认 `studio_backtest_ai_evaluations` 中存在 Phase 3 evaluation 记录。
14. `GET http://127.0.0.1:8114/spec/runtime/evaluation/settings` 已真实返回 200。
15. `GET http://127.0.0.1:8000/spec/runtime/evaluation/settings` 未带 token 时返回 401，说明网关正式 `/spec/*` 路径已存在。
16. 使用真实登录 token 调用 `GET http://127.0.0.1:8000/spec/runtime/evaluation/settings` 已真实返回 200，响应包含 `settings.enabled`、`dailyReportTime`、`driftThresholds`、`baseline`。
17. Phase 4 集成测试使用真实 MariaDB 写入并查询 `spec_runtime_evaluation_settings`、`spec_runtime_backtest_baselines`、`spec_runtime_daily_performance`、`spec_runtime_performance_reports`。
18. Phase 4 集成测试使用真实 Redis `services:registry` 确认 `strategy-spec` 注册在线。
19. 使用真实登录 token 调用 `PUT http://127.0.0.1:8000/spec/runtime/evaluation/settings` 已真实返回 200。
20. 使用真实登录 token 调用 `PUT http://127.0.0.1:8000/spec/deployments/{deployment_id}/evaluation/baseline` 已真实返回 200。
21. 使用真实登录 token 调用 `POST http://127.0.0.1:8000/spec/runtime/evaluation/reports/generate` 已真实返回 201，生成 report：`report_3bf1a041908545fd`。
22. 使用真实登录 token 调用 `GET http://127.0.0.1:8000/spec/runtime/evaluation/reports?deployment_id=5&period_type=daily` 已真实返回 200，`total=1`。
23. 主程序前端容器 `algo-trader-frontend` 已重启，`/spec-runtime` 可加载最新 Phase 4 前端代码。

部分通过 / 有阻塞：

1. `./scripts/run/frontend.sh check` 未完全通过。
2. 失败原因是现有 `frontend/src/components/modals/MarketDataModal.tsx` 中存在两个 ESLint warning，而脚本使用 `--max-warnings 0`。
3. 本轮新增的 `SpecRuntimePage.tsx` TypeScript 解析问题已修复，主前端生产构建已通过。

未完成验证：

1. 浏览器 UI 点击验证未完成：Browser 插件启动 Chrome 时页面上下文关闭，并在清理 Chrome 子进程时遇到 EPERM。
2. 未执行完整 `pytest`。

## 5. 下一步建议

建议下一轮按以下顺序推进：

1. 在可用浏览器环境中补做 UI 点击验证：Research Inbox 手工录入、筛选、Note、Duplicate、Generate Preset。
2. 开始 Phase 5：周报/月报、Drift、LLM 建议。
3. 将 Research Settings 从页面内面板升级为云端 Studio 独立 Settings 页面，或确认当前嵌入式 Settings 即为目标形态。

## 6. 2026-06-04 缺陷修复记录

本次按用户反馈完成以下修复：

1. 云端 Studio Workflow Designer 的 EE Edit 弹窗恢复多模板选择。
   - 原因：模板只在 `spec-market` 视图加载，Workflow Designer 内打开 EE 编辑器时可能没有加载模板数据；同时模板应用函数对 `rules` 的解析存在反向判断，导致模板规则无法稳定生成。
   - 修复：EE/Risk 编辑器打开时也加载模板；EE 模板规则统一支持字符串和对象形态。
2. 本地 `/spec-runtime` 执行 Check Update 后再点击 `Update Deployment`，新版本 deployment 不再被旧的 `riskEeOverlay` 覆盖。
   - 原因：前端更新 deployment 时会携带当前 `runtimeOverride`，后端原样保存；如果旧 deployment 上有 `riskEeOverlay`，切换到新 `versionId` 后仍会覆盖新版本包里的 Risk/EE 配置。
   - 修复：`strategy-spec-service` 在 `versionId` 发生变化时移除旧 `runtimeOverride.riskEeOverlay`；同版本 Apply Overlay 仍保持原行为。
3. `/spec-runtime` 和主程序策略详情弹窗的 Risk/EE 摘要改为展示具体规则参数，不再展示分类规则数量。
   - 原先 `1 pre / 1 order / 1 position / 0 account` 表示各规则分组下的规则条数，不是仓位数量；因此修改 `maxOpenPositions` 不会改变该数字。
   - 修复后 Risk 摘要展示 `max order qty`、`max open positions`、`max trades/day`、`max risk/trade`、`daily max loss`。
   - 修复后 EE 摘要展示 `template`、`hard stop`、`take profit RR`、`break even RR`、`trailing ATR`、`time stop bars`。

本次验证：

1. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m compileall -q src/strategy_spec_service cloud/backend/src/strategy_studio_service packages/ati-shared-sdk/src/ati_shared_sdk/common`
2. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m pytest tests/common/test_strategy_studio_phase2.py::test_phase2_spec_template_api_service_methods tests/common/test_risk_ee_spec_phase1.py::test_ee_template_registry_rules_are_supported_by_validator`
3. `docker exec -w /app/frontend algo-trader-frontend npm run build`
4. `docker exec -w /app/frontend-studio algo-trader-frontend-studio npm run build`
5. `docker restart algo-trader-strategy-spec algo-trader-strategy-studio algo-trader-frontend algo-trader-frontend-studio`
6. `GET http://127.0.0.1:8114/healthz` 返回 `{"status":"ok"}`
7. `GET http://127.0.0.1:8112/healthz` 返回 `{"status":"ok"}`
8. `GET http://127.0.0.1:8112/strategy-studio/spec-templates/ee` 返回 6 个 EE template。
9. `GET http://127.0.0.1:8000/spec/runtime/evaluation/settings` 未带 token 返回 401，不是 404，说明正式 `/spec/*` 路由存在并进入认证层。
10. `GET http://127.0.0.1:5173/spec-runtime` 与 `GET http://127.0.0.1:5174` 均返回前端 HTML。

未完成验证：

1. 当前会话未暴露可用 in-app Browser 控制工具，因此没有做浏览器点击级 UI 验证。

## 7. 2026-06-04 EE 模板列表二次修复

用户复测发现云端 Studio Template Editor 的 EE 规则模板仍只显示 `Default Layered`。本次复查确认第一次修复只覆盖了模板接口和模板按钮渲染，但页面实际加载模板时还存在组合请求失败问题：

1. `GET /risk/spec-summary` 和 `GET /sim/templates` 通过 Strategy Studio proxy 返回时触发 `NameError: name 'Response' is not defined`。
2. `StudioWorkbenchPage` 使用同一个 `Promise.all` 同时加载 risk summary、simulation templates、risk templates、EE templates。
3. 任意辅助接口失败都会进入 `catch`，并执行 `setEeTemplates([])`，即使 `GET /strategy-studio/spec-templates/ee` 本身已经返回 6 个模板。
4. 因此弹窗只剩前端硬编码的 `Default Layered`。

修复：

1. `cloud/backend/src/strategy_studio_service/api.py` 补充导入 `fastapi.Response`，修复 Strategy Studio proxy 返回 Response 时的运行时错误。
2. `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx` 将支持数据加载改为 `Promise.allSettled`，EE templates、risk templates、risk summary、simulation templates 分项成功/失败处理；EE 模板接口成功时不会再被其他辅助接口失败清空。

验证：

1. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m compileall -q cloud/backend/src/strategy_studio_service`
2. `docker exec -w /app/frontend-studio algo-trader-frontend-studio npm run build`
3. `docker restart algo-trader-strategy-studio algo-trader-frontend-studio`
4. `GET http://127.0.0.1:8112/healthz` 返回 `{"status":"ok"}`
5. `GET http://127.0.0.1:5174/strategy-studio/spec-templates/ee` 返回 6 个 EE template。
6. `GET http://127.0.0.1:5174/risk/spec-summary?symbol=MNQ` 返回 200。
7. `GET http://127.0.0.1:5174/sim/templates` 返回 200。

仍未完成：

1. Playwright 包存在但本机未安装 Chromium 二进制，无法执行浏览器点击自动化验证；未下载浏览器二进制。

## 8. 2026-06-04 Workflow Designer 侧栏滚动修复

用户反馈 Workflow Designer 画布两侧列表会把页面撑高，需要限制为页面可显示范围高度并支持垂直滚动。

修复：

1. `cloud/frontend-studio/src/pages/StudioWorkbenchPage.module.css` 为普通 `.canvasLayout` 增加视口约束高度：`height: clamp(560px, calc(100vh - 220px), 820px)`。
2. 左侧 `.registryRail` 固定在画布高度内，内部 `.registryList` 独立 `overflow-y: auto`。
3. 右侧 `.nodeDetailPanel` 固定在画布高度内，面板自身 `overflow-y: auto`。
4. 中间 `.workflowCanvas` 改为跟随布局高度 `height: 100%`，不再用 `min-height: 620px` 撑开页面。

验证：

1. `docker exec -w /app/frontend-studio algo-trader-frontend-studio npm run build`
2. `docker restart algo-trader-frontend-studio`
3. `GET http://127.0.0.1:5174` 返回前端 HTML。

仍未完成：

1. 当前环境 Playwright Chromium 二进制未安装，未执行浏览器截图级验证。

## 9. 2026-06-04 Runtime/Config 卡片摘要与字段说明修复

用户反馈 Workflow Designer 中 Risk Policy、Exit Engine、Order Spec、Simulation 四张配置卡片仍展示规则数量、模板数量等不够有意义的信息，并要求 Edit 弹窗中的每个字段像模板 tag 一样提供浮动说明。

修复：

1. `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx` 将 Runtime/Config 卡片摘要改为展示具体参数：
   - Risk Policy：`max order qty`、`max open positions`、`max trades/day`、`max risk/trade`、`daily max loss`。
   - Exit Engine：`template`、`hard stop`、`take profit RR`、`break-even RR`、`trailing ATR`、`time stop bars`。
   - Order Spec：`entry mode`、`exit mode`、`max slippage ticks`、`reject stale quote`。
   - Simulation：`enabled`、`default profile`、`profile name`、`simulation type`、`backend templates`。
2. `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx` 新增 `FieldInfoWrap` 和字段说明字典，覆盖 Risk、EE、Order、Simulation Edit 弹窗中的每个表单字段。
3. `cloud/frontend-studio/src/pages/StudioWorkbenchPage.module.css` 新增 `.fieldInfoAnchor`，复用模板浮窗样式，在 hover/focus 时展示字段的含义、用途、建议值。

验证：

1. `docker exec -w /app/frontend-studio algo-trader-frontend-studio npm run build`
2. `docker restart algo-trader-frontend-studio`
3. `GET http://127.0.0.1:5174` 返回前端 HTML。

仍未完成：

1. 当前环境 Playwright Chromium 二进制未安装，未执行浏览器截图级验证。

## 10. 2026-06-04 Workbench Runtime/Config 布局与结构化编辑修复

用户反馈四张配置卡片和 Edit 弹窗仍不够像成熟产品：卡片太松散、Edit 按钮过大、Source 重复、EE layer 纵向堆叠、规则 tag 不能直接设置。

本次完成：

1. 四张配置卡片改为紧凑布局：
   - 配置摘要字段使用多列换行布局。
   - Edit 按钮移动到卡片右上角，并缩小为标题栏匹配的小按钮。
   - 摘要中补充 template/spec id 信息，便于确认当前是否来自模板。
2. Edit 弹窗删除重复 source：
   - 保留 Raw SPEC / Source Sync 编辑区。
   - 删除底部只读 `formatJson(specEditorDraft)` 预览块，避免出现两个 source 区域。
3. EE layer 面板改为三列横向排列：
   - Risk / Profit / State 三个 layer 水平排列。
   - 每个 layer 内显示可编辑规则卡，而不是只显示计数和只读文本。
4. 规则 tag 改为结构化设置入口：
   - Risk 后端 rule tag 改为可勾选规则开关。
   - EE 规则改为每条规则一个 enable checkbox。
   - EE 规则启用后自动展示该规则的参数输入框；数字、布尔、字符串参数分别使用合适控件。
   - 规则参数更新通过结构化 state 写回，不需要用户直接编辑 source 文本。

验证：

1. `docker exec -w /app/frontend-studio algo-trader-frontend-studio npm run build`
2. `docker restart algo-trader-frontend-studio`
3. `GET http://127.0.0.1:5174` 返回前端 HTML。

仍未完成：

1. 由于当前环境 Playwright Chromium 二进制未安装，未执行浏览器截图级验证。
2. Risk/Order/Simulation 已覆盖当前显式字段和规则开关；若后续 schema 增加更多深层嵌套参数，需要继续扩展结构化表单。

## 11. 2026-06-04 Workflow Designer 保存后定位与版本记录修复

用户反馈 Workflow Designer 修改配置后点击 `Save Workflow` 会刷新并跳到 workflow 列表第一个 workflow，且策略 `TrendTracker 2.1 Pro` 保存前后版本号仍为 V3，没有创建新版本。

修复：

1. `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx` 中 `handleSaveWorkflow` 保存成功后调用 `refreshBase(response.workflow.workflowId)`，刷新列表时明确保留当前 workflow，不再回退到列表第一项。
2. `cloud/backend/src/strategy_studio_service/service.py` 中 `_workflow_version_payload` 扩展版本变更判定范围：
   - 纳入 `executionProfile`、`workflowConfig`、`universeSpec`、`dataSubscriptionSpec`。
   - 纳入 `runtimeSpecs`，覆盖 Risk / EE / Order 配置变更。
   - 纳入 `simulationSpec`、`metricsSpec`、`tradePlan`、`runtimeBindings`、`layout`、`uiLayout`。
   - 保留原有 nodes / edges / outputNodeId / settings 判定。
3. `tests/common/test_strategy_studio_phase2.py` 新增 `test_workflow_runtime_config_change_records_new_version`，覆盖修改 `runtimeSpecs.riskSpec` 后服务层会传递 `record_version=True`，并返回递增后的 active version。

验证：

1. `npm run build`（`frontend-studio`）通过。
2. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m pytest tests/common/test_strategy_studio_phase2.py::test_workflow_runtime_config_change_records_new_version` 通过。
3. `/Users/chenyu/opt/miniconda3/envs/py311/bin/python -m pytest tests/common/test_strategy_studio_phase2.py` 通过，7 个测试全部通过。
4. 已重启 `algo-trader-strategy-studio` 与 `algo-trader-frontend-studio`。
5. 真实 MariaDB 检查：`wf-179d25a865 / TrendTracker 2.1 Pro` 当前仍为 V3，版本表包含 V3/V2/V1；本次修复未擅自写入该策略配置，需用户下一次在页面保存实际变更后验证递增到 V4。

仍未完成：

1. 尚未执行浏览器点击级验证；当前环境缺少 Playwright Chromium 二进制。
2. 需要在真实页面用 `TrendTracker 2.1 Pro` 再做一次保存确认版本从 V3 递增到 V4。

## 12. 2026-06-04 Runtime/Config Template 行与 Order/Simulation 结构化编辑修复

用户反馈四张 Runtime/Config 卡片中 `Template` 字段通常很长，需要放在最下面并占满整行；同时 Order 和 Simulation 的 Edit 弹窗还没有像 Risk/EE 一样优化布局和交互。

本次完成：

1. Runtime/Config 卡片摘要顺序调整：
   - Risk Policy、Exit Engine、Order Spec、Simulation 的 `Template:` 行统一放到摘要最后。
   - `Template:` 行在卡片内使用全宽显示，并允许长 id 自动换行，避免挤占其他字段。
2. Order Spec Edit 弹窗改为结构化分组编辑：
   - `Identity`：spec id、spec type。
   - `Entry Orders`：entry mode、entry limit formula、entry fallback。
   - `Exit Orders`：exit mode、exit limit formula、exit fallback。
   - `Risk & Safety`：default order type、time in force、max slippage ticks、reject stale quote seconds、allow live orders、requires human review。
   - 所有字段继续提供浮动说明，说明含义、用途和建议值。
3. Simulation Edit 弹窗改为结构化分组编辑：
   - `Global`：enabled、template id、default profile id。
   - `Profile`：profile id、profile name、simulation type。
   - `Data Source`：data source type、subscription refs、lookback days。
   - `Execution Model`：fill model、slippage model、fixed slippage ticks、commission model。
   - `Runtime Links`：use Risk Policy、use Exit Engine、use Order Spec。
   - 保留模板按钮和可编辑 Raw SPEC，但常用有效字段已可通过输入框/选择框/checkbox 修改。
4. 新增弹窗分组样式：
   - `editorSectionGrid`、`editorSectionCard`、`compactFormGrid`、`formToggle`。
   - 窄屏下自动单列布局。

验证：

1. `npm run build`（`frontend-studio`）通过。
2. 已重启 `algo-trader-frontend-studio`。
3. 容器内 `fetch('http://127.0.0.1:5174')` 返回 200 和 Vite HTML。

仍未完成：

1. 尚未执行浏览器截图/点击级验证；当前环境缺少 Playwright Chromium 二进制。
2. 宿主机侧 `curl http://127.0.0.1:5174` 在本次检查中仍出现连接拒绝，但 Docker 显示端口映射存在，容器内服务访问正常。

## 13. 2026-06-04 Risk/EE 参数控件联动与枚举字段修复

用户反馈 EE 规则参数中多个字段实际是类型或模式，不应使用自由文本框；Risk 规则模板 checkbox 选中后应显示对应参数输入，取消则隐藏。

本次完成：

1. EE 规则参数控件优化：
   - `mode`、`unit`、`orderType`、`action`、`policy` 等枚举类字段改为下拉框。
   - 数字字段仍使用 number input，布尔字段仍使用 checkbox。
   - 未知字符串字段保留文本输入，避免阻断现有扩展字段。
2. Risk 模板规则联动优化：
   - Risk 模板 checkbox 选中后展开该规则的参数编辑区。
   - checkbox 取消后参数区收起。
   - 参数字段按类型自动使用 number/input/checkbox/select。
3. Order 模板默认值修正：
   - Direct Limit、Marketable Limit、Passive Maker 模板应用时都写入 `defaults.orderType = market`。
   - `timeInForce` 默认 `DAY`，`allowLiveOrders` 默认 `false`，`requiresHumanReview` 默认 `true`。
4. Simulation 中 `commissionModel` 改为下拉框。

验证：

1. `npm run build`（`frontend-studio`）通过。

仍未完成：

1. 尚未执行浏览器截图/点击级验证；当前环境缺少 Playwright Chromium 二进制。

## 14. 2026-07-23 Topstep EE 完整模板与计算预览修复

用户复测发现应用 Topstep 50K EE 模板后只有 `Emergency exit` 启用，并显示 `Calculation unavailable: Workflow not found`。

根因：

1. `ee_template.topstep_50k_combine@2026.07.21` 的 materialized spec 确实只有一条 `emergencyExit`，Risk/Profit layer 为空；这会同时影响编辑器、backtest 和 simulation，不是单纯前端漏画。
2. `preview_ee_calculations` 先通过持久化仓库完成 owner 校验，随后却用 `_find_workflow` 再读进程本地 cache；MariaDB 中存在但当前 worker cache 中不存在的 workflow 因此被错误报告为 `Workflow not found`。
3. 前端预览请求使用 `workflowDraft.workflowId`，没有使用打开 spec editor 时的 canonical `selectedWorkflowId`。
4. `emergencyExit(trigger=account_risk_exit_intent)` 虽已可执行，但 semantic resolver 仍把它归类成 engine/order error，普通 emergency rule 也会误响应 account risk intent。

修复：

1. 修正 `ee_template.topstep_50k_combine@2026.07.21` 的首版内容：使用通用 `hardStop(10 points)`、`takeProfit(2R)` 和 `emergencyExit(account_risk_exit_intent)`，三个 layer 均有可独立执行的默认保护。
2. EE 计算预览改为 async，并通过 `_load_authoritative_workflow_for_edit` 读取权威持久化 workflow。
3. 前端始终使用 `selectedWorkflowId` 请求预览。
4. account-risk emergency semantic 与 engine/order-error semantic 按 `params.trigger` 分离，运行时仅由对应事件触发。

验证：

1. 根目录 execution template 测试：8 passed。
2. Cloud Topstep/EE runtime/计算预览针对性测试：13 passed。
3. `cloud/scripts/run/frontend_studio.sh check`：ESLint、TypeScript 与 Vite production build 通过。
