# AGENTS.md — 前端

## 技术边界

- 原生 JS + Canvas，不使用框架、不使用 CDN、不引入在线地图 SDK。
- 地图底图只走本地 `/api/v1/tiles/...` 代理。
- 所有资源必须能在断网时加载。

## 轨迹与颜色

- 默认 `status` 模式：RSRP/SINR 阈值来自 `/api/v1/map/config`。
- 轨迹按相邻点对分段着色；段颜色取两端点中较差的质量。
- 以下情况必须断线：`valid=false`、`gap=true`、时间间隔过大、距离过大。
- 不要改回整条线固定蓝色。
- 色阶/图例必须与后端阈值一致。

## 数据字段

后端推送的 wire 字段：

```text
t, lon, lat, alt, pci, freq, rsrp, sinr, rsrq, rssi,
acc, valid, gap, sid, sn, crs
```

不要假设缺失字段一定存在；`null` 要显示为 `—`。

## 性能

- 只在数据/视图变化时重绘；不要在空闲时持续全量重绘。
- 长轨迹优先增量绘制/抽稀，不要为每个点创建 DOM 对象。

## 验证

改完启动 `run_dev.bat`，检查：

1. 开始路测；
2. 红绿轨迹和断线；
3. 结束路测；
4. 导出 CSV 行数与会话点数一致。
