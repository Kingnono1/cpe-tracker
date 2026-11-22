"""坐标转换工具。

支持 WGS84 <-> GCJ02 双向转换，以及 Web 墨卡托瓦片编号计算。

为什么需要双向：旧版只有 WGS84->GCJ02 单向，且直接把 GCJ02 落库，
导致数据一旦入库就再也换不回真实坐标，无法配合 OSM 系离线瓦片使用。
新版统一落 WGS84 原始值，前端按底图坐标系需要再做无损转换。
"""

from __future__ import annotations

import math

# 克拉索夫斯基椭球参数（GCJ02 加密算法使用）
_A = 6378245.0
_EE = 0.00669342162296594323
_PI = math.pi


def _transform_lat(lon: float, lat: float) -> float:
    """GCJ02 纬度偏移分量。"""
    ret = (
        -100.0
        + 2.0 * lon
        + 3.0 * lat
        + 0.2 * lat * lat
        + 0.1 * lon * lat
        + 0.2 * math.sqrt(abs(lon))
    )
    ret += (20.0 * math.sin(6.0 * _PI * lon) + 20.0 * math.sin(2.0 * _PI * lon)) * 2.0 / 3.0
    ret += (20.0 * math.sin(_PI * lat) + 40.0 * math.sin(_PI * lat / 3.0)) * 2.0 / 3.0
    ret += (160.0 * math.sin(_PI * lat / 12.0) + 320.0 * math.sin(_PI * lat / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(lon: float, lat: float) -> float:
    """GCJ02 经度偏移分量。"""
    ret = (
        300.0 + lon + 2.0 * lat + 0.1 * lon * lon + 0.1 * lon * lat + 0.1 * math.sqrt(abs(lon))
    )
    ret += (20.0 * math.sin(6.0 * _PI * lon) + 20.0 * math.sin(2.0 * _PI * lon)) * 2.0 / 3.0
    ret += (20.0 * math.sin(_PI * lon) + 40.0 * math.sin(_PI * lon / 3.0)) * 2.0 / 3.0
    ret += (150.0 * math.sin(_PI * lon / 12.0) + 300.0 * math.sin(_PI * lon / 30.0)) * 2.0 / 3.0
    return ret


def out_of_china(lon: float, lat: float) -> bool:
    """判断坐标是否在中国境外。

    境外不做 GCJ02 偏移（国测局算法只对境内生效）。

    Args:
        lon: 经度
        lat: 纬度

    Returns:
        True 表示境外。
    """
    return not (73.66 < lon < 135.05 and 3.86 < lat < 53.55)


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """WGS84 转 GCJ02（火星坐标）。

    Args:
        lon: WGS84 经度
        lat: WGS84 纬度

    Returns:
        (gcj_lon, gcj_lat) 元组。境外坐标原样返回。
    """
    if out_of_china(lon, lat):
        return lon, lat

    d_lat = _transform_lat(lon - 105.0, lat - 35.0)
    d_lon = _transform_lon(lon - 105.0, lat - 35.0)

    rad_lat = lat / 180.0 * _PI
    magic = math.sin(rad_lat)
    magic = 1 - _EE * magic * magic
    sqrt_magic = math.sqrt(magic)

    d_lat = (d_lat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrt_magic) * _PI)
    d_lon = (d_lon * 180.0) / (_A / sqrt_magic * math.cos(rad_lat) * _PI)

    return lon + d_lon, lat + d_lat


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    """GCJ02 转 WGS84（数值迭代反解）。

    GCJ02 加密不可逆，用不动点迭代逼近。迭代 3 次即可收敛到厘米级，
    远小于 GPS 自身误差。

    Args:
        lon: GCJ02 经度
        lat: GCJ02 纬度

    Returns:
        (wgs_lon, wgs_lat) 元组。境外坐标原样返回。
    """
    if out_of_china(lon, lat):
        return lon, lat

    wgs_lon, wgs_lat = lon, lat
    for _ in range(3):
        tmp_lon, tmp_lat = wgs84_to_gcj02(wgs_lon, wgs_lat)
        wgs_lon += lon - tmp_lon
        wgs_lat += lat - tmp_lat
    return wgs_lon, wgs_lat


def convert(
    lon: float, lat: float, *, src: str, dst: str
) -> tuple[float, float]:
    """按坐标系名称做转换。

    Args:
        lon: 经度
        lat: 纬度
        src: 源坐标系，'wgs84' 或 'gcj02'
        dst: 目标坐标系，'wgs84' 或 'gcj02'

    Returns:
        转换后的 (lon, lat)。

    Raises:
        ValueError: 坐标系名称不支持。
    """
    src, dst = src.lower(), dst.lower()
    valid = {"wgs84", "gcj02"}
    if src not in valid or dst not in valid:
        raise ValueError(f"不支持的坐标系: src={src}, dst={dst}")
    if src == dst:
        return lon, lat
    if src == "wgs84":
        return wgs84_to_gcj02(lon, lat)
    return gcj02_to_wgs84(lon, lat)


# ----------------------------------------------------------------------
# Web 墨卡托 / 瓦片编号
# ----------------------------------------------------------------------
def lonlat_to_tile(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    """经纬度转瓦片行列号（XYZ 方案）。

    Args:
        lon: 经度
        lat: 纬度
        zoom: 缩放级别

    Returns:
        (x, y) 瓦片编号。
    """
    n = 2.0**zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(max(min(lat, 85.05112878), -85.05112878))
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / _PI) / 2.0 * n)
    return max(0, min(int(n) - 1, x)), max(0, min(int(n) - 1, y))


def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """两点间大圆距离（米）。

    用于轨迹里程统计与异常跳点过滤。

    Args:
        lon1: 起点经度
        lat1: 起点纬度
        lon2: 终点经度
        lat2: 终点纬度

    Returns:
        距离，单位米。
    """
    r = 6371008.8  # 地球平均半径
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
