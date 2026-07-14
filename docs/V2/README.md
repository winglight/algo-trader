# V2 设计与实施文档

本目录保存 Algo Trader V2 架构演进方案及经人工审核的阶段设计文档。

当前正式主计划：

- [多资产策略与交易基础设施渐进式演进方案](multi_asset_trading_infrastructure_final_plan.md)

## 阶段文档约定

每个阶段开始开发前，必须先创建并完成人工审核：

```text
docs/V2/phases/phase-N-design.md
docs/V2/phases/phase-N-runbook.md
docs/V2/phases/phase-N-review.md
```

其中：

- `phase-N-design.md`：阶段详细设计和文件级修改方案。
- `phase-N-runbook.md`：验证、部署、运行、监控和回滚说明。
- `phase-N-review.md`：人工审核意见、结论、审核人和审核时间。

阶段状态只能按以下顺序推进：

```text
DRAFT -> UNDER_REVIEW -> APPROVED -> IN_PROGRESS -> VALIDATED -> COMPLETED
```

`phase-N-review.md` 未被人工明确标记为 `APPROVED` 时，不得开始该阶段的代码、数据库、配置或部署修改。AI、自动化任务和开发人员不得根据口头推断、测试通过或上一阶段完成情况自动视为批准。

