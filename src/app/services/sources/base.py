"""数据源抽象。

把「数据从哪来」和「怎么调度、怎么存、怎么推」彻底解耦。
新增一种设备（比如 Android UE、串口模块）只需实现本接口，
调度器、存储层、前端一行都不用改。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from app.models.track import TrackPoint


class SourceError(Exception):
    """数据源异常。调度器捕获后进入退避重试，不会导致进程退出。"""


class DataSource(ABC):
    """采集数据源接口。"""

    #: 数据源标识，用于状态上报
    name: str = "base"

    @property
    def device_sn(self) -> str:
        """设备序列号。

        Returns:
            序列号字符串，未知时返回 'unknown_sn'。
        """
        return "unknown_sn"

    @abstractmethod
    async def probe(self) -> bool:
        """快速探测数据源是否可用。

        用于启动时的 auto 模式选型，必须是低耗时操作。

        Returns:
            True 表示可用。
        """

    @abstractmethod
    async def open(self) -> None:
        """建立连接/会话。

        Raises:
            SourceError: 连接失败。
        """

    @abstractmethod
    async def read(self) -> TrackPoint | None:
        """读取一个采样点。

        Returns:
            采样点；本轮无有效数据（如 GPS 未定位）时返回 None。

        Raises:
            SourceError: 通信失败，调度器将触发重连。
        """

    @abstractmethod
    async def close(self) -> None:
        """释放资源。必须可重复调用。"""
