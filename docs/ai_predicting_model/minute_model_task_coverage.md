# 分钟级模型任务覆盖报告

## 1. 方案需求 × 模块验收覆盖矩阵
| 编号 | 方案需求要点 | 关联模块/任务 | 验收/交付条目 |
| --- | --- | --- | --- |
| R1 | 训练架构需插件化，支持多模型阶段链与组合引擎。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L4-L8】【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L80-L83】 | 阶段 2.1-2.3：`trainer.py` 插件化、`CombinationEngine`、各模型 Stage Handler。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L86-L121】 | `pytest` 覆盖多模型构建、组合策略与统一 `PredictionResult`。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L95-L121】 |
| R2 | 环境自检与依赖安装脚本需支持分钟级默认配置与模型依赖自动生成。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L71-L89】 | 阶段 0.1-0.3：`generate_ai_model_ops_env.py`、`bootstrap_models.sh`、依赖清单。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L16-L46】 | 生成 `.env`、`env_check_report.json`，脚本多模型安装回放。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L26-L38】 |
| R3 | 分钟级数据需扩展静态特征、补丁/LOB 张量、多模式导出。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L6-L7】【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L77-L79】 | 阶段 1.1-1.2：`FeatureExtractor`、`DatasetManager` 拓展。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L48-L73】 | 新增指标、多模式导出单测通过并产出样例文件。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L58-L72】 |
| R4 | 数据集需具备分钟级校验（粒度、窗口、缺失率、补丁/LOB 维度）。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L16-L25】 | 阶段 1.3：`validate_trend_datasets.py`。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L74-L84】 | 生成 `validation_report.json`，正常/异常数据用例可区分通过失败。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L82-L84】 |
| R5 | 构建分钟级时间序列与金融模型库，含配置、训练、artifact。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L94-L177】 | 阶段 3.1-3.2：`src/ai/timeseries`、`src/ai/finance_models`。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L123-L157】 | 指定阈值（MAPE、sMAPE、RMSE、MAE、AUC 等）与 checkpoint/特征重要性交付。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L135-L156】 |
| R6 | 强化学习阶段需扩展 FinRL、APEX-DQN、ElegantRL 并输出策略/回测。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L7-L8】【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L178-L200】 | 阶段 3.3：`src/ai/rl_agents`。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L159-L175】 | 年化收益、最大回撤、Reward 提升等验收指标及 checkpoint。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L170-L175】 |
| R7 | 评估与注册需统一指标 schema、记录依赖/奖励/组合元数据。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L8-L9】【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L84-L85】 | 阶段 4.1-4.2：`evaluator.py`、registry 工具。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L177-L203】 | 生成结构化评估报告及 registry manifest。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L190-L203】 |
| R8 | 自动化脚本需覆盖训练、组合、部署与回滚，支持流水线执行。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L86-L89】【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L202-L206】 | 阶段 5.1-5.3：训练 CLI、流水线脚本、配置模板。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L205-L248】 | 训练总结、流水线/部署日志、Runbook 与配置模板。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L214-L239】【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L241-L248】 |
| R9 | 测试、CI 与文档需覆盖分钟级新增能力并形成知识库。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L206-L212】 | 阶段 6.1-6.4：单测、集成测试、CI/CD、文档交付。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L250-L291】 | `pytest -k minute_models`、集成测试、workflow、Playbook/排障文档。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L255-L289】 |
| R10 | Datasets/Models 标签页需新增模型信息条、兼容性校验、转换器联动与模型卡片改版。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L10-L40】 | **缺少规划**：尚无对应开发任务条目。 | **缺少验收**：需定义前端改造与校验验证方式。 |
| R11 | 训练监控需提供进度抽屉、Telemetry 事件与通知联动。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L56-L69】 | **缺少规划**：需新增 Telemetry/通知任务。 | **缺少验收**：需定义事件上报、监控校验方法。 |
| R12 | Job Wizard 需提供模板矩阵、数据规模预览与训练时间估算。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L214-L240】 | **缺少规划**：未纳入现有任务。 | **缺少验收**：需新增 UI 功能、估算准确性标准。 |
| R13 | 数据质量、资源退避、回滚等风险与保障措施需落地。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L208-L212】 | 阶段 5.2 脚本与新增任务 12（风险保障）。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L222-L239】【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L3-L12】 | 流水线日志、回滚脚本及监控策略需量化验证（待补充验收细则）。 |

## 2. 开发任务覆盖状态（1-12）
| 任务编号 | 描述 | 覆盖状态 | 备注 |
| --- | --- | --- | --- |
| 1 | 环境脚本改造与依赖自检 | 覆盖 | 满足 R2 的脚本与验收要求。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L16-L38】 |
| 2 | 分钟级数据扩展（FeatureExtractor & DatasetManager） | 覆盖 | 对应 R3，测试与导出需求已定义。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L48-L73】 |
| 3 | 训练框架插件化（Trainer & Stage 定义） | 覆盖 | 涵盖 R1 的阶段链与组合引擎。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L86-L121】 |
| 4 | 模型实现（TFT/PatchTST/N-HiTS/DeepLOB/Informer/LightGBM） | 覆盖 | 覆盖 R5 的模型库与指标阈值。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L123-L157】 |
| 5 | 强化学习适配（FinRL/APEX-DQN/ElegantRL） | 覆盖 | 对应 R6 的 RL 指标与产物。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L159-L175】 |
| 6 | 自动化脚本与管线（训练、部署、回滚） | 覆盖 | 支撑 R8，含 CLI、流水线与回滚。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L205-L239】 |
| 7 | 评估与注册扩展、组合策略 | 覆盖 | 对应 R1/R7 的组合、评估与 registry。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L95-L203】 |
| 8 | 测试与文档交付 | 覆盖 | 支撑 R9 的测试、CI 与文档。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L250-L291】 |
| 9 | Datasets/Models 标签页改造与兼容性校验 | 缺口 | 新增对齐 R10，尚无实施方案与验收。需需求方确认优先级。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L10-L40】 |
| 10 | 模型训练监控 Telemetry 与通知联动 | 缺口 | 覆盖 R11 的事件/通知能力未排期。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L56-L69】 |
| 11 | Job Wizard 向导与模板管理 | 缺口 | R12 涉及的向导功能未规划。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L214-L240】 |
| 12 | 风险与运营保障措施落地 | 部分覆盖 | 现有流水线脚本覆盖回滚，但数据质量告警与资源退避需细化验收。建议与需求方确认范围。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L208-L212】【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L222-L239】 |

## 3. 缺口、重复与风险评估
- **UI/兼容性改造缺口（任务 9，优先级：高）**：方案对 Datasets/Models 标签页的字段、操作与校验逻辑有明确要求，但计划中未列实施与验收项，需需求方确认是否纳入当前迭代，并补充前端/后端联调任务。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L10-L40】
- **训练监控 Telemetry 缺口（任务 10，优先级：中-高）**：实时进度、事件上报与通知中心联动涉及后端事件流与前端展示，建议定义日志/指标采集标准及失败重试策略后再排期。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L56-L69】
- **Job Wizard 功能缺口（任务 11，优先级：中）**：需确认模板矩阵、数据规模预览与训练时间估算是否作为同一版本交付，建议拆分为 UI 与估算算法两个子任务以降低风险。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L214-L240】
- **风险保障验收不足（任务 12，优先级：中）**：虽然流水线脚本覆盖回滚流程，但数据质量告警、资源退避策略与监控指标尚无量化标准，需要需求方明确验收口径或拆分成可交付子任务。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L208-L212】【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L222-L239】
- **组合与评估任务潜在重复**：任务 3（阶段插件化）与任务 7（评估与注册扩展）均涉及组合引擎配置，需在详细拆分时避免重复实现，可将组合策略实现归属任务 3，注册与指标对齐归属任务 7。 【F:docs/ai_predicting_model/minute_model_integration_scheme.md†L80-L85】【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L95-L203】

## 4. 对需求方的确认事项与后续行动
1. **确认 UI/Telemetry/Job Wizard 范围与优先级**：请需求方确认任务 9-11 是否纳入当前版本，若确认需补充负责人、时间与验收标准，并同步更新前端/后端资源安排。建议在下次例会上输出需求澄清纪要。
2. **细化风险保障验收**：就任务 12 明确“数据质量报警、资源退避、回滚验证”的指标（如阈值、自动化脚本），并决定是否拆分至数据质量或运维团队。
3. **更新任务跟踪**：待需求方确认后，将 `minute_model_integration_development_plan.md` 表格中的任务 9-12 状态从“待需求确认”调整为具体阶段，并在迭代看板建立对应故事/工单以便持续跟踪。 【F:docs/ai_predicting_model/minute_model_integration_development_plan.md†L3-L12】
