# Optimizer 回滚与旧版兼容方案

本指引用于在紧急情况下将 Optimizer 服务回退到旧版实现，同时确保历史任务数据与下游作业维持兼容。内容覆盖备份准备、切换步骤、结果转换脚本以及预演环境验证流程。

## 1. 旧版部署包与配置备份

1. **获取旧版镜像或制品**
   - 从制品仓库下载最近一个可用的生产版本，例如：`optimizer-service-20240601.tar.gz`。
   - 使用 `sha256sum` 校验包体完整性，并将校验值记录在变更单中。
2. **准备配置备份**
   - 在部署节点执行：
     ```bash
     sudo tar czf /var/backups/optimizer-config-$(date +%Y%m%d%H%M).tgz \
       /etc/optimizer /opt/algo-trader/.env
     ```
   - 将备份文件同步至共享存储（`s3://ops-backups/optimizer/` 或内部 NAS），并记录上传路径。
3. **记录依赖版本**
   - 导出旧版服务使用的 `requirements.txt`、Docker 基础镜像标签等信息。
   - 若使用外部数据库或缓存，执行只读连接测试并记录目标实例 ID，便于切换时核对。

## 2. 切换步骤

1. 宣布维护窗口，确认当前 Optimizer 作业全部完成或暂停新任务提交。
2. 在部署节点停止现网 Optimizer 服务（systemd 或容器编排指令）。
3. 将备份的旧版包体解压至临时目录，并替换现有部署目录或镜像标签。
4. 应用配置备份：
   - 恢复 `/etc/optimizer` 与 `.env`，确保连接串、密钥与旧版保持一致。
5. 重启服务并运行健康检查：`curl -f http://<host>/optimizer/healthz`。
6. 通知前端与任务调度方完成切换，观察日志与指标 10–15 分钟，确认无异常告警。

## 3. 新任务结果转换脚本

当需要将新版任务结果回填到依赖旧字段的数据库或报表系统时，可使用 `scripts/convert_task_results_to_legacy.py` 脚本快速转换：

```bash
python scripts/convert_task_results_to_legacy.py \
  --input ./exports/new_optimizer_results.json \
  --output ./exports/legacy_optimizer_results.json
```

- 输入数据支持单个对象或对象数组，脚本会为每条记录补齐 `task_id`、`job_id`、`result_summary`、`best_parameters` 等旧版字段。
- 若字段名称存在差异，可提供自定义映射文件：

  ```bash
  python scripts/convert_task_results_to_legacy.py \
    --input payload.json --mapping ./config/legacy_mapping.json
  ```

- 输出中默认保留 `raw_payload` 以便后续审计，并根据起止时间自动计算 `duration_seconds`，便于比对作业耗时。

## 4. 预演环境回滚验证

1. 在预演环境恢复旧版部署包与配置，步骤与生产一致，但指向预演资源（数据库、消息队列等）。
2. 通过脚本转换一组新版任务结果，写入预演数据库的隔离表或导入工具。
3. 启动旧版 Optimizer 服务，触发代表性 API（创建任务、查询结果、下载组合）。
4. 使用现网监控模板检查服务日志、队列消费、数据库写入是否恢复到旧版预期格式。
5. 整理验证记录（命令截图、API 响应、指标对比），在变更单中附上回滚可行性结论并提交审核。

完成以上流程后，即可在真实环境中按照相同步骤执行回滚，并利用转换脚本保障数据兼容。

