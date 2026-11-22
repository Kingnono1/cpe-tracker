# DEB 路测软件解析计划

## 输入

- 待解析安装包：`vendor/*.deb`
- 目标：识别技术栈、数据链路、地图与渲染方案、存储格式、部署方式，并给出可落地的优化建议。

## 静态解析步骤

1. **包元数据**
   - `dpkg-deb -I`：包名、版本、架构、依赖、维护脚本。
   - `control` / `postinst` / `prerm`：安装时是否创建 udev 规则、用户组、systemd 服务、桌面入口。
2. **文件清单与目录结构**
   - `dpkg-deb -c`：可执行文件、库、QML/前端资源、地图缓存、配置、日志目录。
3. **技术栈识别**
   - ELF `DT_NEEDED` / RPATH / 字符串：Qt、GTK、Electron、Flutter、PyInstaller、Go、Rust。
   - Qt：`libQt6*.so` 版本、`plugins/`、`qml/`、`qt.conf`、`.rcc` 资源。
   - Electron：`resources/app.asar` 与主进程入口。
   - Python：`_internal/`、`.pyc`、打包工具特征。
4. **数据采集链路**
   - 串口/AT 指令、USB 设备 ID、`/dev/tty*`、`dialout` 组、udev 规则。
   - HTTP/Telnet/SSH/DBus 接口、默认 IP、轮询路径。
   - GNSS：NMEA、gpsd、`AT+QGPSLOC`、内置 GPS。
   - 采样率、超时、重连、原始日志留存。
5. **地图与轨迹渲染**
   - 地图引擎：QtLocation、MapLibre、Leaflet、Cesium、百度/高德 SDK。
   - 瓦片源、离线缓存（MBTiles/目录瓦片）、API Key、坐标系（WGS84/GCJ-02/BD-09）。
   - 轨迹对象粒度：逐点对象、分段 polyline、GPU 图层、数据驱动样式。
6. **存储与回放**
   - SQLite/CSV/JSON/自定义二进制；写入频率、事务批量、索引。
   - 是否支持录制回放、断点续测、导出报告。
7. **运行与发布**
   - 启动时间、依赖体积、动态库冲突、桌面环境适配。
   - 崩溃日志、升级机制、许可证与第三方组件。

## 重点评估项

- 采样与 UI 是否在同一线程，是否存在高频刷新导致卡顿。
- 轨迹是否每来一个点就重建整条线，是否有抽稀、分段、批量更新。
- 地图是否强依赖在线瓦片，野外无网时是否可用。
- RSRP/SINR 阈值是否可配置，是否有回滞（hysteresis）避免颜色抖动。
- GPS 漂移与信号采样时间是否对齐，是否过滤异常跳点。
- 数据写入是否逐点 fsync，长时间路测是否会导致数据库膨胀或卡顿。

## 输出物

- `docs/02-deb-findings.md`：包结构、技术栈、数据链路、地图方案、风险点。
- `docs/03-optimization-report.md`：按“采集 / 处理 / 渲染 / 存储 / 部署”分类的优化建议与优先级。
- 如包内包含可复用的协议/配置信息，整理为厂商适配器需求。

## 需要确认的信息

- 该 DEB 是自有产品还是外部参考产品。
- 新软件的目标平台：Windows、Linux，或双平台。
- CPE 型号与可用数据接口：AT 串口、厂商 HTTP API、Telnet/SSH 等。
- 地图要求：在线瓦片、离线瓦片，或两者都要。
