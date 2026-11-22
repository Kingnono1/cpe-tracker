"""GPS 与采样点合理性检查。

路测中最常见的数据问题是 GPS 漂移：一个点突然跳到几公里外，再跳回来。
如果直接连线，地图上会出现一条横穿城市的直线，里程也会被严重高估。

这里不追求复杂的卡尔曼滤波，只做最基本的可信度判断：
- 两点距离不能超过“按最大速度推算的距离 + 余量”；
- 有定位精度时，距离也不能超过精度的若干倍；
- 时间间隔过大时保留数据，但标记为 gap，前端据此断线。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.models.track import TrackPoint
from app.utils.coord import haversine_m


@dataclass(frozen=True)
class GpsCheck:
    """一个采样点的检查结果。"""

    valid: bool
    gap: bool
    distance_m: float
    reason: str = ""


def check_point(
    prev: TrackPoint | None,
    cur: TrackPoint,
    *,
    max_speed_kmh: float = 200.0,
    margin_m: float = 30.0,
    max_gap_sec: float = 10.0,
) -> GpsCheck:
    """判断当前点是否可信、是否需要与前一点断开。

    Args:
        prev: 上一个通过检查的点；None 表示本次会话的第一个点。
        cur: 当前点。
        max_speed_kmh: 允许的最大速度。
        margin_m: 距离判定余量，吸收 GPS 抖动。
        max_gap_sec: 相邻点最大时间间隔，超过则断线但仍保留数据。

    Returns:
        GpsCheck(valid, gap, distance_m, reason)。
    """
    if prev is None:
        return GpsCheck(valid=True, gap=False, distance_m=0.0)

    dt = (cur.timestamp - prev.timestamp).total_seconds()
    if dt <= 0:
        # 设备时间精度只有秒时，1 秒内可能出现相同时间戳。
        dt = 1.0

    distance = haversine_m(prev.longitude, prev.latitude, cur.longitude, cur.latitude)

    # 按最大速度推算本段允许距离；1 秒、200km/h 时约 130m。
    speed_mps = max_speed_kmh / 3.6
    allowed = speed_mps * dt * 1.8 + margin_m
    if cur.accuracy_m is not None:
        allowed = max(allowed, cur.accuracy_m * 3.0)

    if distance > allowed:
        return GpsCheck(
            valid=False,
            gap=True,
            distance_m=distance,
            reason=f"GPS 跳点：{distance:.0f}m > 允许 {allowed:.0f}m",
        )

    return GpsCheck(
        valid=True,
        gap=dt > max_gap_sec,
        distance_m=distance,
        reason=f"时间断点 {dt:.0f}s" if dt > max_gap_sec else "",
    )
