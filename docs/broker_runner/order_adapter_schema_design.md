# Orders Adapter 字段通用化设计

> 状态：`INCORPORATED_IN_PHASE_1_PLAN`  
> 分支：`alpaca_adapter`  
> 决策：不兼容旧字段、不迁移历史订单数据、不提供 legacy alias 或双写  
> 适用范围：`orders` 表、订单 DTO/model/repository/service/API/events/tests，以及本地与 Public 初始化 SQL
> 最终实施门禁：[phase-1-orders-sdk-implementation-plan.md](phase-1-orders-sdk-implementation-plan.md)；本文不单独授权开发

## 1. 目标

删除 Orders 领域中把 IBKR 当作唯一 broker 的持久化假设，使 Sim、IBKR Paper、Alpaca Paper 和后续 adapter 使用同一组稳定字段；不同 adapter 的非通用属性放入受版本和大小约束的弹性 JSON。

本次采用硬切换：

- 不读取或写入旧 `ib_*` 字段。
- 不保留旧 API JSON key、Python property 或数据库 view。
- 不回填、不识别、不转换历史订单。
- 部署前清空订单历史和关联数据，然后应用新 schema。
- 所有调用方、测试和初始化 SQL 在同一阶段完成切换，不能长期处于半兼容状态。

## 2. 当前字段审计

`orders` 表只有三个 IB 专属持久化字段：

| 旧字段 | 当前用途 | 当前约束/风险 |
| --- | --- | --- |
| `ib_order_id` | broker-native order ID；下单确认、取消、同步和成交匹配 | 全局唯一，无法区分 adapter；代码部分仍假设整数 |
| `ib_perm_id` | IB permanent ID；冲突释放和成交优先匹配 | IB 特有，但属于高频查询标识，不能简单埋入不可索引 JSON |
| `ib_open_close` | IB native `O/C` 标志；显示和 attribution 辅助 | 与通用 `position_effect` 重叠，不应成为跨 broker 核心字段 |

相关命名已扩散到：

- `OrderRecord`、submission/update DTO。
- repository identifier lookup、unique conflict handling、schema ensure。
- Orders service reconcile、fill reassignment、日志、审计和 rejection notification。
- 主 API cancel/modify payload。
- `TradeUpdate.ib_order_id`。
- 大量 Orders 单元测试和 fixture。

IB Gateway host/client ID/restart 等配置仍是合法的 IB adapter 专属配置，不属于本次“订单表字段通用化”范围；只有与订单持久化字段直接绑定的 `ib_*` 命名需要同步移除。

## 3. 新数据模型

### 3.1 核心列

```sql
adapter_id VARCHAR(64) NOT NULL,
adapter_order_id VARCHAR(191) NULL,
adapter_order_ref VARCHAR(191) NULL,
adapter_metadata JSON NOT NULL,
```

字段语义：

| 新字段 | 语义 | 示例 |
| --- | --- | --- |
| `adapter_id` | 创建/执行该订单的已配置 adapter profile ID；不可在订单生命周期内改变 | `sim`、`ibkr_paper`、`alpaca_paper` |
| `adapter_order_id` | adapter 返回的主订单标识，按不透明字符串处理 | IB `5837`、Alpaca UUID |
| `adapter_order_ref` | adapter 可选的第二稳定标识，用于 reconcile/去重 | IB `permId`；Alpaca 通常为空 |
| `adapter_metadata` | 不参与通用关键查询的 adapter-native 扩展信息 | IB `openClose/conId`、Alpaca request ID |

内部 `orders.id BIGINT` 继续作为数据库主键，与 `adapter_order_id` 严格区分。

### 3.2 索引与唯一性

```sql
CONSTRAINT uq_orders_adapter_order
    UNIQUE KEY (adapter_id, adapter_order_id),
CONSTRAINT uq_orders_adapter_ref
    UNIQUE KEY (adapter_id, adapter_order_ref),
INDEX idx_orders_adapter_created
    (adapter_id, created_at, id)
```

不能继续对 `adapter_order_id` 做跨 adapter 全局唯一。IB、Sim 或未来 broker 都可能产生相同的数字文本。

`adapter_order_ref` 保留为单独索引列，而不是只放 JSON，因为 IB reconcile、成交归属和冲突处理需要高频精确查询。没有第二标识的 adapter 写 `NULL`。

### 3.3 `adapter_metadata` 结构

```json
{
  "schemaVersion": 1,
  "native": {
    "openClose": "O",
    "contractId": "123456"
  },
  "diagnostics": {
    "requestId": "broker-request-id"
  }
}
```

规则：

- 顶层只允许 `schemaVersion`、`native`、`diagnostics`、`extensions`。
- `schemaVersion` 必须为正整数；各 adapter package 自己维护其 `native` schema。
- 后端序列化后最大 64 KiB，超过直接拒绝。
- 禁止保存 API key、secret、authorization header、session token、完整账户凭据。
- `native` 只保存订单重放/诊断需要的信息，不能复制无限制的原始 broker response。
- 核心业务不得通过 `adapter_metadata.native.*` 决定通用风控、排序、分页或订单状态；需要通用查询/决策的值必须提升为标准字段。
- API 返回经过 allowlist 投影的 metadata；内部诊断字段默认不暴露给普通前端。

### 3.4 旧字段映射（仅用于开发语义，不用于数据迁移）

| 旧字段 | 新位置 |
| --- | --- |
| `ib_order_id` | `adapter_order_id` |
| `ib_perm_id` | `adapter_order_ref` |
| `ib_open_close` | 通用含义写 `position_effect`；IB 原生值可写 `adapter_metadata.native.openClose` |

不会编写 SQL 把旧数据复制到新列。

## 4. 应用层命名硬切换

必须同步重命名：

```text
TradeUpdate.ib_order_id       -> adapter_order_id
OrderRecord.ib_order_id       -> adapter_order_id
OrderRecord.ib_perm_id        -> adapter_order_ref
OrderRecord.ib_open_close     -> 移除
get_by_ib_order_id()          -> get_by_adapter_order_id(adapter_id, value)
get_by_ib_perm_id()           -> get_by_adapter_order_ref(adapter_id, value)
orders.ib_rejected            -> orders.adapter_rejected
IBOpenClose                   -> PositionEffect + allowlisted adapter metadata
```

以下标识保持原样，因为它们不是 IB 专属：

- `orders.id`：内部数据库主键。
- `command_id`：主程序命令幂等标识。
- `client_order_id`：跨 adapter 的客户端订单标识。
- `parent_order_id`：当前为字符串关联语义，另行设计时再处理。
- `exec_id`：`order_fills` 的 broker execution ID；其唯一性需要增加 adapter scope，见下一节。

所有日志、metrics extra、API schema、错误消息和测试名称都使用 `adapter_*` 或 `broker_*` 通用术语。IB adapter 内部与 IB SDK 对接的变量可以保留 `perm_id/open_close`，但离开 adapter 边界前必须映射。

## 5. 关联表同步调整

`order_fills.exec_id` 当前是全局唯一。不同 adapter 可能产生相同 execution ID，因此同步增加：

```sql
adapter_id VARCHAR(64) NOT NULL,
adapter_execution_id VARCHAR(191) NOT NULL,
adapter_metadata JSON NOT NULL,
UNIQUE KEY uq_order_fills_adapter_exec
    (adapter_id, adapter_execution_id)
```

删除旧 `exec_id`，应用层统一使用 `adapter_execution_id`。`order_fills.order_id` 仍关联内部 `orders.id`。

如果只改 orders 而保留全局 `exec_id`，多 adapter 成交去重仍会互相污染，因此这项属于必要的同阶段修改，不是额外资产扩展。

其他关联：

- `order_fills` 对 orders 是 `ON DELETE CASCADE`。
- `news_trade_execution.order_id` 是 `ON DELETE SET NULL`。
- `position_groups.entry_order_id/exit_order_id`、`spec_runtime_events.order_id` 当前没有数据库 FK，但清理历史时必须置空或清理对应 runtime 数据，不能留下指向不存在订单的业务引用。

## 6. 不迁移历史数据的部署策略

不提供旧数据兼容，并不意味着直接在有历史数据的库上执行 `CREATE TABLE IF NOT EXISTS`。需要显式破坏性 reset：

1. 通过主程序停止所有策略，确认无挂单、无持仓。
2. 通过 `SERVICE_WATCHDOG_URL` 停止/隔离 Orders、Account、Risk、Strategy 数据写入；业务服务不得直接使用 Docker CLI。
3. 执行专用维护命令，例如：

   ```text
   scripts/maintenance/reset_order_adapter_schema.py --confirm-delete-order-history
   ```

4. 工具在停止写入后的受控 DDL 状态机中（MariaDB DDL 会隐式提交，不能承诺单事务回滚）：
   - 清空 `order_fills`。
   - 将 `news_trade_execution.order_id` 置空。
   - 清理或置空 `position_groups`、`spec_runtime_events` 中的订单引用。
   - 清空 `orders`。
   - 删除旧 unique indexes 和三个 `ib_*` columns。
   - 增加新 columns/indexes，并同步 `order_fills` schema。
5. 更新且校验 `data/algo_trader.sql` 和 Public 安装使用的 `public/algo_trader.sql`。
6. 通过 watchdog 恢复服务，执行 schema/readiness 检查。

维护命令必须要求完整的显式确认参数；不得在普通应用 startup 中自动删除历史数据。失败时停止启动并要求人工处理，不使用旧列 fallback。

由于用户明确不需要历史数据，本方案不提供 row-level backfill、旧新双写、legacy view 或 rollback data conversion。若需要回退代码，只能恢复旧 schema 后从备份整体恢复，不能依赖本阶段生成的兼容数据。

## 7. 初始化 SQL

全新安装的 `orders` 片段应直接使用新字段：

```sql
CREATE TABLE IF NOT EXISTS orders (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    command_id VARCHAR(191) NULL,
    client_order_id VARCHAR(191) NULL,
    adapter_id VARCHAR(64) NOT NULL,
    adapter_order_id VARCHAR(191) NULL,
    adapter_order_ref VARCHAR(191) NULL,
    adapter_metadata JSON NOT NULL,
    -- existing generic order columns...
    CONSTRAINT uq_orders_adapter_order
        UNIQUE KEY (adapter_id, adapter_order_id),
    CONSTRAINT uq_orders_adapter_ref
        UNIQUE KEY (adapter_id, adapter_order_ref)
);
```

MariaDB 版本对 JSON default 的行为可能不同，因此不依赖数据库 `DEFAULT JSON_OBJECT()`；repository 每次 insert 必须显式提供至少 `{"schemaVersion":1,"native":{}}`。

## 8. Adapter SDK 对应变化

通用事件和结果必须携带 adapter identity：

```python
@dataclass(slots=True)
class OrderResult:
    adapter_id: str
    adapter_order_id: str
    adapter_order_ref: str | None
    adapter_metadata: Mapping[str, object]
    # status/fill/contract fields...

@dataclass(slots=True)
class TradeUpdate:
    adapter_id: str
    adapter_order_id: str | None
    adapter_order_ref: str | None
    adapter_execution_id: str | None
    adapter_metadata: Mapping[str, object] | None
    # normalized status/fill fields...
```

Runner 必须拒绝事件中的 `adapter_id` 与 active manifest 不一致。Orders service 以 `(adapter_id, adapter_order_id)`、其次 `(adapter_id, adapter_order_ref)`、最后 `client_order_id` 做匹配，不能跨 adapter 猜测。

## 9. API 与前端

Orders API 硬切换为：

- `adapterId`
- `adapterOrderId`
- `adapterOrderRef`
- `adapterMetadata`（安全投影）

取消/修改请求接受内部 `id`、`clientOrderId` 或 `adapterId + adapterOrderId`。只提供 adapter order ID 而没有 adapter ID 的请求直接校验失败。

普通前端不负责解析 `native`。展示 adapter label、通用状态和通用标识；需要 adapter-specific 诊断时由后端生成安全摘要。

## 10. 实施范围

预计涉及：

```text
data/algo_trader.sql
public/algo_trader.sql
packages/ati-shared-sdk/src/ati_shared_sdk/common/trade_update.py
packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/dto.py
packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/client.py
src/orders/models.py
src/orders/repository.py
src/orders/service.py
src/orders/routes/orders.py
src/server/orders.py
src/server/routes/orders.py
src/broker_adapters/sim/*
src/broker_adapters/ibkr_paper/*
scripts/maintenance/reset_order_adapter_schema.py
tests/orders/*
tests/broker_runner/*
相关前端 Orders types/views
docs/specification.md
```

实际阶段方案必须再次用 `rg` 生成完整文件列表，不得遗漏旧 API/日志/事件里的 `ib_order_id/ib_perm_id/ib_open_close`。

## 11. 验证要求

- Schema test 确认 orders/order_fills 不存在任何 `ib_*` column/index。
- `rg` 确认 Orders 领域和共享 broker DTO 不再暴露三种旧名称；IB adapter 内部 SDK mapping 除外。
- Sim 数字订单号和 Alpaca UUID 都能 create/query/cancel/reconcile。
- 两个 adapter 都产生 `adapter_metadata.schemaVersion=1`。
- 相同 `adapter_order_id` 在不同 adapter 下可共存；同 adapter 下被 unique constraint 拒绝。
- `adapter_order_ref` 的冲突释放/成交匹配测试保持现有 IB 安全语义。
- `adapter_metadata` 大小、schema 和 secret-key denylist 测试。
- reset 工具没有确认参数时拒绝执行，并能在隔离测试库完整重建 schema。
- Account/Orders/Market Data/Broker Runner 回归全部通过。

## 12. 人工审核决策

需要确认：

1. 接受删除全部历史订单及关联成交数据。
2. 接受旧字段、旧 API key 和旧 Python property 立即失效。
3. 接受同步将 `order_fills.exec_id` 通用化，否则多 adapter 去重仍不完整。
4. 接受 `adapter_id` 是订单生命周期不可变、参与唯一约束的 adapter profile ID。
5. 接受 `ib_open_close` 不设一对一核心列，通用语义使用 `position_effect`，原生值进入 metadata。
6. 接受破坏性 reset 只能由显式维护命令执行，应用启动不得自动清库。
