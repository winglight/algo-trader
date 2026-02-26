# frontend-backtest

独立回测前端（静态页面），默认对接 `http://127.0.0.1:8108`。

## 运行

```bash
./scripts/run/frontend_backtest.sh dev
```

打开：

- `http://127.0.0.1:5188`

## 能力

- 启动回测 run（`POST /backtest/runs`）
- 查看 run 列表与事件（`GET /backtest/runs*`）
- 查看报告（`GET /backtest/runs/{run_id}/report`）
- 多 run 对比（`POST /backtest/compare`）
