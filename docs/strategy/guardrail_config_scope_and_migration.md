# Guardrail 配置分层与迁移清单

## 1. 目标与原则

- 全局策略行为（跨资产、跨策略统一生效）应放在页面“配置弹窗”维护。
- 资产应用（Exit Engine 资产规则）只维护单资产退出逻辑，不承担全局策略入场控制。
- `.env` 仅保留运行环境相关配置（连接、端口、服务发现、频道、部署差异），不应长期承载策略业务参数。

---

## 2. 当前分层（已调整）

### 2.1 全局（配置弹窗）

- 入口：`/strategies/guardrails/config`（经网关代理）。
- 前端位置：`ConfigurationModal` 的“开仓 Guardrail（系统级）”分组。
- 持久化：Redis `strategy:guardrails:config`。
- 应用范围：`StrategyGuardrails`（支持 DOM/Candle 双开关）。

对应文件：
- `/Users/chenyu/work/opensource/algo-trader/frontend/src/components/modals/ConfigurationModal.tsx`
- `/Users/chenyu/work/opensource/algo-trader/frontend/src/services/guardrailsApi.ts`
- `/Users/chenyu/work/opensource/algo-trader/src/server/routes/strategy.py`
- `/Users/chenyu/work/opensource/algo-trader/src/strategy/routes.py`
- `/Users/chenyu/work/opensource/algo-trader/src/strategy_service/application.py`

### 2.2 资产级（资产应用弹窗）

- 入口：`/risk/exit-engine/settings`（资产规则）。
- 前端位置：Exit Engine 资产应用弹窗“反向信号退出（资产级）”分组。
- 应用范围：单资产退出控制（strategy signal exit + reverse signal 参数）。
- DOM/Candle 分策略总开关不再放在全局配置；资产侧保留“反向信号可触发退出”与反向参数。

对应文件：
- `/Users/chenyu/work/opensource/algo-trader/frontend/src/pages/ExitEnginePage.tsx`
- `/Users/chenyu/work/opensource/algo-trader/src/risk_service/routes/exit_engine.py`
- `/Users/chenyu/work/opensource/algo-trader/src/risk_service/service.py`

---

## 3. 你关心的三个结论

## 3.1 之前设计的 guardrail 与当前代码是否一致？

- 不完全一致。
- 已一致部分：全局开仓 guardrail 配置迁到配置弹窗，资产反向退出回归资产应用。
- 当前边界：
  - 全局 Guardrail 开关已拆分为 DOM/Candle 两个开关。
  - `adaptive/progress/partial_tp` 参数仍存在，但受 `manage_position_exits=False` 限制，不会触发自动退出单。

## 3.2 设置弹窗与 env 配置是否一致？

- 对你列出的 `STRATEGY_DOM_GUARDRAILS_*`，字段已映射到配置弹窗并持久化至 Redis。
- 命名差异仅 1 项：
  - env: `STRATEGY_DOM_GUARDRAILS_BLOCK_ON_DQ_RED`
  - API/UI: `dom_guardrails_block_on_dq_red`
  - 运行时内部字段：`block_on_data_quality_red`
- 目前行为是“Redis 配置生效；`STRATEGY_DOM_GUARDRAILS_*` 已不再从 env 读取”。

## 3.3 为什么你会看到盘前也持续成交？

- 代码上只要出现以下任一条件，就不会拦截盘前开仓：
  - `dom_guardrails_dom_enabled=false`（DOM）或 `dom_guardrails_candle_enabled=false`（Candle）
  - `dom_guardrails_entry_enabled=false`
  - 当前触发单被识别为退出单（退出单不会被入场窗口拦截）

---

## 4. 当前“有效/无效”配置清单

### 4.1 当前有效（全局）

- `STRATEGY_DOM_GUARDRAILS_*` 全套参数：
  - 作为默认值加载；
  - 被配置弹窗保存后可被 Redis 覆盖并热更新；
  - 服务重启后会从 Redis 恢复覆盖配置。

### 4.2 当前有效（资产级）

- Exit Engine 资产规则中的：
  - `strategy_signal_exit_enabled`
  - `reverse_signal_policy`
  - `reverse_signal_min_hold_seconds`
  - `reverse_signal_cooldown_seconds`
  - `reverse_signal_confirm_ticks`
  - `reverse_signal_max_triggers_per_window`
  - `reverse_signal_window_seconds`
  - `reverse_signal_min_favorable_pnl`

### 4.3 当前“可配但未真正生效”的 guardrail 子项

- `dom_guardrails_adaptive_*`
- `dom_guardrails_progress_*`
- `dom_guardrails_partial_tp_*`

原因：`StrategyGuardrailsConfig.manage_position_exits` 当前未开放配置且默认 `False`，因此不会自动生成 guardrail 退出单。

---

## 5. 按“env 仅保留运行环境”原则的迁移清单

## 5.1 第一批（已完成：迁移到配置弹窗并下线 env 读取）

- `STRATEGY_DOM_GUARDRAILS_ENABLED`
- `STRATEGY_DOM_GUARDRAILS_ENTRY_ENABLED`
- `STRATEGY_DOM_GUARDRAILS_ENTRY_TIMEZONE`
- `STRATEGY_DOM_GUARDRAILS_ENTRY_WINDOWS`
- `STRATEGY_DOM_GUARDRAILS_MIN_ENTRY_VOL_TICKS`
- `STRATEGY_DOM_GUARDRAILS_MAX_SPREAD_TICKS`
- `STRATEGY_DOM_GUARDRAILS_MIN_TOTAL_DEPTH`
- `STRATEGY_DOM_GUARDRAILS_MANUAL_ENABLED`
- `STRATEGY_DOM_GUARDRAILS_MANUAL_COOLDOWN_SECONDS`
- `STRATEGY_DOM_GUARDRAILS_POST_EXIT_COOLDOWN_SECONDS`
- `STRATEGY_DOM_GUARDRAILS_DATA_QUALITY_ENABLED`
- `STRATEGY_DOM_GUARDRAILS_BLOCK_ON_DQ_RED`
- `STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_ENABLED`
- `STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_K_SL`
- `STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MIN_SL_TICKS`
- `STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MAX_SL_TICKS`
- `STRATEGY_DOM_GUARDRAILS_ADAPTIVE_RR`
- `STRATEGY_DOM_GUARDRAILS_PROGRESS_ENABLED`
- `STRATEGY_DOM_GUARDRAILS_PROGRESS_MIN_HOLD_SECONDS`
- `STRATEGY_DOM_GUARDRAILS_PROGRESS_GRACE_SECONDS`
- `STRATEGY_DOM_GUARDRAILS_PROGRESS_MIN_TICKS`
- `STRATEGY_DOM_GUARDRAILS_PROGRESS_MAX_HOLD_SECONDS`
- `STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_ENABLED`
- `STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_LEVELS_R`
- `STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_FRACTIONS`
- `STRATEGY_DOM_GUARDRAILS_INTENT_ENABLED`

状态：
- `strategy_service/config.py` 已不再解析 `STRATEGY_DOM_GUARDRAILS_*`。
- `.env.example`、`config/strategy_service.env.example` 已移除上述变量示例。

## 5.2 第二批（已完成：迁移到 Exit Engine 资产级）

- `STRATEGY_EXIT_COOLDOWN_SECONDS`：已从策略侧下线（不再作为策略执行器拦截依据）。
- `STRATEGY_REVERSE_SIGNAL_MIN_HOLD_SECONDS`：已从策略侧下线，改由 Risk Service 按资产规则 `reverse_signal_min_hold_seconds` 生效。
- `RISK_EXIT_COOLDOWN_SECONDS`：已下线，改为资产规则 `exit_cooldown_seconds`。

## 5.3 应继续留在 env（运行环境）

- 服务地址、端口、服务发现、Redis/MariaDB、认证、频道、日志、超时、重试、容器注册等部署参数。

---

## 6. 与 Exit Engine 的协同建议（下一步）

- Guardrail（全局）负责“开仓前置拦截 + 全局策略行为”。
- Exit Engine（资产级）负责“单资产退出与止损止盈策略”。
- 为避免重复门槛，建议：
  - 全局只保留跨资产一致的硬约束（时段、DQ、流动性）；
  - 资产级只保留该资产差异化退出参数；
  - 对“反向信号 min_hold/cooldown”指定单一主责服务（建议 Risk Service），删除另一侧兜底参数。
