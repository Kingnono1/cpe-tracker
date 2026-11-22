# 脚本说明

## 当前使用

| 脚本 | 用途 |
|---|---|
| `build.py` | 一键构建：测试 → PyInstaller → Inno Setup |
| `download_tiles.py` | 批量下载离线瓦片 |
| `link_offline_tiles.sh` | 把在线缓存链接成离线瓦片源 |
| `verify_download.py` | 校验瓦片下载完整性 |
| `fill_gaps.py` | 补齐缺失瓦片 |
| `install_client.sh` | Linux 桌面快捷方式安装 |

## 历史归档

`legacy/` 里是旧版 zip 打包脚本，已被 `build.py` + `packaging/CPE-Tracker.spec`
和 Inno Setup 取代，仅保留作参考。
