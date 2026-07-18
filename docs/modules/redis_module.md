# Redis 客户端封装

## 模块目标

为各服务提供统一的 Redis 连接与发布/订阅封装，确保消息总线的稳定性、易用性与测试可替换性。模块按照《开发需求文档》1.2 小节设计，实现配置、连接管理、消息序列化与 pub/sub 帮助器。

## 目录结构

```
packages/ati-shared-sdk/src/ati_shared_sdk/redis_client/
  __init__.py          # 包装导出，便于调用方统一引用
  settings.py          # RedisSettings 数据类，负责构造连接参数
  manager.py           # RedisClientManager，维护共享异步客户端
  serialization.py     # serialize_message / deserialize_message
  pubsub.py            # PubSubChannel，封装 publish/subscribe/listen
```

## 关键组件

- **RedisSettings**：以 dataclass 形式定义连接参数（主机、端口、DB、SSL、超时等）并提供 `client_kwargs()` 生成 redis-py 兼容的参数字典，允许通过 `extra_options` 扩展定制配置。
- **RedisClientManager**：异步懒加载 Redis 客户端，内置 `asyncio.Lock` 保证并发初始化安全；`init_pool()` 首次调用时创建客户端并执行 `PING` 健康检查，`close()` 支持优雅关闭与重建。
- **serialize_message / deserialize_message**：统一 JSON 序列化/反序列化策略，默认启用 key 排序与紧凑分隔符，以便日志 diff 与网络传输。
- **PubSubChannel**：封装消息发布与订阅流程，`publish()` 自动序列化 payload，`listen()` 返回异步生成器过滤 Redis 控制消息并解码业务负载，同时负责退出时 `unsubscribe` 与 `close` 清理。

## 使用示例

```python
from ati_shared_sdk.redis_client import RedisClientManager, RedisSettings, PubSubChannel

settings = RedisSettings(host="127.0.0.1", port=6379, db=0)
manager = RedisClientManager(settings)
pubsub = PubSubChannel(manager)

async def bootstrap():
    await manager.init_pool()
    await pubsub.publish("Market:ES", {"symbol": "ES", "bid": 4125.25})

async def consume():
    async for message in await pubsub.listen("Market:ES"):
        print(message)
```

## 测试

- `tests/redis/test_manager.py`：验证 `RedisClientManager` 仅初始化一次、正确传递配置并在关闭时释放资源。
- `tests/redis/test_pubsub.py`：通过虚拟 Redis/pubsub 对象，测试消息序列化发布与 `listen()` 异步迭代器的解码、清理行为。

## 下一步建议

- 在后续实现中为 `RedisClientManager` 补充连接重试、断线重连与指标上报；
- 扩展 `PubSubChannel` 支持批量订阅、模式订阅与自动心跳；
- 与后续 `队列管理器`、`Market Data` 服务集成时，可基于当前封装进一步抽象消息主题命名规范。
