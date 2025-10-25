# `POST /market/subscription/start` 必填字段说明

`/market/subscription/start` 接口由 `SubscriptionRequest` 数据模型驱动。源代码显示，唯一声明为必填的字段是 `symbol`，其余字段均提供了默认值或可为空。模型定义节选如下：

```python
class SubscriptionRequest(BaseModel):
    symbol: str = Field(..., min_length=1)
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    enable_dom: bool = True
    enable_ticker: bool = True
    enable_bars: bool = True
    ...
```

因此，调用该接口时最低限度只需要提供 `symbol` 字段的有效值。例如：

```json
{
  "symbol": "MNQ"
}
```

如果未显式给出 `sec_type` 或其他开关字段，后端会在 `MarketDataSubscription` 配置中应用默认值：

- `sec_type` 会自动回退为 "STK" 并转换为大写。
- `enable_dom`、`enable_ticker`、`enable_bars` 默认为 `True`。
- 其他可选字段（诸如 `exchange`、`currency`、`dom_channel` 等）为空时不会影响请求的有效性。

根据业务需要，可以在必填字段基础上附加更多可选字段，但只要提供 `symbol` 就能启动订阅。

## 期货合约示例

对于期货合约，Interactive Brokers 要求在请求中附带额外的合约限定符。前端在构造
`POST /market/subscription/start` 请求时应将 `sec_type` 设置为 `FUT`，并在 `metadata`
字段中填充 IB 识别期货所需的关键信息，例如：

```json
{
  "symbol": "MNQ",
  "sec_type": "FUT",
  "exchange": "CME",
  "currency": "USD",
  "local_symbol": "MNQZ4",
  "metadata": {
    "lastTradeDateOrContractMonth": "202412",
    "contractMonth": "202412",
    "tradingClass": "MNQ",
    "localSymbol": "MNQZ4",
    "multiplier": 2
  }
}
```

其中 `lastTradeDateOrContractMonth`（或 `contractMonth`）用于标识具体到期合约，
`tradingClass`、`localSymbol`、`multiplier` 则帮助 IB 精确匹配合约配置。若缺少这些
字段，IB 会返回“Unknown contract”等错误，导致订阅无法获得实时或历史快照。
