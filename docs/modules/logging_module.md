# 日志模块使用说明

本文档介绍如何在项目的任意服务中初始化并使用统一的日志模块。

## 初始化

```python
from pathlib import Path

from ati_shared_sdk.app_logging import LoggingConfig, setup_logging

config = LoggingConfig(
    module_name="orders_service",
    log_dir=Path("logs") / "orders_service",
    level="INFO",
    retention_days=14,
    stream=True,
)
logger = setup_logging(config)
```

## 记录 request_id

```python
from ati_shared_sdk.app_logging import bind_request_id

with bind_request_id("REQ-001"):
    logger.info("received request")
```

## 清理 request_id

```python
from ati_shared_sdk.app_logging import reset_request_id

reset_request_id()
```

## 结果示例

日志文件位于 `logs/orders_service/orders_service.log`，默认输出 JSON：

```json
{"timestamp": "2024-04-16 10:00:00", "level": "INFO", "logger": "orders_service", "message": "received request", "request_id": "REQ-001"}
```
