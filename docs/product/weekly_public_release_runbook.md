# VPS weekly public release

在工作区目录执行：

```bash
bash algo-trader/scripts/deploy/weekly_public_release.sh
bash algo-trader/scripts/deploy/weekly_public_release.sh --status
bash algo-trader/scripts/deploy/weekly_public_release.sh --follow
```

默认命令和 `--detach` 都通过 `nohup` 启动后台任务，Linux 上另用 `setsid`
脱离 SSH 会话。启动命令很快返回，返回成功只表示后台进程已启动；以
`--status` 的 `status=success` 判断发布完成。日志持久化在工作区
`logs/public-releases/`，启动前检查的错误也写入同一日志。关闭 SSH 或对
`--follow` 按 Ctrl-C 不会停止发布。现有文件锁仍防止两个发布任务同时执行。

Git pull、子模块同步、每个镜像的 build/push、安装和运行阶段的镜像 pull
默认最多尝试 4 次，失败后分别等待 10、20、40 秒。Buildx 保留缓存；某个
镜像失败时只重试该镜像。安装器整体、数据库迁移、应用导入及健康检查不
自动重试；重试耗尽仍返回失败，并保留阶段和日志。可以调整重试参数：

```bash
ATI_RELEASE_RETRY_ATTEMPTS=5 ATI_RELEASE_RETRY_DELAY_SECONDS=15 \
  bash algo-trader/scripts/deploy/weekly_public_release.sh
```

同步本次修改时须同时更新 `algo-trader` 和同级 `algo-trader-ib` 仓库；
后者包含公开安装器镜像拉取的重试逻辑。

需要等待真实发布结果的 cron、CI 或进程管理器使用 `--foreground`。
以前安装的 cron 应重新安装，以保留同步退出码和 logger 输出：

```bash
bash algo-trader/scripts/deploy/weekly_public_release.sh --install-cron
```

该命令只替换带 `# ati-weekly-public-release` 标记的任务，仍为 VPS 系统时区
每周六 06:00 执行。

后台模式处理 SSH 挂断，不提供 VPS 重启或 OOM 后的自动恢复。若进程消失而
状态文件还写着 running，`--status` 会显示 `status=interrupted`。检查日志后
可重跑默认命令；它重新同步源码并执行完整发布，复用现有 Docker 构建缓存，
不是从任意阶段续跑。版本文件仍只在所有运行镜像和健康检查通过后更新。
