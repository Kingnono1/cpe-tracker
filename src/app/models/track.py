"""核心数据模型：轨迹点。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import CRS

# 从 "-97dBm" / "24 dB" 这类脏字符串里抠出数值
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _coerce_number(v: Any) -> float | None:
    """把设备返回的带单位字符串强制转成数值。

    设备字段形如 "-97dBm"、"24 dB"、""、"--"，直接 int() 会炸。

    Args:
        v: 原始值，可能是 str / int / float / None

    Returns:
        解析出的数值，无法解析时返回 None。
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = _NUM_RE.search(str(v))
    return float(m.group()) if m else None


class TrackPoint(BaseModel):
    """一个路测采样点。

    这是贯穿采集层 -> 存储层 -> 推送层 -> 前端的唯一数据契约。
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    timestamp: datetime = Field(description="采样时刻")
    longitude: float | None = Field(
        default=None, ge=-180, le=180, description="经度；无 GPS 定位时为 None"
    )
    latitude: float | None = Field(
        default=None, ge=-90, le=90, description="纬度；无 GPS 定位时为 None"
    )
    altitude: float | None = Field(default=None, description="海拔（米）")
    pci: int | None = Field(default=None, description="物理小区标识")
    freq: str | None = Field(default=None, description="频点/频段")
    rsrp: float | None = Field(default=None, description="参考信号接收功率 dBm")
    sinr: float | None = Field(default=None, description="信噪比 dB")
    rsrq: float | None = Field(default=None, description="参考信号接收质量 dB")
    rssi: float | None = Field(default=None, description="接收信号强度 dBm")
    accuracy_m: float | None = Field(default=None, description="GPS 定位精度（米）")
    device_sn: str = Field(default="unknown_sn", description="设备序列号")
    device_type: str = Field(default="CPE", description="设备类型")
    crs: CRS = Field(default=CRS.WGS84, description="本点坐标所属坐标系")
    session_id: str = Field(default="", description="本次路测会话 ID")
    valid: bool = Field(default=True, description="GPS/数据合理性检查是否通过")
    gap: bool = Field(default=False, description="是否与前一点断开（暂停/超时/跳点）")

    @field_validator("pci", mode="before")
    @classmethod
    def _parse_pci(cls, v: Any) -> int | None:
        n = _coerce_number(v)
        return int(n) if n is not None else None

    @field_validator("rsrp", "sinr", "rsrq", "rssi", "altitude", "accuracy_m", mode="before")
    @classmethod
    def _parse_metric(cls, v: Any) -> float | None:
        return _coerce_number(v)

    @field_validator("freq", mode="before")
    @classmethod
    def _parse_freq(cls, v: Any) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    def to_csv_row(self) -> list[Any]:
        """导出为 CSV 行，字段顺序与旧版保持一致以便复用历史数据。

        Returns:
            按 CSV_HEADER 顺序排列的值列表。
        """
        return [
            self.timestamp.isoformat(timespec="seconds"),
            f"{self.longitude:.7f}" if self.longitude is not None else "",
            f"{self.latitude:.7f}" if self.latitude is not None else "",
            self.altitude if self.altitude is not None else "",
            self.pci if self.pci is not None else "",
            self.freq or "",
            int(self.rsrp) if self.rsrp is not None else "",
            int(self.sinr) if self.sinr is not None else "",
            self.rsrq if self.rsrq is not None else "",
            self.rssi if self.rssi is not None else "",
            self.accuracy_m if self.accuracy_m is not None else "",
            1 if self.valid else 0,
            1 if self.gap else 0,
            self.session_id,
            self.device_sn or "",
            self.crs.value,
        ]

    def to_wire(self) -> dict[str, Any]:
        """转成推送给前端的精简字典（省带宽，字段名短）。

        Returns:
            可 JSON 序列化的字典。
        """
        return {
            "t": self.timestamp.isoformat(timespec="seconds"),
            "lon": round(self.longitude, 7) if self.longitude is not None else None,
            "lat": round(self.latitude, 7) if self.latitude is not None else None,
            "alt": self.altitude,
            "pci": self.pci,
            "freq": self.freq,
            "rsrp": self.rsrp,
            "sinr": self.sinr,
            "rsrq": self.rsrq,
            "rssi": self.rssi,
            "acc": self.accuracy_m,
            "valid": self.valid,
            "gap": self.gap,
            "sid": self.session_id,
            "sn": self.device_sn,
            "crs": self.crs.value,
        }


CSV_HEADER = [
    "timestamp",
    "longitude",
    "latitude",
    "altitude",
    "pci",
    "freq",
    "rsrp",
    "sinr",
    "rsrq",
    "rssi",
    "accuracy_m",
    "valid",
    "gap",
    "session_id",
    # 以下为 2.13 起新增，用于导出->导入完整还原地图显示（设备/坐标系）
    "device_sn",
    "crs",
]
