# Strategy Studio Upgrade 4 开发进度

更新时间：2026-06-03

## 1. 当前结论

本轮已完成 Strategy Ideas 手工录入、云端 Studio Research Inbox / Settings、后端 Research 数据模型与 API、SPEC Runtime Evaluation 后端 API、以及本地 `/spec-runtime` 参数设置和报告生成入口的 MVP 开发。

当前实现遵循以下边界：

1. Strategy Ideas 先支持 `manual` 手工录入。
2. 本地运行侧接入新的 `strategy_spec_service`，不接入旧 `strategy` 服务。
3. 云端 Studio 的新参数设置已放入 Research 页面内的 Settings 面板。
4. 本地 SPEC Runtime 的新参数设置已放入 `/spec-runtime` 的 deployment detail 区域。
5. LLM 不可用或未启用时不伪造评估结果，返回明确状态。

## 2. 已完成开发项

### 2.1 云端 Studio Research 后端

新增模块：

1. `src/strategy_studio_service/research_schemas.py`
2. `src/strategy_studio_service/research_repository.py`
3. `src/strategy_studio_service/research_service.py`
4. `src/strategy_studio_service/research_api.py`

已接入：

1. `src/strategy_studio_service/application.py`

已提供 API：

1. `GET /strategy-studio/research/settings`
2. `PUT /strategy-studio/research/settings`
3. `GET /strategy-studio/research/sources`
4. `POST /strategy-studio/research/sources/manual`
5. `GET /strategy-studio/research/sources/{source_id}`
6. `POST /strategy-studio/research/sources/{source_id}/actions`
7. `POST /strategy-studio/research/sources/{source_id}/evaluate`

已实现能力：

1. 手工录入 Strategy Idea。
2. 基于内容 hash 去重。
3. Watch / Review / Reject / Note / Mark Duplicate 行为记录。
4. Research 参数保存与读取。
5. LLM 评估触发入口。
6. LLM 未启用、模板缺失或调用失败时返回明确失败状态。

### 2.2 Research LLM 模板

已在 `src/llm/service.py` 增加默认模板：

1. `strategy-research-evaluation-default`
2. module：`strategy_research_evaluation`
3. 输出约定：JSON evaluation payload，包含 summary、scores、assumptions、missing information、risk warnings、recommended actions 等字段。

### 2.3 SPEC Runtime Evaluation 后端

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

### 2.4 数据库 Schema

已更新：

1. `data/mariadb_init.sql`
2. `public/mariadb_init.sql`
3. `cloud/data/mariadb_init.sql`

边界：

1. `data/mariadb_init.sql` 包含云端 Research 表和本地 SPEC Runtime Evaluation 表。
2. `public/mariadb_init.sql` 只包含本地 SPEC Runtime Evaluation 表。
3. `cloud/data/mariadb_init.sql` 只包含云端 Research 表。

新增表：

1. `studio_strategy_sources`
2. `studio_strategy_ai_evaluations`
3. `studio_strategy_idea_actions`
4. `studio_research_settings`
5. `spec_runtime_backtest_baselines`
6. `spec_runtime_daily_performance`
7. `spec_runtime_performance_reports`
8. `spec_runtime_evaluation_settings`

### 2.5 云端 Studio 前端

已更新：

1. `frontend-studio/src/store/studioShellSlice.ts`
2. `frontend-studio/src/services/studioApi.ts`
3. `frontend-studio/src/pages/StudioWorkbenchPage.tsx`

新增：

1. `frontend-studio/src/pages/StudioResearchInboxPage.tsx`
2. `frontend-studio/src/pages/StudioResearchInboxPage.module.css`

已实现 UI：

1. Workbench 新增 `Research` 导航入口。
2. Research Inbox 展示 sources 列表和详情。
3. 支持手工录入 Strategy Idea。
4. 支持 Evaluate / Watch / Review / Reject 操作。
5. 支持 Research Settings 参数设置：
   - collection enabled
   - manual source auto evaluation
   - LLM enabled
   - daily report enabled
   - daily report time
   - max sources per day
   - min novelty score
   - min feasibility score

### 2.6 本地 SPEC Runtime 前端

已更新：

1. `frontend/src/services/specApi.ts`
2. `frontend/src/pages/SpecRuntimePage.tsx`
3. `frontend/src/pages/SpecRuntimePage.module.css`

已实现 UI：

1. `/spec-runtime` deployment detail 中新增 Runtime Evaluation 面板。
2. 支持读取和保存 SPEC Runtime Evaluation 设置。
3. 支持手动生成 daily report。
4. 展示最近报告摘要、recommendation、drift reason、LLM status。

## 3. 未完成项

以下内容没有在本轮完成，不能视为已交付：

1. 外部平台自动采集器未实现，当前只有 `manual` 手工录入。
2. Strategy Idea 到 Generate Preset 的前后端完整链路未实现。
3. Backtest completed run 的 LLM evaluation 接口未实现。
4. Research Daily Report 的定时任务未实现。
5. SPEC Runtime report 的 LLM 文本解释未实现，当前 report 中 `llmStatus` 为 `not_requested` 或 `not_implemented`。
6. SPEC Runtime drift analysis 仍是 MVP 状态，尚未实现严格的 backtest vs paper 统计归因。
7. Cloud Studio Settings 当前实现为 Research 页面内 Settings 面板，不是独立全局设置页面。
8. `/spec-runtime` Settings 当前嵌入 deployment detail，不是独立设置页。
9. 尚未补充自动化单元测试或集成测试。

## 4. 验证结果

已通过：

1. `python3 -m compileall -q src/strategy_studio_service src/strategy_spec_service src/llm`
2. `npm run build` in `frontend-studio`
3. `npm run build` in `frontend`

部分通过 / 有阻塞：

1. `./scripts/run/frontend.sh check` 未完全通过。
2. 失败原因是现有 `frontend/src/components/modals/MarketDataModal.tsx` 中存在两个 ESLint warning，而脚本使用 `--max-warnings 0`。
3. 本轮新增的 `SpecRuntimePage.tsx` TypeScript 解析问题已修复，主前端生产构建已通过。

未执行：

1. 未重启 docker 服务。
2. 未执行真实 API curl 验证。
3. 未执行浏览器 UI 验证。
4. 未执行完整 `pytest`。

## 5. 下一步建议

建议下一轮按以下顺序推进：

1. 重启 `strategy-studio-service` 与 `strategy-spec-service` 所在后端容器，执行 API smoke test。
2. 在云端 Studio UI 手工录入一条 Strategy Idea，验证 source 入库、action 入库、settings 保存。
3. 在 `/spec-runtime` 选择一个 deployment，保存 Runtime Evaluation 设置并生成 daily report。
4. 补充后端 repository/service 层单元测试。
5. 实现 Strategy Idea 到 Generate Preset 的显式人工触发链路。
6. 实现 Backtest completed run 的 LLM evaluation。
7. 将 Research Settings 从页面内面板升级为云端 Studio 独立 Settings 页面，或确认当前嵌入式 Settings 即为目标形态。
