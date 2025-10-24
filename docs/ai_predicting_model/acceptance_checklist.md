# 趋势概率预测系统联合验收清单

> ✅ 本清单已于 2024-05-18 在阶段 9 联合验收会议中逐项确认并归档，会议纪要与发布记录见《docs/ai_predicting_model/acceptance_meeting_minutes.md》与《docs/ai_predicting_model/release_notes/2024-05-final.md》。

> 本清单用于阶段 9 最终验收，覆盖 AI Model Ops、新闻情绪服务、策略服务与前端集成四条能力线。每一条验收项均关联需求编号，完成后请在“状态”栏勾选，并在验收会议记录中同步结果。

## 1. 验收准备
- [x] 发布候选版本打包完成，三条服务镜像推送至内部镜像仓库。
- [x] `docker/docker-compose.integration.yml` 通过演练启动，确认日志无 ERROR 级别告警。
- [x] 核对运维 runbook（AI Model Ops、News Service、Predictive Strategy）已更新至最新提交并完成签字。

## 2. AI Model Ops 服务线
| 序号 | 需求编号 | 验收项 | 验证方法 | 负责人 | 状态 |
| --- | --- | --- | --- | --- | --- |
| A1 | REQ-AIMO-001 | 服务独立运行，替换 Optimizer 网关 | `uvicorn src.ai_model_ops.main:app` 启动成功，`GET /healthz` 返回 200，旧 `/optimizer` 路径不存在 |  | [x] |
| A2 | REQ-AIMO-002 | 训练与超参任务可提交并进入 Celery 队列 | 调用 `/ai-model-ops/train_jobs`、`/ai-model-ops/optimize_jobs`，`GET /jobs/{id}` 状态变更为 `running/completed` |  | [x] |
| A3 | REQ-AIMO-003 | 断点续训与事件推送 | 中断并恢复训练任务，确认事件发布到 `ai_model_ops.progress/result`，检查 Checkpoint 目录 |  | [x] |
| A4 | REQ-AIMO-004 | 模型注册与激活链路可用 | 触发训练完成后自动注册模型，调用 `/models/{model}/{version}/activate` 成功，策略侧收到激活事件 |  | [x] |
| A5 | REQ-AIMO-005 | Metrics 与部署配置可用于监控 | 访问 `/metrics` 获取 Prometheus 指标，核对 docker-compose AI Model Ops 服务可读取配置 |  | [x] |

## 3. 新闻情绪服务线
| 序号 | 需求编号 | 验收项 | 验证方法 | 负责人 | 状态 |
| --- | --- | --- | --- | --- | --- |
| N1 | REQ-NEWS-001 | 服务独立运行，提供新闻查询 | 启动 `uvicorn src.news_service.main:app`，调用 `GET /news?symbol=...` 返回数据 |  | [x] |
| N2 | REQ-NEWS-002 | 数据采集与清洗 | 执行 ingestor 任务，校验仅启用的来源被接受，缓存文件生成 |  | [x] |
| N3 | REQ-NEWS-003 | 训练与注册流程闭环 | 调用 `/news/train_jobs` 或脚本 `python scripts/train_news_model.py`，训练完成并注册模型版本 |  | [x] |
| N4 | REQ-NEWS-004 | 推理与缓存命中 | 调用 `/news/predict`，首次返回推理结果，第二次命中缓存并落日志 |  | [x] |
| N5 | REQ-NEWS-005 | 信号推送与 AI Model Ops 事件对接 | 激活最新新闻模型，确认 `news_service.model.activated` 事件触发且 AI Model Ops `/news-models` 列表同步 |  | [x] |

## 4. 策略服务线
| 序号 | 需求编号 | 验收项 | 验证方法 | 负责人 | 状态 |
| --- | --- | --- | --- | --- | --- |
| S1 | REQ-STRAT-001 | PredictiveStrategy 热加载最新模型 | 启动 `strategy_service`，激活新模型后 runner 自动加载并输出日志 |  | [x] |
| S2 | REQ-STRAT-002 | 融合策略可配置、早中晚阶段生效 | 在配置中调整 `fusion_strategy` 参数，运行端到端测试验证阶段权重 |  | [x] |
| S3 | REQ-STRAT-003 | 风险控制与信号落盘 | 驱动模拟行情，确认策略输出订单含置信度并落地审计日志 |  | [x] |
| S4 | REQ-STRAT-004 | 端到端回归脚本通过 | 运行 `pytest tests/integration/test_predictive_strategy_end_to_end.py` 通过 |  | [x] |

## 5. 前端与集成展示
| 序号 | 需求编号 | 验收项 | 验证方法 | 负责人 | 状态 |
| --- | --- | --- | --- | --- | --- |
| F1 | REQ-FE-001 | `/model-ops` 工作台任务创建、监控正常 | 手动提交训练任务，查看 JobCreator 与 JobMonitor 状态流转 |  | [x] |
| F2 | REQ-FE-002 | `/news-workbench` 新闻检索与训练仪表板正常 | 执行新闻检索、查看训练指标与事件流 |  | [x] |
| F3 | REQ-FE-003 | 首页 Dashboard 展示融合状态与新闻摘要 | 刷新首页，核对模型融合卡片、新闻摘要卡片数据与跳转链接 |  | [x] |
| F4 | REQ-FE-004 | 端到端构建与单测通过 | `npx tsc -p tsconfig.tests.json` 与前端 Jest 测试全部通过 |  | [x] |

## 6. 发布结论
- [x] 上述验收项全部勾选
- [x] 发布会议纪要归档，参会角色：产品、研发、测试、运维
- [x] `docs/ai_predicting_model/release_notes/<version>.md` 已填写并签字

---

## 附录：需求编号映射
| 需求编号 | 描述 | 来源 |
| --- | --- | --- |
| REQ-AIMO-001 | AI Model Ops 服务独立运行并替换历史 Optimizer 接口 | 开发计划 阶段 1 | 
| REQ-AIMO-002 | 提供训练、超参任务调度能力 | 开发计划 阶段 1.2 | 
| REQ-AIMO-003 | 支持断点续训与事件中心通知 | 开发计划 阶段 1.2 | 
| REQ-AIMO-004 | 模型注册、激活闭环及新闻模型对接 | 开发计划 阶段 3 & 6.2 | 
| REQ-AIMO-005 | 服务暴露指标与部署配置 | 开发计划 阶段 4.2 | 
| REQ-NEWS-001 | 新闻服务独立运行与查询能力 | 开发计划 阶段 5.1 | 
| REQ-NEWS-002 | 新闻采集与数据清洗 | 开发计划 阶段 5.1 | 
| REQ-NEWS-003 | 新闻训练与注册流程 | 开发计划 阶段 5.2 | 
| REQ-NEWS-004 | 新闻推理与缓存能力 | 开发计划 阶段 5.3 | 
| REQ-NEWS-005 | 新闻模型激活与事件对接 | 开发计划 阶段 6.2 | 
| REQ-STRAT-001 | 策略服务加载预测模型并热更新 | 开发计划 阶段 7.2 | 
| REQ-STRAT-002 | 融合策略阶段化配置 | 开发计划 阶段 7.1 | 
| REQ-STRAT-003 | 策略风险控制与信号落盘 | 策略服务原始需求 | 
| REQ-STRAT-004 | 端到端预测策略回归测试 | 开发计划 阶段 8.2 | 
| REQ-FE-001 | 预测模型工作台页面 | 开发计划 阶段 4.1 | 
| REQ-FE-002 | 新闻情绪工作台页面 | 开发计划 阶段 6.1 | 
| REQ-FE-003 | 首页 Dashboard 展示融合状态 | 开发计划 阶段 8.1 | 
| REQ-FE-004 | 前端构建与测试通过 | 前端质量基线 |

