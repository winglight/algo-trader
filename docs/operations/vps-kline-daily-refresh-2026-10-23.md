# VPS 日线重复与图表自动刷新修复（2026-10-23）

状态：源码已修复、前后端测试与生产构建通过。按用户要求，本次仅提交并合入主仓库和前端独立仓库的 main，不部署 VPS；已构建并检查的候选镜像保留在暂存目录，运行容器未切换。

## 根因

- VPS MNQ `bar_1d` 历史缓存的原始 timestamp 为纽约交易日午夜（2026-10 样本为 04:00 UTC）。`/market/kline` 对已经是日线的记录再次做 epoch 聚合，timestamp 改成了同日 00:00 UTC。历史响应和 K 线/订阅快照通过不同路径进入前端，按 timestamp 合并后成为两根 K 线；相同交易日的 OHLCV 实际相同。
- `PineEnabledMarketChart` 对所有可见范围变化调用 `onLoadLater`。停留在实时右边缘时，WebSocket 更新、setData 和自动跟随都会触发范围事件；Dashboard 将其变成 availability/history/kline/latest HTTP 请求，表现为不断轮询。
- 成交标记恢复逻辑还依赖 `onLoadLater` 函数身份。加载状态改变会重建回调，如果历史暂未覆盖成交时间，会重复请求同一缺口。

## 修复

- 行情 owner 识别“源周期等于目标周期”的原生日线/日历线，保留原始交易日 timestamp，不用 UTC epoch 重建 session。源为日内记录时仍进行原聚合，原始缓存和交易数据不做重写。
- 图表范围回调只负责更早历史分页。实时右边缘不发 HTTP，行情更新继续由 WebSocket 推送；首次加载、手动刷新和切换标的/周期保留。
- 每个未覆盖成交时间只尝试一次补最新数据；回调身份或加载状态变化不能再次请求相同缺口，新成交仍可以触发补数据。

## 验证

- 73 项行情路由、日线、API 网关和订阅依赖测试通过。
- 新日线测试覆盖 00/04/05 UTC，验证 UTC、纽约夏令时和冬令时记录不会改变 timestamp；日内源聚合日线的 OHLCV 与原行为一致。
- 7 个前端测试文件通过：补数据 hook、Pine 图表、MarketMonitorPanel、marketSlice、marketRealtime、marketRealtimeIdle、marketApi。回调连续更换 20 次只请求一次，新成交产生下一次请求。
- 前端生产类型检查、测试类型检查、Vite 生产构建全部通过。详细结果在工作区 `output/chart-daily-push-20261023/verification/`。

## 发布准备与回滚

本地包：`output/chart-daily-push-20261023/bundle/`。只包含编译后的前端和行情路由的三个精确方法替换。三个线上方法经 AST 比较与本地 HEAD 一致，其他线上代码保留。

已构建候选镜像：`ati-chart-fixed-market-data:20261023`、`ati-chart-fixed-frontend:20261023`。构建脚本固定原镜像身份并在候选行情镜像中验证日线时间戳；运行容器不会因构建自动切换。激活脚本仅更新 `market-data-service` 与 `frontend`，保留 Compose 其他配置，并在健康检查失败时自动恢复原覆盖文件和原镜像。

本次按用户指令只提交并合入 main。后续若需激活 VPS 候选镜像，须另行取得发布指令；本次不运行激活脚本。

VPS 暂存目录：`/home/ubuntu/ati-local-runtime/hotfixes/chart-daily-refresh-20261023/`。候选行情镜像内 00/04/05 UTC 日线时间戳检查通过；候选前端公开版本为 `0.1.67+chart-daily-refresh.20261023`。线上 readback 仍为原 Market Data 0.1.67 与 `ati-halt-fixed-frontend:20261023`，未宣称线上修复已经生效。
