# Orders 服务开发计划

## 目标范围
- 在 `algo-okx/src/services/orders` 实现统一的下单、撤单、查询、成交回报处理，适配 OKX REST/WebSocket。
- 为主程序、策略、风险服务提供订单生命周期管理、批量操作、事件播发能力。
- 保留订单持久化、缓存、重放以及对账工具，确保交易记录可追溯。

## 核心任务
1. **架构迁移**
   - 复制原项目订单服务的目录结构：`controllers`, `services`, `repositories`, `models`, `workers`, `serializers`。
   - 在 `algo-okx/src/services/orders/config.py` 定义环境参数（API key、passphrase、模拟盘开关、撮合模式、速率限制、重试策略）。
2. **API 客户端与签名**
   - 使用 `packages/okx_client` 实现下单、撤单、订单查询、成交回报、Algo 单等接口。
   - 处理 OKX 特有字段（`tdMode`, `ccy`, `instId`, `ordType`, `sz`, `px`, `reduceOnly` 等），封装公共校验与转换函数。
3. **订单生命周期管理**
   - 实现下单前风控校验（调用 Risk 服务）、参数校验、报价转换。
   - 维护订单状态机（`NEW`→`PARTIALLY_FILLED`→`FILLED`/`CANCELED`/`REJECTED`），并将事件写入数据库与缓存。
   - 支持批量撤单、条件单触发、追踪止损、冰山单等高级指令（按原项目覆盖范围）。
4. **事件推送与对账**
   - 将订单事件通过 Redis 频道 `okx.orders.events` 以及消息队列广播给主程序、前端、策略。
   - 编写对账脚本 `algo-okx/scripts/reconcile_orders.py`，对比 OKX 订单与本地记录。
   - 支持导出报表（CSV/Parquet），供财务审计。
5. **容错与监控**
   - 实现失败重试、指数退避、限频保护、节流，并记录失败原因。
   - 集成 Prometheus 指标（下单成功率、平均延迟、拒单数），配置 Grafana 面板。
6. **测试与验收**
   - 单元测试：参数校验、状态机、签名、异常处理。
   - 集成测试：模拟沙盒下单、撤单、成交回报，验证事件推送与数据库写入。
   - 性能测试：高频下单场景下的吞吐与稳定性。

## 交付清单
- `algo-okx/src/services/orders` 代码、配置模板、脚本。
- Dockerfile、启动脚本、CI 工作流。
- 对账工具、监控面板、验收文档。

## 验收标准
- 支持现货、永续合约的主要订单类型，下单成功率与原项目一致。
- 成交回报与订单状态同步延迟 < 1s，事件广播无丢失。
- 对账工具可验证本地与交易所记录一致，监控告警生效。
