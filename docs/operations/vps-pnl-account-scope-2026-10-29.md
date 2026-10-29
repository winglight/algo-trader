# VPS PnL 当前账户范围修复（2026-10-29）

用户报告 `/orders/pnl-calendar/overview?month_anchor=2026-10-01` 返回 409 `AMBIGUOUS_ACCOUNT_SCOPE`。VPS Orders 内部 HTTP 请求已复现同一错误。

## 原因与代码

日历 `calendar_snapshot` 调用 `PerformanceService.ledger`，只从当前 adapter 推导范围；同一 adapter 的历史成交包含多个账户时，严格的单账户校验拒绝请求。已有绩效账本接口使用 `current_account_ledger`，可以通过 Broker Runner 的持久化绑定确定当前账户。

日历现复用 `current_account_ledger`，保留完整成交回放、匹配政策及读取前后绑定一致性校验。无法取得当前账户时返回 503；读取期间绑定变更仍返回 409，并保留白名单诊断原因。没有合并不同账户或修改成交账本。

## 验证

- 新增 11 项回归：9 个日历接口在存在历史账户成交时均使用当前绑定；绑定不可用及读取期间切换账户保持受控拒绝。修复前 11 项均失败。
- 本地账户范围、统一绩效、日历展示、路由辅助及订单账户归属测试合计 81 项通过；`git diff --check` 通过。
- VPS Orders 镜像不包含 Strategy SPEC 服务，无法直接加载原测试模块的全部跨服务测试。提取相同模块中的 11 项日历用例后，在断网临时容器中全部通过。
- 修复后原 10 月 overview 请求及实际日历分组的 trades 明细均返回 200；overview 金额和 ledgerRevision 与当前账户的 matched-reporting 账本一致。
- 当前 overview 质量为 `PARTIAL`。7 个旧的严格分项接口仍按既有规则返回 409 `PERFORMANCE_INCOMPLETE`，没有放松该门槛。现有页面通过 overview 取得图表和统计，通过 trades 加载明细。
- 本次验证通过内部 HTTP 完成，未完成浏览器登录后的视觉验收（内建浏览器首次打开超时）。

## 部署与回滚

北京时间 2026-10-29 10:54，基于当前运行的 Orders 镜像，仅替换 `src/orders/performance_calendar.py`，构建并启用 `ati-pnl-orders:20261029`。只重建 `orders-service`；原 MNQ Orders 热修复继承自父镜像，Market Data、Risk、Broker Runner 保持原启动时间。

- 父镜像：`sha256:280a6b8f8c969c5a8bb5b42e6771695a474675ed7d904ba9932f604389953d72`，保留标签 `ati-pnl-orders-parent:20261029`。
- 运行文件修复前 SHA256：`e3657fbe7c58d92787cddd6af58abff06477af634c6b9c6aa2d046cd4e52c2d5`。
- 修复后 SHA256：`b074015d0c900b5ba81207c6cc899c2e16fc1aab4d86cc716197de09bfd4d485`。
- VPS 构建、激活、验证脚本和原 override 快照：`/home/ubuntu/ati-local-runtime/hotfixes/pnl-account-scope-20261029/`。激活核对父镜像与文件指纹，验证失败自动回滚。
- 人工回滚应只恢复 `docker-compose.override.yml` 中 `orders-service.image` 为父镜像标签，再以 `--no-deps --no-build --pull never` 重建 Orders；不要整体覆盖后续配置。
- 本地证据：工作区 `output/pnl-account-scope-20261029/`，包括本地测试、构建、镜像测试、激活和最终 HTTP 验证记录。

本地修复与测试已保存，尚未提交或推送 Git。
