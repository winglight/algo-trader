# Parquet 模块设计说明

## 1. 模块目标
- 为历史行情与批量指标提供统一的落盘格式，使用 Parquet 以提高压缩率与查询效率。
- 支持 Hive 风格分区目录，便于按标的、日期等维度进行切片读取。
- 提供简洁的 Schema 定义工具，减少各服务重复描述数据类型的成本。
- 依赖 `pyarrow` 库完成 Parquet 读写，如未安装将在运行时提示。

## 2. 目录结构
```
src/parquet_io/
  __init__.py      # 对外暴露 ensure_schema、ParquetWriter、ParquetReader
  schema.py        # Schema 构造与类型映射
  writer.py        # 批量写入与分区目录管理
  reader.py        # 范围读取与过滤逻辑
```

## 3. 核心组件
### 3.1 ensure_schema
- 接受 `dict[name, type]` 映射并返回 `pyarrow.Schema`。
- 支持 Python 内建类型（`str`、`float`、`int`、`bool`）、常用别名（`"datetime64[us]"` 等）以及直接传入 `pyarrow.DataType`。
- 对不支持的类型抛出 `ValueError`，保证写入前的 Schema 有效性。

### 3.2 ParquetWriter
- 初始化参数：`base_path`、`schema`、`partition_columns`、`file_prefix`。
- `write_batch(records, partition_keys)`：
  - 校验必需的分区键是否齐全，并生成 `column=value` 目录结构。
  - 将 `records` 转换为 PyArrow `Table` 并写入 `file_prefix-00000.parquet` 等序号文件。
- `close()` 用于终止写入，`flush()` 当前实现为空操作，预留后续扩展空间。
- 对空记录抛出 `ValueError`，对关闭后的写入抛出 `RuntimeError`。

### 3.3 ParquetReader
- 初始化参数：`base_path`、`schema`、`symbol_column`、`timestamp_column`。
- `read_range(symbol, start=None, end=None, columns=None)`：
  - 自动识别 Hive 分区并通过 `pyarrow.dataset` 过滤。
  - 可选 `start`/`end` 界定时间窗口，返回满足条件的 `list[dict]`。
  - 当数据集目录不存在时返回空列表。

## 4. 使用建议
- 所有写入前统一调用 `ensure_schema` 确保 Schema 一致，避免字段类型漂移。
- 建议按照 `symbol`、`date` 等字段进行分区，便于快速定位单标的或单日文件。
- 结合数据库或 Redis 管理最近写入批次，实现增量回放与补数流程。
- 将基础数据目录配置在 `.env`（例如 `DATA_DIR`、`PARQUET_BASE_DIR`），并在部署脚本中创建所需目录权限。

## 5. 测试策略
- 单元测试覆盖：
  - 分区目录创建与文件生成。
  - 按时间窗口过滤与多分区数据共存场景。
  - 空目录读取返回空列表。
- 后续可补充性能测试与并发写入场景验证。
