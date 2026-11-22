# CPE 实时路测轨迹追踪 v2.0 — 前端补齐与端到端验证

## 本次完成
补齐了缺失的前端主控制器 **`web/js/app.js`**，将自研地图引擎、坐标转换、WebSocket 实时推送
与 REST 控制接口完整串联；并新增 **`tests/test_e2e.py`** 端到端验证离线优先全链路。

## 交付文件
| 文件 | 作用 |
|------|------|
| `web/js/app.js` | 前端主控制器：连接 `/ws`、实例化 MapEngine、绑定控制面板/图例/状态栏/缩放/导入导出/底图源切换/告警与 tooltip |
| `tests/test_e2e.py` | 5 项端到端冒烟测试（页面、地图配置、WS 状态+实时点、历史落库、控制接口） |

## 四项需求落地确认
- **① Light 主题**：`web/css/theme.css` 设计系统 + 零在线依赖，断网渲染一致。
- **② 默认 3 秒刷新**：`collect_interval_sec=3.0`，绝对时刻调度（旧版取模跳帧已消除）。
- **③ 离线可用**：自研 Canvas 引擎 + 后端瓦片代理，断网无白屏；内置 mock 数据源无需设备/外网即可跑通全链路。
- **④ 本地/联网地图切换**：`/api/v1/map/config` 返回瓦片源清单（grid→本地→mbtiles→在线），前端按需 `setSource`，渲染前按底图 CRS 做坐标转换，彻底消除旧版国内部署几百米偏移。

## 验证结果
`pytest tests/test_e2e.py` → **5 passed**。覆盖：首页与静态 `app.js` 可加载、地图配置含网格兜底、
WebSocket 先推 status 再持续推 point、SQLite 落库可被 `/data/history` 查到、`interval`/`pause` 控制生效。

## 测试踩坑（已修复）
- pydantic-settings 环境变量名 = 字段名大写、无 `CPE_` 前缀（`SOURCE_TYPE` 而非 `CPE_SOURCE_TYPE`）。
- 当前 Starlette TestClient 的 `receive_json()` 不支持 `timeout` 参数，需直接阻塞接收并循环兜底。
- 批量落盘按 5s/20 条冲刷，断言历史前需轮询等待。
