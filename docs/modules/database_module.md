# MariaDB 数据访问层设计说明

本文档记录数据库访问层的设计目标、核心组件以及初始化流程，作为后续服务开发时的参考。

## 1. 设计目标
- 为各后端服务提供一致的异步数据库访问能力，统一重试、连接池与会话生命周期管理接口。
- 在当前开发环境中提供基于 `sqlite3` 的轻量实现，便于编写和运行单元测试；部署到 MariaDB 时仅需替换底层连接实现。
- 复用公共的模型基类与仓储工具，减少重复代码并约定时间戳字段与主键结构。
- 支持从 `demo/db.sql` 初始化基础 schema，并在部署时创建 `data/db_backups` 目录存放备份。

## 2. 核心组件

### 2.1 配置对象
- `DatabaseSettings`：封装 `dsn`、连接池大小、`max_overflow`、`pool_recycle`、`echo` 等参数，提供 `engine_options()` 便于后续接入真实驱动。
- `RetryPolicy`：定义重试次数、基础退避时间与最大退避时间，`delays()` 通过指数退避生成等待序列。

### 2.2 引擎与会话工厂
- `create_async_engine(settings)`：根据 `DatabaseSettings` 创建异步引擎。当前实现使用 `sqlite3`，支持 `sqlite+memory://` 与 `sqlite:///path` 形式的 DSN。
- `AsyncEngine.begin()`：返回异步上下文管理器，封装事务开启、提交与失败时的回滚。
- `create_session_factory(engine)`：返回一个可调用对象，每次调用生成新的 `AsyncSession`，统一关闭 `expire_on_commit` 等 SQLAlchemy 语义后续可透明接入。

### 2.3 模型基类
- `BaseModel`：提供 `id`、`created_at`、`updated_at` 三个通用字段以及 `as_dict()` 辅助方法，供仓储层在序列化/反序列化时复用。
- 业务模型可继承 `BaseModel` 并扩展字段，后续接入 ORM 时只需补充实际的字段映射。

### 2.4 仓储基类
- `BaseRepository`：接受 `session_factory` 与可选的 `RetryPolicy`，提供 `execute`、`fetch_all`、`fetch_one` 等方法。
- 内置重试逻辑，可捕获临时性异常并按退避策略重新执行，便于在网络抖动或主从切换时保持稳定。
- 默认 `execute` 在成功后提交事务；查询方法自动关闭会话并返回结果列表/单行。

### 2.5 初始化工具
- `DatabaseBootstrapConfig`：描述初始化所需的根目录、基础 schema 脚本、默认配置条目以及迁移目录。
- `initialize_database(engine, config)`：按照配置顺序执行备份目录校验、schema 执行、默认配置播种与迁移应用，并返回 `DatabaseBootstrapResult` 记录执行结果。
- `seed_database(engine, sql_script)`：读取 SQL 文件或文本并按分号切分语句，依次执行建表与初始化脚本。
- `seed_default_config(engine, entries)`：确保 `config` 表中的基础配置项存在，仅对缺失键执行插入操作。
- `ensure_backup_directory(base_dir)`：在项目根目录下确保 `data/db_backups` 存在，可供备份与迁移脚本使用。

### 2.6 迁移管理
- `MigrationConfig`：定义迁移目录与迁移记录表名称，默认迁移记录表为 `schema_migrations`。
- `MigrationManager`：扫描迁移目录下的 `.sql` 文件并按顺序执行缺失迁移，执行完成后写入迁移记录表。
- `generate_migration(message, config)`：根据时间戳与消息生成迁移文件名，并写入默认模板内容，便于快速起草迁移脚本。

## 3. 使用示例

```python
from pathlib import Path

from src.database import (
    BaseRepository,
    DatabaseSettings,
    DatabaseBootstrapConfig,
    MigrationConfig,
    MigrationManager,
    create_async_engine,
    create_session_factory,
    initialize_database,
    generate_migration,
    seed_database,
    seed_default_config,
)

settings = DatabaseSettings(dsn="sqlite:///data/dev.sqlite")
engine = create_async_engine(settings)
session_factory = create_session_factory(engine)

class OrderRepository(BaseRepository):
    pass

repository = OrderRepository(session_factory, settings.retry_policy)

# 初始化数据库（包含 schema、默认配置与迁移）
bootstrap_config = DatabaseBootstrapConfig(
    base_dir=Path("."),
    schema_sql=Path("demo/db.sql"),
    default_config=[
        ("orders.retention_days", "30", "订单保留天数"),
        ("risk.auto_trailing", "true", "默认开启动态风控"),
    ],
    migration_config=MigrationConfig(Path("migrations")),
)
await initialize_database(engine, bootstrap_config)

# 生成迁移脚本
config = MigrationConfig(Path("migrations"))
migration_path = generate_migration("add strategy metadata", config=config)
print("New migration created at", migration_path)

# 应用迁移
manager = MigrationManager(engine, config)
await manager.apply_migrations()
```

## 4. 测试策略
- 单元测试使用 `sqlite+memory://` 驱动验证仓储读写，确保重试逻辑和提交行为正确。
- 初始化测试通过临时 SQL 文件验证脚本解析和执行效果。
- 迁移测试验证迁移脚本的生成与执行流程，确保重复执行时不会二次写入。
- 后续接入 MariaDB 时可替换 `create_async_engine` 底层实现或引入 SQLAlchemy 驱动，并复用相同的仓储接口与测试用例。

## 5. 手动 MariaDB 连接性检查
- 需要验证实际 MariaDB 实例连通性时，可运行 `scripts/check_mariadb_connection.py`。
- 脚本会加载 `.env` 中的 `MARIADB_URL` 并执行一次 `SELECT 1`，将结果打印到控制台，适合在部署前或排障时手动执行。

