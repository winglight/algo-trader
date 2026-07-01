> **一个 Broker-agnostic Runner 核心 + 多个能力可协商的 Broker Adapter。**

详细设计与真实开发进度见：[broker_adapter_detailed_design.md](broker_adapter_detailed_design.md)。

运行与配置说明见：[broker_runner_service.md](broker_runner_service.md)。

Adapter 开发说明见：[broker_adapter_development.md](broker_adapter_development.md)。

也就是说，Runner 只有一套，Simulator、IBKR Paper/live、Alpaca Paper/live 等都是不同 Adapter。

QuantConnect LEAN 已经验证了这种架构的可行性：它通过统一的 brokerage interface 抽象连接、账户、持仓、现金、下单、改单和撤单，再为 IBKR 等券商提供独立插件。([GitHub][1])

## 可行性判断

| 目标                    | 可行性 | 判断             |
| --------------------- | --: | -------------- |
| 把现有 IB 代码封装成 Adapter  |  很高 | 现在就应做          |
| 增加自有模拟 Adapter        |  很高 | 不需要另写 Runner   |
| 支持 2–3 家 Paper Broker |   高 | 限定资产和订单类型即可    |
| 公开第三方 Adapter SDK     |  中等 | 安全和兼容问题较多，后期再做 |
| 所有券商、所有资产、所有订单完全通用    |  很低 | 不应作为目标         |

---

# 推荐架构

```text
               Strategy Artifact
                       │
                       ▼
                Strategy Engine
                       │
                 Order Intent
                       ▼
              Pre-trade Risk Layer
                       │
                       ▼
               Internal OMS
        订单状态、幂等、恢复、审计
                       │
                       ▼
             ExecutionAdapter Port
          ┌────────────┼─────────────┐
          ▼            ▼             ▼
 SimBrokerAdapter  IBKRPaperAdapter  AlpacaPaperAdapter
```

市场数据最好单独抽象：

```text
MarketDataPort
    ├── HistoricalDataAdapter
    ├── ReplayDataAdapter
    ├── IBKRMarketDataAdapter
    └── ExternalDataProviderAdapter
```

不要把行情和交易执行强行塞进同一个 `BrokerAdapter`。用户以后可能：

* 用数据商 A 的数据；
* 用自有历史数据回测；
* 用 IBKR Paper 执行；
* 用内置 Simulator 模拟。

行情与执行解耦，会让 Studio、回测和 Runner 的架构清晰很多。

---

# Simulator 并不是第二个 Runner

你不需要开发：

```text
IB Runner
Paper Runner
Alpaca Runner
OANDA Runner
```

而是：

```text
Universal Runner
    + SimBrokerAdapter
    + IBKRPaperAdapter
    + OtherPaperAdapter
```

`SimBrokerAdapter` 只是统一接口的一种实现：

```python
class SimBrokerAdapter(BrokerAdapter):
    async def submit_order(self, order):
        # 使用当前行情、成交模型、滑点和手续费进行模拟
        ...

class IBKRPaperAdapter(BrokerAdapter):
    async def submit_order(self, order):
        # 转换为 IBKR Contract 和 Order
        ...
```

这样同一个策略引擎、风控、OMS、日志和 UI 都不用复制。

自有 Simulator 仍然非常有价值，因为券商 Paper 环境未必可重复，也未必能模拟市场冲击、订单排队、延迟滑点、监管费用等行为。Alpaca 官方也明确说明其 Paper 与真实交易存在这些差异，不同平台的成交价格、流动性假设和数据源也可能不同。([Alpaca US][2])

所以：

* 自有 Simulator 用于可重复研究、历史回放和故障测试；
* Broker Paper Adapter 用于测试真实 API、连接、拒单、账户和订单生命周期。

两者不是重复功能。

---

# “通用”最难的地方不是下单 API

表面上每家券商都有：

```text
place_order
cancel_order
get_positions
get_balance
```

真正困难的是它们的语义不同。

例如：

* IBKR 的很多订单校验发生在 TWS 或后端，发送请求成功不代表订单最终被接受。([IBKR Campus US][3])
* Alpaca 通过 WebSocket 推送账户、成交和订单更新，并为 Paper 和 Live 使用不同的连接地址。([Alpaca US][4])
* OANDA 建议先获取完整账户快照，再根据 Transaction ID 增量更新订单、交易、仓位和账户状态。([OANDA开发者][5])
* OANDA 的 Practice 和 Live 使用不同 REST、Streaming 地址，并有独立的连接及限速规则。([OANDA开发者][6])

因此不能只定义一个简单的：

```python
place_order(symbol, side, quantity, type, price)
```

生产级 Adapter 至少需要处理以下内容。

## 1. Instrument 标识

不能只用 `AAPL` 作为内部标识。

建议：

```python
InstrumentKey(
    asset_class="equity",
    symbol="AAPL",
    venue="NASDAQ",
    currency="USD",
    expiry=None,
    strike=None,
    option_right=None,
    multiplier=None,
)
```

Adapter 再将其解析为：

* IBKR Contract/conid；
* Alpaca symbol；
* OANDA instrument；
* Simulator 内部 instrument ID。

期权、期货和外汇尤其不能只靠 ticker。

## 2. 统一订单生命周期

内部状态不要直接采用某个券商的状态名称。

建议定义：

```text
CREATED
SUBMITTING
ACKNOWLEDGED
WORKING
PARTIALLY_FILLED
FILLED
CANCEL_PENDING
CANCELLED
REJECTED
EXPIRED
UNKNOWN
```

同时保留：

```text
normalized_status
broker_native_status
broker_raw_payload
broker_order_id
client_order_id
```

`UNKNOWN` 很重要：网络中断后，不能因为不知道订单状态就假设订单失败并重新发送。

## 3. 幂等和恢复

内部必须为每个订单生成稳定的：

```text
client_order_id
command_id
strategy_run_id
```

Runner 重启后执行：

```text
读取本地未完成订单
        ↓
向 Broker 请求当前状态
        ↓
对比订单、成交和持仓
        ↓
恢复内部 OMS 状态
```

不要依赖内存中的订单状态。

## 4. Adapter 能力协商

这是通用架构最关键的设计。

每个 Adapter 应报告：

```python
BrokerCapabilities(
    environments={"SIMULATED", "PAPER"},
    asset_classes={"EQUITY"},
    order_types={"MARKET", "LIMIT", "STOP"},
    time_in_force={"DAY", "GTC"},
    supports_fractional=False,
    supports_shorting=True,
    supports_replace=True,
    supports_partial_fills=True,
    supports_bracket_orders=False,
    supports_extended_hours=False,
    position_mode="NET",
)
```

Studio 导出的策略制品也声明要求：

```python
StrategyRequirements(
    asset_classes={"EQUITY"},
    order_types={"MARKET", "LIMIT"},
    requires_fractional=False,
    requires_shorting=False,
)
```

部署前执行：

```text
StrategyRequirements ⊆ BrokerCapabilities
```

不满足就拒绝运行，并告诉用户具体原因。

不要试图把所有高级能力硬映射成相同功能。

---

# 采用“公共核心 + 可选扩展”

订单模型可以分为两层。

## 第一层：可移植核心

首版只支持：

* Market。
* Limit。
* Stop。
* Buy/Sell。
* 数量。
* DAY/GTC。
* Cancel。
* Replace。
* 部分成交。
* 基础股票持仓。

这套策略可以跨 Adapter 运行。

## 第二层：券商或资产专属扩展

例如：

* 组合订单。
* 期权执行。
* OCO。
* Bracket。
* 特殊路由。
* Algo Order。
* 特殊触发规则。
* FX hedging/netting 行为。

可以允许：

```python
BrokerSpecificOptions(
    adapter="ibkr",
    parameters={...}
)
```

但一旦使用，就明确标记该策略：

```text
portable = false
required_adapter = "ibkr"
```

这样不会为了所谓通用性丢掉 IBKR 的高级能力。

---

# 建议的 Adapter 接口

不要一开始做得太庞大。最小生产接口可以是：

```python
class ExecutionAdapter(Protocol):
    async def connect(self, config) -> ConnectionInfo: ...
    async def disconnect(self) -> None: ...
    async def health(self) -> HealthStatus: ...

    async def capabilities(self) -> BrokerCapabilities: ...
    async def environment(self) -> ExecutionEnvironment: ...

    async def account_snapshot(self) -> AccountSnapshot: ...
    async def open_orders(self) -> list[BrokerOrder]: ...
    async def positions(self) -> list[Position]: ...

    async def submit(self, command: SubmitOrder) -> BrokerOrderRef: ...
    async def cancel(self, command: CancelOrder) -> None: ...
    async def replace(self, command: ReplaceOrder) -> None: ...

    def events(self) -> AsyncIterator[BrokerEvent]: ...
    async def reconcile(self) -> ReconciliationResult: ...
```

另外定义：

```python
class InstrumentResolver(Protocol):
    async def resolve(self, instrument: InstrumentKey) -> BrokerInstrument: ...
```

以及：

```python
class MarketDataAdapter(Protocol):
    async def subscribe_quotes(self, instruments): ...
    async def subscribe_trades(self, instruments): ...
    async def historical_bars(self, request): ...
```

---

# Adapter 不应负责什么

Adapter 应该只做：

* 认证与连接。
* 数据格式转换。
* 请求发送。
* 原生事件接收。
* Broker 错误标准化。
* 能力报告。

以下应放在公共核心中：

* 策略执行。
* 风控。
* 订单幂等。
* 订单状态机。
* 重试决策。
* 持仓目标。
* 日志与审计。
* Credits。
* UI。
* 策略版本管理。

否则每增加一家 Broker，都会复制一套风险和订单逻辑。

---

# 与“纯研究 SaaS”定位的关系

从架构上，通用 Adapter 是好事；从产品定位上，它是双刃剑。

## 只发布这些 Adapter

```text
SimBrokerAdapter
IBKRPaperAdapter
AlpacaPaperAdapter
OANDAPracticeAdapter
```

可以继续形成：

> 策略研究、模拟与 Broker Sandbox/Paper 验证环境。

## 一旦发布 Live Adapter

```text
IBKRLiveAdapter
AlpacaLiveAdapter
OANDALiveAdapter
```

产品就更明显地成为多券商交易执行基础设施。即使本地客户端免费，也会增加支付审核、许可、支持和客户交易风险问题。

因此建议：

* 内部接口可以为 Live 留出设计空间；
* 官方构建只允许 `SIMULATED` 和 `PAPER`；
* 不公开通用 Adapter SDK；
* 不加载未签名第三方 Adapter；
* 不宣传“连接任意 Broker”；
* 初期宣传“支持多个模拟与 Paper 环境”。

因为公开 SDK 允许用户自己写 Live Adapter，可能会削弱你现在试图建立的 Paper-only 产品边界。

---

# 最合理的第一版范围

建议第一版只做：

### 公共核心

* 一个 Runner。
* 一个 OMS。
* 一个风控层。
* 一套策略 Artifact。
* 一套日志和恢复机制。
* 一套 Adapter contract。

### Adapter

1. `SimBrokerAdapter`
2. 将现有代码重构为 `IBKRPaperAdapter`
3. 再增加一个 API-first Paper Adapter

选择第三个 Adapter 时：

* 面向英文、美国股票用户：优先考虑 Alpaca Paper。Alpaca 提供独立 Paper 环境，并且整体 API 和事件流比较适合作为第二个实现。([Alpaca US][2])
* 面向外汇用户：考虑 OANDA Practice，其 Practice 和生产环境有明确分离的 API 地址。([OANDA开发者][6])

暂时不要支持：

* 期权组合。
* 期货展期。
* 多腿订单。
* 融资和复杂保证金模型。
* 券商原生算法单。
* 任意第三方插件。
* Live 环境。

先限定一个资产类别。

---

# Adapter 一致性测试

每个 Adapter 必须通过同一组测试：

```text
连接与断开
连接失败
重新连接
账户快照
下单确认
订单拒绝
部分成交
完整成交
撤单
改单
重复下单命令
重复 Broker 事件
乱序事件
网络中断后恢复
Runner 重启后恢复
持仓不一致
未支持订单类型
错误 Paper/Live 环境
限速
认证过期
```

同一测试同时对：

```text
SimBrokerAdapter
IBKRPaperAdapter
AlpacaPaperAdapter
```

执行。

`SimBrokerAdapter` 因此也会成为 Adapter contract 的参考实现和自动化测试工具，而不仅是给客户使用的模拟器。

---

# 最终建议

**应该做通用 Broker Adapter 架构，但暂时不要做“通用 Broker 平台”。**

具体行动顺序是：

1. 先定义内部订单、持仓、账户、事件和能力模型。
2. 把现有 IB 代码包进 `IBKRPaperAdapter`，确保行为完全不变。
3. 实现 `SimBrokerAdapter`，而不是开发第二套 Runner。
4. 建立统一 Adapter 测试套件。
5. 再实现一家较简单的 Paper Broker。
6. 两个外部 Adapter 稳定后，才冻结 Adapter API。
7. 官方版本只接受签名的 Paper/Simulation Adapter。

这样既不会为了“通用”重写整个系统，也能逐步把产品从“IB 专用工具”升级成：

> **Broker-agnostic 策略研究与 Paper Execution Runtime。**
