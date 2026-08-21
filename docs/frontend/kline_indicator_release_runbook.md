# K 线历史滚动、实时 Bar 与 Pine Indicator 发布手册

> 更新日期：2026-08-20  
> 适用范围：Dashboard 主行情图

## 1. 功能边界

- K 线首次加载量由 timeframe、图表首次实测宽度和 bar spacing 自动计算；不再提供时间范围 tags。
- 接近时间轴左边界时自动请求更早 bars，prepend 后保留当前可见锚点。
- 缓存最多保留 20,000 bars；达到数据起点或缓存上限后停止自动请求并显示原因。
- 分钟和小时周期允许用 ticker 构造/更新 provisional bar；日线及以上只接受服务端 bar，避免时区和交易时段误差。
- Indicator 只接受用户粘贴的 Pine 源码或 `.pine`/`.txt` 文件。TradingView URL 抓取明确不在范围内。
- Resin 第一版仅用于图表研究展示；strategy 为 display-only，不进入回测、订单或 broker 执行链路。

## 2. 配置

| 变量 | 默认 | 作用 | 回退 |
| --- | --- | --- | --- |
| `VITE_INDICATOR_RUNTIME_ID` | `pinets` | 部署级默认 runtime，可选 `pinets` / `resin` | 设回 `resin` |
| `VITE_KLINE_TICKER_BAR_ROLLOVER_ENABLED` | `true` | 分钟/小时 ticker provisional bar 滚动 | `false` 后仅服务端 bar 更新 K 线 |

Indicator 不再设置“功能启用”和“中间层启用”开关：主图固定使用 Lightweight Charts，Indicator 固定经过 Runtime Registry、Orchestrator 和 RenderSpec V1。唯一的 Indicator 配置是解析 runtime 选择。

Runtime 选择优先级为：图表实例覆盖 > 用户本地偏好 > 部署默认 > registry 默认。当前已注册 PineTS `0.9.31` 与 Resin `0.2.2`，默认 PineTS；切换 runtime 不修改页面和 renderer 的公共契约。`VITE_KLINE_TICKER_BAR_ROLLOVER_ENABLED` 是行情 bar 生命周期的独立安全开关，不属于 Pine 解析库配置。

### 2.1 Pine `import` 边界

- Resin `0.2.2` 只消费并跳过 `import user/library/version as alias`；PineTS `0.9.31` 会在该语法处报解析错误。两个已注册 runtime 都不能加载 TradingView library 源码。
- 更换“语法解析器”本身不能解决问题。候选 runtime 必须同时提供 library resolver/registry、版本锁定、namespace/export 链接和依赖缓存，并且能合法取得所引用 library 的源码。
- 第二 runtime 的准入测试必须包含真实 `import` 脚本；只接受 import 语法但不能执行导出函数，不视为支持。
- 在 runtime 原生支持前，可评估由用户一并提供依赖源码并在编译前展开；不得自动抓取 TradingView 登录态或受限源码。

## 3. 发布前门禁

1. 执行 `npm run check`，确保 lint、生产 build 和前端测试全部通过。
2. 在 backend 容器执行 `python -m pytest -q tests/test_indicator_library.py`。
3. 生产构建中检查 Worker chunk 可以独立加载；至少验证 Chrome/Edge 当前支持版本。
4. 用 EMA overlay、RSI sub-pane、plotshape 和一个不支持 `bgcolor/fill` 的脚本做 smoke test。
5. 验证 1m/5m ticker 跨 bucket 创建新 bar，1d ticker 不创建日线 bar，服务端正式 bar 会替换同 timestamp provisional bar。
6. 向左滚动连续加载三页，确认视口不跳动、请求不并发、重复 bars 被去重、20,000 上限提示可见。
7. 验证创建、查看、编辑、revision 冲突、删除 active indicator、重复源码提示及重启后的持久化。
8. PineTS npm 包为 `AGPL-3.0-only`；生产发布前必须确认整个分发/网络服务满足 AGPL，或取得 PineTS 商业许可。未通过许可证门禁时配置回 `resin`。

## 4. CSP 与安全门禁

Resin `0.2.2` 的执行链路会在 Worker 内执行编译产物。Worker 是 UI 性能和故障隔离边界，不是恶意脚本沙箱。

- 不得为此给整个页面增加宽泛的 `unsafe-eval`。
- 生产环境必须单独验证 Worker 对应 CSP；如果现有 CSP 阻止运行，回滚该版本并转入独立本地运行服务评审。
- 源码最大 100 KB；worker 输出最多 64 个 series、10,000 个 marker points；单次运行超时 2 秒后终止并重建 Worker。
- Indicator library 以用户隔离的版本化 JSON 保存到 MariaDB `config` 表；Pine 源码使用部署 secret 派生的 Fernet key 加密，列表接口不返回源码。
- 旧版 `data/indicator-library.sqlite3` 仅用于一次性迁移，可执行 `python scripts/data/migrate_indicator_library_to_config.py`；运行时不再读取或写入 SQLite。
- 日志、telemetry 和审计事件不得包含源码、inputs 原值或文件内容；审计仅记录 actor、indicator id、revision 和结果。

## 5. 灰度顺序

1. 在预发布环境用 `VITE_INDICATOR_RUNTIME_ID=pinets` 完成图表、Worker 和 RenderSpec golden fixtures 验证。
2. 小范围发布，观察图表错误、Worker 超时和交互性能。
3. 稳定后扩大范围；如需回退解析库，只修改 `VITE_INDICATOR_RUNTIME_ID=resin`。

## 6. 故障处理

- Indicator 编译/运行异常：先把 `VITE_INDICATOR_RUNTIME_ID` 设回 `resin`；Resin 仍异常时回滚应用版本，不在运行时绕过中间层。
- 页面内存上涨：确认 active indicator 不超过 3、单实例计算 bars 不超过 2,000、K 线缓存不超过 20,000，并检查 series/plugin 是否在卸载时清理。
- 历史请求循环：检查 `requestKey`、`nextBefore` 和 `earlierStatus`；临时关闭页面重进可重置 paging generation。
- ticker bar 时间异常：关闭 ticker rollover flag，保留服务端 bar；检查 symbol/timeframe 和服务器 session 对齐。
- revision 冲突：重新读取 definition 后再编辑，禁止覆盖新 revision。

## 7. 回滚验收

切回 Resin 或回滚应用版本后必须确认：K 线仍能首次加载与实时更新；资产库数据未被删除；策略与订单链路不受影响。数据库 schema 和加密数据应保留。
