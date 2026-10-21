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

默认仍发布 `linux/amd64,linux/arm64` 两种架构。`docker/Dockerfile.base` 将
`python:3.11-slim` 固定到包含两种架构的 manifest index 摘要，避免上游标签
变化使整条依赖缓存失效。升级基础镜像时显式修改该摘要，并验证两种架构。

基础镜像和服务镜像的 pip 缓存按 `TARGETARCH` 分为 `ati-pip-amd64` 和
`ati-pip-arm64`；每个使用缓存的构建阶段都声明 `ARG TARGETARCH`。同架构
仍使用 `sharing=locked` 保护缓存，跨架构不再共用同一把锁。基础镜像的
pip 安装也启用持久缓存，避免依赖层失效时重新下载全部包。

发布成功后仍清理未被容器使用的 Docker 镜像和旧日志，但保留 BuildKit
构建层及 pip 缓存；不再执行 `docker builder prune --all --force`。
缓存空间由 BuildKit 已配置的垃圾回收策略管理。缓存命名变更后的首次构建
需要填充新缓存；保留同一 builder 才能让后续发布继续复用。
构建脚本默认显式使用 VPS 已有的 `algo-trader-builder`，可通过 `BUILDER_NAME`
或 `BUILDX_BUILDER` 指定其他 builder。检查、启动以及每个 build 均使用同一
名称，启动失败直接停止，不再静默回退或切换全局 builder。
每个镜像会记录 `Build started` / `Build finished`、开始/完成时间和
`elapsed_seconds`（含该镜像的重试时间）。backend 与 frontend 的
`ARG APP_VERSION` 放在依赖安装之后，避免只升级发布版本就使 pip/npm 安装层失效。
实现依据见 [Docker 基础镜像固定建议](https://docs.docker.com/build/building/best-practices/#pin-base-image-versions)
和 [BuildKit 缓存挂载说明](https://docs.docker.com/build/cache/optimize/#use-cache-mounts)。

2026-10-21 的 `0.1.64` 虽已启用摘要固定、架构缓存隔离和缓存保留，整次发布
仍耗时 92 分 54 秒；七个 ARM64 pip 步骤累计 66 分 22 秒。日志中的
`Using cached ...whl` 只表示复用了下载包，不能证明 Docker 安装层命中缓存。
本次属于新缓存的首次填充，且 SDK 版本已变化。性能验收必须比较同一 builder
上依赖未变、只提升版本号的连续构建，核对昂贵依赖 RUN 是否为 `CACHED`，
并比较实际总耗时；仅通过配置检查和功能测试不能宣称提速已得到验证。
同日在原 VPS 的 `algo-trader-builder` 上对未改动的 `Dockerfile.base` 执行
双架构 `--output type=cacheonly` 复测：所有 apt/pip RUN 均为 `CACHED`，
构建命令耗时不足一秒（不含镜像推送）。这验证了基础镜像缓存的保留和复用，
不能据此推算整个发布耗时，也不能代替新版本号下应用镜像的连续构建验收。

`0.1.65` 的基础镜像仅花 4 秒，但 backend、broker-runner、account 分别花了
832、1694、825 秒。SDK 更新触发重新安装时，基础镜像未采用服务的锁约束，
导致 numpy、pandas、pyarrow 等大包被反复卸载、降级。基础镜像现在也从
`requirements-options.lock` 生成相同的约束，预装受约束的 setuptools/wheel，
Broker SDK 使用 `--no-build-isolation`。broker-runner 的 Adapter 安装移到
SDK 和应用源码 COPY 之前，避免业务代码更新使 Adapter 安装缓存失效。

自动发布基础镜像使用 `build-<fingerprint>` 标签；指纹包括目标架构集合、
Dockerfile、忽略规则以及全部本地 COPY 输入的路径、权限和内容，不含修改时间。
输入未变且该标签存在时，通过 `imagetools create --prefer-index=false` 复制原
索引到本次版本及 latest，服务镜像始终引用该稳定标签，保留原有 provenance。
只有基础输入变化或缓存标签缺失时才构建基础镜像；`--load` 仍构建本地基础镜像，
`--base-image` 仍由调用者显式指定。新增外部 COPY 上下文、符号链接输入时，
必须同时扩展指纹规则；当前会明确报错，避免复用不完整的输入指纹。
索引复制行为见 [Buildx 官方说明](https://github.com/docker/buildx/blob/master/docs/reference/buildx_imagetools_create.md#description)。

这些修改只在后续发布使用新源码时生效。已有发布运行期间不要覆盖 VPS 上的
脚本或 Dockerfile，也不要切换、删除 builder 或执行缓存清理。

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

构建前先执行 `scripts/deploy/check_service_imports.py` 检查服务导入边界，
并核对 `docker/Dockerfile*` 中本地 `COPY` 的源路径及通配符匹配结果。
已删除的目录或文件会在开始镜像构建前报错，输出 Dockerfile、行号和缺失路径。
服务间调用使用 HTTP/消息接口；共享枚举、协议、算法及工具统一放在同级
`ati-shared-sdk/src/ati_shared_sdk/common/`。旧导入路径仅作兼容，不得作为
其他服务的新依赖，也不得通过复制其他服务目录补齐镜像依赖。

构建后进入独立的 `image_validation` 阶段，验证全部九个公开 Python 应用
镜像的入口导入，以及复用 backend 镜像的 watchdog 入口，通过后才执行安装更新。
源码布局回归检查可运行：

```bash
python -m pytest tests/test_service_import_boundaries.py
```

2026-10-18 的 `0.1.55` 发布在 `runtime_validation` 失败：backend 镜像遗漏
`tools/studio_worker_desired.py`，watchdog 启动报 `ModuleNotFoundError` 并反复
重启。修复补齐 Dockerfile COPY，并将 watchdog 导入加入镜像校验；源码布局
回归还会仅使用打包文件执行 watchdog `--help`。修复源码后需要重新构建镜像，
只重启原来的缺文件镜像不能恢复。运行校验失败时，状态文件 `reason` 现在保留
失败容器、状态及探测地址（镜像/版本检查失败则保留对应详情）；完整堆栈仍查看
`log_file`，不再只有外层 `return 1`。

2026-10-21 的 `0.1.63` 发布还暴露了 watchdog 运行循环的延迟导入缺失：
backend 镜像未打包 `tools/watchdog_events.py`，入口导入和 `--help` 均通过，
但实际运行时报 `ModuleNotFoundError: No module named 'tools.watchdog_events'`。
Dockerfile 需要包含该文件；镜像校验显式导入 `WatchdogEvents`，源码布局回归
仅使用打包文件运行事件通知和消费检查。已发布的缺文件镜像需要重新构建发布，
仅重新执行安装或重启容器不能修复。

若 `--status` 只显示 `build_images` 和构建脚本退出码，先查看其 `log_file`
的末尾；该阶段也包含构建前预检，失败不代表 Docker 已开始构建。
2026-10-15 的 `0.1.44` 发布被 Strategy Spec 对 Orders、Screeners 的直接
实现导入阻止。修复为 Orders HTTP 账本接口和 SDK 中的 Screeners HTTP 客户端；
发布时需同时同步 Algo Trader 与 Shared SDK。账本通过字符串传输金额，
保留一次查询的版本号、归属和质量标记，消费端不回退到跨服务数据库查询。

2026-10-02 的修复同时修改了 Algo Trader 与 Shared SDK；发布前需同步两者。
策略绩效的数据库查询由 Orders 执行，Strategy 通过
`POST /orders/strategy-performance/query` 查询，因此这两个运行服务应使用
同一发布版本。
