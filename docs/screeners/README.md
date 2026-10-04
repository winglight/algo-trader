# Screeners 独立服务设计文档

本目录定义 ATI 本地交易系统 `screeners` 独立服务的共享架构、版本设计和当前开发计划。旧 Strategy Screener 前后端代码直接删除，不迁移配置或结果，也不提供兼容、只读或过渡流程。

## 版本与文档

| 文档 | 范围 | 是否当前开发 |
|---|---|---|
| [共享架构与 V1 详细设计](./detailed_design.md) | Adapter-neutral Definition/Capability/Compiler/UI，以及 IB V1 数据面和完整产品闭环 | 是 |
| [SCREENER_ONE_SHOT Deployment](./screener-one-shot-deployment-design.md) | 延迟绑定 Screener Symbol、自动启动并在一次完整开平仓后停止的特殊 Deployment | 否，仅设计 |
| [V2 Alpaca 设计](./v2_design.md) | Alpaca Basic 免费计划语义、REST 配额、IEX 限制和付费计划扩展边界 | 否，仅设计 |
| [V1 开发计划](./development_plan.md) | V1 跨仓库任务、测试、验收、发布与回滚 | 是；不包含 V2 任务 |

## 阶段验证

- [Phase 7 — Gateway、会员与管理员权限](./phase-7-gateway-admin-validation.md)
- [Phase 8 — Desktop/Mobile Frontend](./phase-8-frontend-validation.md)
- [Phase 9 — Private 发布与 Public 排除](./phase-9-private-release-validation.md)

## 冻结的跨版本决策

1. `screeners` 是本地 Runtime 的独立服务，注册名为 `screeners`，建议端口 `8116`；不是 Cloud Studio 服务，也不是 Strategy 类型。
2. 所有版本只使用一套 Logical Screener Definition、一套四步 Wizard、一套 Preview/Results/Logs UI 和一套 normalized runtime event。前端禁止按 Adapter 选择不同页面。
3. 不同 Adapter 的 Discovery、Field、Feed、覆盖范围、执行模式和限额不假装相同。Backend 通过 Capability Profile、Catalog、parameter schema 和 semantic notices 驱动统一页面，并在每一步明确提示当前 Adapter 的真实范围。
4. 一个 Screener 创建时绑定一个 Adapter；`adapterBinding` 创建后不可修改。单个 Screener 不得混用多个 Adapter，不提供 Adapter 转换、自动映射、跨 Adapter 复制或推荐替换功能。需要另一个 Adapter 时必须新建 Screener。
5. Logical Definition 与 Physical Execution Plan 分离。相同逻辑 Stage 可由 IB subscription、未来 Alpaca REST/WebSocket 或其他机制执行，但统一输出 Task/Input/Output/Status/Error。
6. V1 仅实现 IB。Alpaca、Sim、ProjectX、CCXT 在 V1 不能运行 Screener，但 V1 前端和 contract 必须已经是 Adapter-neutral；不能出现 `IBScreenerForm` 或 IB 专用 Wizard schema。
7. V2 设计支持 Alpaca Basic：实时字段为 IEX 语义、WebSocket 和 REST 受免费计划限制、Discovery 使用有限 Screener REST 能力；它不是 IB Small Cap HOD 的免费等价替代品。付费计划通过同一 Alpaca Capability Profile 解锁，不增加第二套页面。
8. 每个 Screener 只设置一个 `Primary Scan Code`。IB 原生 Scanner Field 条件作为 `filter_options` 与该 Scan Code 在一次 scanner request 中提交；自定义字段条件在返回候选后由 Screeners 后端继续执行本地 AND 筛选。大型目录统一使用输入至少 3 个字符后搜索的 Combobox。
9. 自定义 Field 复用 Workflow Feature/Formula Engine；每个依赖必须由当前 Screener 的唯一 Adapter 提供，不允许另一个 Adapter 补字段。
10. 创建向导中每个已有可执行条件的筛选 Stage 都可无保存 Preview，并保存输入、输出、逐 Symbol 判断和错误 Trace；业务 Trace 与服务日志保留 7 天。详情 Actions 不属于 Preview。
11. 筛选结果是 Symbol/Event，不是交易 Signal。Deployment 仍经过 Strategy SPEC、幂等、Paper-only 和风险门禁。
12. 自动交易采用与普通 Deployment 平级的 `SCREENER_ONE_SHOT` 类型：创建时绑定 Screener、延迟领取一个 Symbol，完成一次开仓和平仓后自动停止；不修改运行中的普通 Deployment Symbol，也不创建父级 Deployment。详细设计见 [SCREENER_ONE_SHOT Deployment](./screener-one-shot-deployment-design.md)。
13. 首页在 Strategies 面板下增加统一 Screeners 面板，每个 Screener 独占一行；移动端显示精简摘要。云会员持有有效 Runtime 授权、Screeners service 和筛选器权益时可见；未获授权时隐藏。服务安装与启用仍由本地部署配置决定。
14. `screeners` 不导入 vendor SDK 或 Adapter 实现；所有 broker/data 调用只能经 Broker Runner REST/Redis contract。
15. V1 IB Adapter 新增长期 Scanner stream、完整 snapshot、严格参数映射、错误归一化和能力明细；IB Scan Code/Native Field 每日同源原子更新。

## V1 预置

`Small Cap - High of Day Momentum` 作为可编辑 preset 提供，默认业务意图如下：

```text
IB Primary Scan Code: TOP_PERC_GAIN
  + native filter_options in the same request
      price >= 2 USD
      price <= 20 USD
      float shares <= 20M
  -> IB ranked candidates
  -> backend custom/local conditions
      change >= 10%
  -> relative volume >= 5
  -> has recent news = true
  -> watch set
  -> new High of Day event
  -> browser / optional Telegram notification
  -> manual fixed-Symbol deployment or SCREENER_ONE_SHOT deployment
```

所有数值均为可编辑参数；IB Catalog 中不存在或当前权限不可用的精确字段必须在 Preflight/Preview 阶段明确阻断，不能用近似字段静默替代。

## 会员授权

Cloud 套餐可授予 `local_trading.screeners.enabled` 与 `screeners` service。
本地 Gateway 的页面投影、REST 与 WebSocket 统一校验有效的云端 Runtime lease、
service grant 和筛选器权益，不再要求平台管理员身份。撤销或过期授权不能复用
本地角色绕过访问检查。

Gateway 与 Screeners 服务均支持 `SCREENERS_ENABLED=true` 作为部署开关；
旧的 `SCREENERS_ADMIN_PREVIEW_ENABLED` 配置名仍可读取。开启服务不直接授予
会员权益，服务端口继续要求 Gateway shared secret。
