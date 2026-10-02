# VPS 资产 ATR / SL / TP 显示修复（2026-10-02）

## 根因与证据

前端 `f29df709`（2026-09-27）在关闭旧策略界面时，把 `DashboardPage` 的资产退出数据同步也放进 `LEGACY_STRATEGY_UI_ENABLED` 开关。该常量为 `false`，初始化 effect 直接返回，`exitEngineSyncReady` 一直为 `false`，隐藏的 `ExitEngineCompactPanel` 从未挂载。因此没有退出摘要 HTTP 请求及 WebSocket 订阅，资产卡片三个字段均为空。

2026-10-02 VPS 只读核对：

- 当前风控服务 `/risk/exit/summary` 已返回 MNQZ6 的 ATR、SL、TP。
- VPS 后端 `_compact_exit_summary_payload` 已包含昨天 `d132511eb` 的 Pydantic 转换修复；实际 typed response 转换保留三个数值。昨天修复有效，但未覆盖前端同步组件未挂载的问题。
- 修复前真实登录浏览器的 MNQZ6 卡片显示 `SL PRICE - TP PRICE - ATR -`。

## 修改与验证

移除多余的同步就绪 state/effect，直接按登录 token 挂载退出摘要同步组件。旧策略界面仍关闭，SPEC 资产也能请求、订阅和显示退出数据。

新增回归检查覆盖旧策略界面关闭时，登录用户的隐藏退出同步组件仍挂载并连接资产数据回调。

- 前端类型检查和生产构建通过。
- 资产布局/同步回归 6 项通过；Dashboard 测试文件通过。
- 全量 `npm test` 在原有 `screenersContracts.test.ts` 的多个源码断言处失败；该文件及筛选器实现均未在本次修改中改动，不宣称全量测试通过。
- 真实 VPS 浏览器验收恢复显示：ATR 18.00，SL 30,867.75，TP 31,112.75。数值随风控摘要更新，显示按合约 tick 格式化。
- 再次普通刷新后仍显示三个字段，后续摘要更新为 ATR 18.50、TP 31,119.00；前端访问日志确认 `/risk/exit/summary?limit=80` HTTP 200。

## VPS 部署与回滚

仅更新前端容器，基于部署前镜像叠加新静态资源，并保留旧资源供已打开页面使用。未更改交易、持仓、策略或风控配置。

- 修复镜像：`ati-frontend:atr-display-20261002`。
- 回滚镜像：`ati-frontend:pre-atr-display-20261002`。
- 备份目录：`/home/ubuntu/ati-local-runtime/hotfixes/atr-display-20261002/`，包含原镜像 ID、静态资源、前端源码及运行配置。
- `.env` 仅将 `FRONTEND_IMAGE` 指向修复镜像，其他配置保留。
- 初次部署因复制的静态文件权限返回 403；已恢复 Nginx 读取权限，并通过 Dockerfile 的 `chmod -R a+rX /usr/share/nginx/html` 固化。重新构建和重建前端后验收成功。

回滚时仅将运行 `.env` 的 `FRONTEND_IMAGE` 改成上述回滚镜像，然后在运行目录执行 `docker compose up -d --no-deps --pull never frontend`；不要整体恢复 `.env` 覆盖后来产生的其他配置变化。

用户已授权提交、推送修复及主仓库前端引用更新。前端修复提交为 `5657167f9addddbae15d3a677bde0ea819db2e7c`；主仓库以该提交为前端 submodule 引用。VPS 同步时先将热修复源码差异保存进 stash，再快进到已发布的相同修复，保留可恢复备份并清理工作区。后续正式发布按固定引用构建前端，替换临时热修复镜像。
