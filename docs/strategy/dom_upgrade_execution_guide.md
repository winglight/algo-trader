# DOM 升级实施与验证手册（阶段一至阶段三）

本文档汇总 `docs/strategy/dom_upgrade.md` 的落地结果、注意事项、配置默认值、操作步骤与人工验证流程，便于研发与运维按统一流程执行。

## 1. 已落地范围

### 阶段一（MVP）
- Guardrails/FSM 门控（统一在 `StrategyRunner` 过滤）
- 入场门控：时段、波动、data_quality
- 手动干预检测：`OrdersEventBridge` 识别 manual fill
- 手动锁定与信号重置：`MANUAL_LOCKOUT` + `reset_signals`
- DOM data_quality 指标注入事件

### 阶段二
- 自适应 SL/TP（`vol_ticks -> sl/tp ticks`）
- 进展检查（`no_progress` / `max_hold_seconds`）
- 分批止盈（reduce-only partial TP）

### 阶段三（当前已提供最小可用能力）
- 意图层命令服务（`StrategyCommandService`）
- 新增命令路由：`POST /strategies/{id}/intent`
- 支持命令：`PAUSE_ENTRY`、`RESUME_ENTRY`、`LOCKOUT`、`SET_COOLDOWN`、`RESET`、`FLATTEN`
- 命令审计与发布：`strategy.intent`、`strategy.audit`
- 命令 RBAC：
  - Trader 角色可执行：`PAUSE_ENTRY`、`RESUME_ENTRY`
  - Admin 角色可执行：`FLATTEN`、`LOCKOUT`、`SET_COOLDOWN`、`RESET`
- Playback 支持 `intent`/`manual_intervention` 事件重放并输出 lifecycle 事件轨迹

## 2. 关键注意事项

1. `generate_strategy_env.py` 会读取本地 `.env` 作为覆盖源。  
说明：模板默认值不会覆盖你在 `.env` 里已显式设置的旧值。

2. Guardrails 开关默认已启用。  
说明：若需快速回滚，可将 `STRATEGY_DOM_GUARDRAILS_ENABLED=false` 并重启 strategy 服务。

3. `FLATTEN` 依赖 `order_executor` 可用与策略 `symbol/current_position` 可解析。  
说明：若仓位已平，命令会返回 `already_flat`（成功但不下单）。

4. `PAUSE_ENTRY`/`RESUME_ENTRY` 只控制新开仓，不阻塞退出单。

5. data_quality 为 RED 时默认阻止入场（可通过配置关闭）。

## 3. 默认配置（已更新）

以下配置已在默认值、`config/strategy_service.env.example`、`.env.example`、生成脚本中统一：

```env
STRATEGY_DOM_GUARDRAILS_ENABLED=true
STRATEGY_DOM_GUARDRAILS_ENTRY_ENABLED=true
STRATEGY_DOM_GUARDRAILS_ENTRY_TIMEZONE=America/New_York
STRATEGY_DOM_GUARDRAILS_ENTRY_WINDOWS=07:00-16:00
STRATEGY_DOM_GUARDRAILS_MIN_ENTRY_VOL_TICKS=0.8
STRATEGY_DOM_GUARDRAILS_MAX_SPREAD_TICKS=2.0
STRATEGY_DOM_GUARDRAILS_MIN_TOTAL_DEPTH=0
STRATEGY_DOM_GUARDRAILS_MANUAL_ENABLED=true
STRATEGY_DOM_GUARDRAILS_MANUAL_COOLDOWN_SECONDS=300
STRATEGY_DOM_GUARDRAILS_POST_EXIT_COOLDOWN_SECONDS=30
STRATEGY_DOM_GUARDRAILS_DATA_QUALITY_ENABLED=true
STRATEGY_DOM_GUARDRAILS_BLOCK_ON_DQ_RED=true
STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_ENABLED=true
STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_K_SL=2.0
STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MIN_SL_TICKS=4.0
STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MAX_SL_TICKS=40.0
STRATEGY_DOM_GUARDRAILS_ADAPTIVE_RR=2.0
STRATEGY_DOM_GUARDRAILS_PROGRESS_ENABLED=true
STRATEGY_DOM_GUARDRAILS_PROGRESS_GRACE_SECONDS=30
STRATEGY_DOM_GUARDRAILS_PROGRESS_MIN_TICKS=2
STRATEGY_DOM_GUARDRAILS_PROGRESS_MAX_HOLD_SECONDS=300
STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_ENABLED=true
STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_LEVELS_R=1.0,2.0
STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_FRACTIONS=0.5,0.5
STRATEGY_DOM_GUARDRAILS_INTENT_ENABLED=true
STRATEGY_INTENT_CHANNEL=strategy.intent
STRATEGY_AUDIT_CHANNEL=strategy.audit
STRATEGY_INTENT_TRADER_ROLES=trader,trader_admin,admin
STRATEGY_INTENT_ADMIN_ROLES=trader_admin,admin
```

## 4. 操作步骤（开发/部署）

1. 生成 strategy 配置文件：
```bash
eval "$(conda shell.zsh hook)" && conda activate py311
python scripts/env/generate_strategy_env.py --output config/strategy_service.env --overwrite
```

2. 检查关键 key：
```bash
rg "STRATEGY_DOM_GUARDRAILS_|STRATEGY_INTENT_CHANNEL|STRATEGY_AUDIT_CHANNEL" config/strategy_service.env
```

3. 重启 strategy 服务：
```bash
eval "$(conda shell.zsh hook)" && conda activate py311
./scripts/run/backend.sh restart strategy
```

4. 健康检查：
```bash
curl -sS http://127.0.0.1:8104/healthz
```

## 5. 自动化测试步骤

```bash
eval "$(conda shell.zsh hook)" && conda activate py311
pytest -q \
  tests/test_strategy_guardrails.py \
  tests/test_strategy_command_service.py \
  tests/dom/test_dom_health_gating.py \
  tests/test_strategy_realtime_push.py \
  tests/test_generate_root_env_migration.py \
  tests/test_strategy_resources_retry.py
```

## 6. 人工验证步骤

### 6.1 入场门控
1. 在低波动或非允许时段运行 DOM 策略。
2. 观察日志出现 `strategy.guardrail.block`，`reason_code` 包含 `outside_allowed_window` / `low_volatility` / `data_quality_red`。
3. 确认未提交新开仓单。

### 6.2 手动干预锁定
1. 在策略持仓期间，通过 UI/手工方式提交非策略来源成交（`order_source != STRATEGY`）。
2. 观察事件 `strategy.intent.manual_intervention_detected`。
3. 确认策略进入锁定期，短时间内信号不再触发新开仓。

### 6.3 自适应 SL/TP + 进展检查
1. 开仓后喂价让浮盈达到 TP 阈值：应触发 `dom_guardrails_exit_tp`。
2. 喂价让浮亏达到 SL 阈值：应触发 `dom_guardrails_exit_sl`。
3. 持仓后长时间无进展：应触发 `dom_guardrails_no_progress`。
4. 超过 `progress_max_hold_seconds`：应触发 `dom_guardrails_time_stop`。

### 6.4 分批止盈
1. 持仓浮盈达到 1R：应出现 reduce-only 部分止盈单（`close_position=false`）。
2. 达到 2R：应出现后续分批或最终平仓。

### 6.5 意图命令 API
前提：请求需要携带可用的 Bearer Token，且 token 内 roles 满足 RBAC 要求。

1. `PAUSE_ENTRY`：
```bash
curl -sS -X POST "http://127.0.0.1:8104/strategies/<id>/intent" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"intent":"PAUSE_ENTRY","actor":{"type":"user","id":"ops"}}'
```

2. `RESUME_ENTRY`：
```bash
curl -sS -X POST "http://127.0.0.1:8104/strategies/<id>/intent" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"intent":"RESUME_ENTRY","actor":{"type":"user","id":"ops"}}'
```

3. `FLATTEN`（含锁定时长）：
```bash
curl -sS -X POST "http://127.0.0.1:8104/strategies/<id>/intent" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"intent":"FLATTEN","params":{"cooldown_seconds":300},"actor":{"type":"user","id":"ops"}}'
```

4. 确认 `strategy.intent` / `strategy.audit` 有命令事件落地（含 `command_id`、`actor`、`applied`）。

### 6.6 Playback 回放验证（intent + lifecycle）
1. 在回放输入中插入 `kind=intent` 事件（例如 `PAUSE_ENTRY`）。
2. 执行 `StrategyPlaybackEngine.run(...)` 后检查 `report.lifecycle_events`。
3. 预期：
   - lifecycle 包含 intent 记录；
   - 对应门控状态生效（例如 pause 后 market 事件不再产生新开仓单）。

## 7. 回滚步骤

1. 快速关闭：
```env
STRATEGY_DOM_GUARDRAILS_ENABLED=false
```

2. 重启 strategy 服务后恢复旧行为：
```bash
./scripts/run/backend.sh restart strategy
```
