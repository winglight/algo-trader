# Phase 8 — Desktop/Mobile Frontend 验证

状态：**COMPLETED / CODE + TARGETED CONTRACTS VERIFIED**
更新时间：2026-08-12

## 1. Desktop 闭环

- `DashboardPage` 只在服务端投影 `features.screeners.visible=true` 时，才动态加载并在
  `StrategiesPanel` 下挂载 `ScreenersPanel`；不可见用户不会 import、mount、fetch 或
  subscribe；
- 每个 Screener 独占一行，显示 Adapter、运行状态、Candidates、Qualified、Watching、
  Events 和最后更新时间；状态同时使用文字、图标和颜色；
- 首页只调用一次 Gateway `/screeners/summary`。Gateway 在一次浏览器请求中组合
  Definition 与可选 runtime，DRAFT/尚未运行的 Definition 也保留；后续变化通过统一
  WebSocket 更新；
- 详情弹窗复用共享 `Modal size=xl`，页签为 Overview、Results、Logs、Configuration、
  Actions。Definition 只在弹窗打开后加载，Results/Logs 仅在对应页签激活时加载并用
  offset/limit 分页；
- 弹窗关闭会 abort 在途详情、分页、控制和 Wizard 请求。X、Backdrop、Escape 都进入
  同一个 `requestClose`；存在 dirty Definition 时统一要求确认，关闭详情不会停止
  正在运行的 Screener；
- Logs 使用逐步输入/输出/错误表格，并明确 7 天保留；Results/Logs 小屏使用横向滚动。

## 2. 统一九步 Wizard

- 固定 Basics、Discovery、Fields、Custom Fields、Filters、Detector、Runtime、Actions、
  Review 九步；每一步都渲染 `AdapterContextBanner`；
- 页面只生成 `screener.definition.v1` Logical Definition，没有
  `IBScreenerForm`/`AlpacaScreenerForm` 或按 provider 切换组件；
- Adapter Binding 只能来自当前 Capability，在更新时沿用已保存 binding；页面没有
  adapter change/convert/clone 操作，服务端继续执行不可变校验；
- Discovery Source 和 Filter 固定 `ALL` 交集；Scanner Code 与 Adapter Scanner Field
  使用同一可访问 Combobox，输入不足 3 个字符不请求，支持 Arrow Up/Down、Enter、
  Escape、ARIA active descendant，并展示 key/name/description hint；
- RVOL 使用共享公式表达式
  `sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)`，页面不实现独立算法；
- Capability 的 BLOCKING notice 或当前 step `supported=false` 会禁用 Next/Save；
- AUTO_PAPER 必须填写精确 package/version/template 三元组，否则不能保存；
- 每一步真实 Preview 会映射到后端 DISCOVERY/FIELDS/CUSTOM_FIELDS/FILTERS stage，Actions
  永远关闭。Preview Redis pattern 映射到 `screener.preview.event`，页面通过 WebSocket
  展示 count 与前 10 个 Symbols，不使用 Preview 状态轮询。

## 3. Realtime 与恢复

- `screenersRealtime` 在一个 managed WebSocket subscription 中订阅 runtime summary、
  runtime event 与 preview event；每次物理连接打开只发送一次 subscribe；
- runtime delta 的 sequence 小于等于已接收 sequence 时丢弃；检测到 sequence gap 时只
  请求一次 `/screeners/summary` 快照恢复；重连快照清除 gap marker；
- Redis 映射新增 `screeners:preview:*:events -> screener.preview.event`。Preview topic 与
  runtime topic 使用相同的 Admin Preview gate，lease revoke/hard-expire 后 forward hook
  同样停止转发；
- Screeners 前端源码无 `setInterval`、`setTimeout` 或 API polling fallback。

## 4. Mobile

- `MobileMonitorPage` 仅在用户进入 Strategies module 且 feature visible 时动态加载
  `MobileScreenersSection`；
- 移动端显示精简的名称、Adapter、状态、Candidates 和 Events；点击后使用只读 bottom
  sheet 展示 summary；
- 移动端不 import Wizard，不提供复杂编辑或 AUTO_PAPER 配置；320/375/480 宽度使用
  stack/隐藏次要 metric，保留 44px/52px 触摸目标和 safe-area bottom padding。

## 5. 验证结果

| 范围 | 结果 |
|---|---:|
| Frontend TypeScript typecheck | passed |
| Frontend changed-file ESLint | passed |
| Frontend production build | passed |
| Screeners reducer tests | 4 passed |
| Screeners architecture/source contracts | 5 passed |
| Gateway/Definition/Skeleton/Preview targeted regression | 25 passed |
| Python compile + main/frontend `git diff --check` | passed |

完整 `npm run lint` 仍报告既有 `src/store/thunks/strategies.ts` 的 6 个未使用变量错误；
Screeners 改动路径的 ESLint 为 0 error。完整 `npm test` 在运行测试前因仓库缺少既有
`tests/test-environment.mjs` 退出；测试 TypeScript 编译成功，两个 Screeners 编译产物已
直接执行并得到 9/9 passed。当前环境没有可用 `ruff` executable，因此以 25 个 Python
targeted tests、compileall 和 diff check 作为本阶段 Python 验证，未伪造 Ruff 结果。

## 6. 浏览器验证边界

2026-08-12 已连接本地 `http://localhost:5173/`，页面可加载，但现有浏览器会话停在登录
对话框。未读取、猜测或提交用户凭据，因此没有将登录后的 Desktop/Mobile 截图冒充为
已验证。生产 bundle 已确认 Screeners Panel、Detail Modal 与 Mobile Section 分别拆包，
响应式结构由 build 与源码契约覆盖；登录后视觉走查保留为发布前人工检查项，不阻塞本
阶段代码提交。

## 7. Exit Gate

- Desktop 一行一个 Screener，Mobile 只读精简摘要；
- 非平台管理员的 feature projection 为 false 时页面完全不加载；
- 一套 Logical Definition、一套九步 Wizard、一套 Preview/Results/Logs UI；
- Adapter 语义与限制由 Capability/Catalog/notice 输入，不由 provider 页面分支决定；
- Summary、runtime、preview 全流程无 API polling。
