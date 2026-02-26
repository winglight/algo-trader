# Backtest Local Runbook

## 1. 生成环境文件

```bash
python scripts/env/generate_backtest_service_env.py --overwrite
python scripts/env/generate_strategy_service_backtest_env.py --overwrite
```

按需编辑：

- `config/backtest_service.env`
- `config/strategy_service_backtest.env`

重点检查：

- Redis 指向主系统同实例，但 DB 为 `8`
- MariaDB 指向主系统同实例，但数据库为 `algo_trader_backtest`

## 2. 初始化回测数据库

```bash
mysql -h <host> -P <port> -u <user> -p < /path/to/public/mariadb_backtest_init.sql
```

## 3. 启动回测容器组

```bash
docker compose -f docker/docker-compose.backtest.yml up -d --build
```

## 4. 健康检查

```bash
curl -sS http://127.0.0.1:8108/healthz
curl -sS http://127.0.0.1:8204/healthz
curl -sS http://127.0.0.1:5188/
```

## 5. 最小联通验证

```bash
curl -sS -X POST http://127.0.0.1:8108/market/subscription/start \
  -H 'Content-Type: application/json' \
  -d '{"source":"strategy","owner_id":"pair-test","symbol":"MNQ","enable_dom":true,"enable_ticker":true,"enable_bars":true}'

curl -sS "http://127.0.0.1:8108/market/bar/latest?symbol=MNQ"
curl -sS "http://127.0.0.1:8108/account/summary"

curl -sS -X POST http://127.0.0.1:8108/backtest/runs \
  -H 'Content-Type: application/json' \
  -d '{"strategy_name":"PairMnqNvda","symbols":["MNQ","NVDA"],"timeframe":"1m","bar_count":240}'

curl -sS http://127.0.0.1:8108/backtest/runs
```

## 6. 隔离检查

Redis:

```bash
redis-cli -h <host> -p <port> -a <password> -n 8 DBSIZE
```

MariaDB:

```sql
SHOW DATABASES LIKE 'algo_trader_backtest';
SELECT COUNT(*) FROM algo_trader_backtest.backtest_orders;
```

## 7. 本地独立前端（非容器）

```bash
./scripts/run/frontend_backtest.sh dev
# open http://127.0.0.1:5188
```
