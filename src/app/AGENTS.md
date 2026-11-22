# AGENTS.md — 后端

## 架构

```text
DataSource -> CollectorService -> Broadcaster -> WebSocket
                              -> Queue -> SQLite + CSV
```

## 必须遵守

- `TrackPoint` 是唯一数据契约。新增字段要同步：
  `models/track.py` -> `sqlite_repo.py` schema/migration -> `CSV_HEADER` -> `to_csv_row` -> `to_wire` -> 前端 -> tests。
- 数据源实现 `DataSource` 接口；新厂商放 `services/sources/`，不要在 `collector.py` 里写厂商分支。
- 采集器是数据源生命周期的唯一管理者；API 只调用 `set_interval`、`set_paused`、`switch_source`、`start_session`、`stop_session`。
- 所有 SQLite/文件 IO 通过 `asyncio.to_thread`；不要阻塞事件循环。
- 导出、结束路测、切换 session 前必须 `flush_pending()`，保证最近数据落盘。
- 数据路径只用 `app.paths`，不要硬编码项目目录。
- GPS 跳点保留但标记 `valid=false/gap=true`，不要静默删除。
- 任何运行时异常都不能让采集循环退出；走 `SourceError` + 退避。

## 测试

修改 parser、GPS 过滤、session、CSV/SQLite 时，必须在 `tests/` 增加或更新测试。
