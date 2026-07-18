# 队列管理模块

## 模块目标

实现《开发需求文档》1.5 节所述的基础队列能力，提供统一的任务入队、可见性超时、重试与 Worker 协程封装，作为后续订单、风控等服务的调度基线。

## 目录结构

```
packages/ati-shared-sdk/src/ati_shared_sdk/queue_manager/
  __init__.py       # 对外导出统一入口
  settings.py       # QueueSettings / RetryPolicy 配置定义
  queue.py          # TaskQueue 实现，可见性超时与确认机制
  worker.py         # QueueWorker，负责消费循环与错误处理
```

## 关键组件

- **RetryPolicy**：定义最大重试次数、指数回退参数等配置，通过 `delay_for(attempt)` 计算下一次重试的等待时间。
- **QueueSettings**：描述队列名称、最大长度、可见性超时以及关联的重试策略，支持 `copy_with()` 便于局部覆盖配置。
- **TaskQueue**：内存队列实现，提供 `enqueue()`、`dequeue()`、`ack()`、`nack()`、`requeue_expired()` 与 `requeue_inflight()` 等方法；当消息超过最大尝试次数时自动进入死信列表。
- **QueueWorker**：包装消费协程，支持并发度、轮询间隔配置，默认在处理成功后自动调用 `ack()`，遇到异常时记录日志并执行带指数退避的 `nack()`。

## 使用示例

```python
from datetime import timedelta

from ati_shared_sdk.queue_manager import QueueSettings, RetryPolicy, TaskQueue, QueueWorker

queue = TaskQueue(
    QueueSettings(
        name="orders",
        visibility_timeout=timedelta(seconds=15),
        retry_policy=RetryPolicy(max_attempts=5, base_delay=0.2),
    )
)

async def handle_order(message):
    # 业务处理逻辑
    print("processing", message.payload)

worker = QueueWorker(queue, handle_order, concurrency=2)

async def bootstrap():
    await queue.enqueue({"order_id": 1, "action": "BUY"})
    await worker.start()
```

## 测试策略

- 使用 pytest 结合 `asyncio.run` 覆盖入队、出队、可见性超时自动回滚以及最大尝试次数进入死信队列的行为。
- 验证 `QueueWorker` 在处理成功时自动确认消息，处理异常时会执行退避重试，并在 `stop()` 后归还正在执行的任务。
