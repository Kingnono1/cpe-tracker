"""WebSocket 广播中心。

单点管理所有前端连接，向外提供 broadcast 语义。
慢客户端不会拖垮采集：发送失败直接摘除连接。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import WebSocket

from app.utils.logging import logger


class Broadcaster:
    """WebSocket 连接池与消息广播。"""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    @property
    def client_count(self) -> int:
        """当前连接数。"""
        return len(self._clients)

    async def register(self, ws: WebSocket) -> None:
        """接受并登记一个新连接。

        Args:
            ws: FastAPI WebSocket 实例
        """
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)
        logger.debug(f"WS 客户端接入，当前 {len(self._clients)} 个")

    async def unregister(self, ws: WebSocket) -> None:
        """移除连接。

        Args:
            ws: 要移除的 WebSocket
        """
        async with self._lock:
            self._clients.discard(ws)
        logger.debug(f"WS 客户端断开，剩余 {len(self._clients)} 个")

    async def broadcast(self, message: dict[str, Any]) -> None:
        """向所有客户端推送一条消息。

        发送失败的连接会被自动清理，不影响其他客户端。

        Args:
            message: 可 JSON 序列化的消息体
        """
        if not self._clients:
            return

        payload = json.dumps(message, ensure_ascii=False, default=str)
        async with self._lock:
            targets = list(self._clients)

        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_text(payload)
            except Exception:  # noqa: BLE001 - 客户端异常一律视为断开
                dead.append(ws)

        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)
            logger.debug(f"清理 {len(dead)} 个失效 WS 连接")

    async def send_point(self, point: dict[str, Any]) -> None:
        """推送一个轨迹点。

        Args:
            point: wire 格式的点数据
        """
        await self.broadcast({"type": "point", "data": point})

    async def send_status(self, status: dict[str, Any]) -> None:
        """推送采集器状态。

        Args:
            status: 状态字典
        """
        await self.broadcast({"type": "status", "data": status})

    async def send_system(self, level: str, msg: str) -> None:
        """推送系统提示（前端据此弹告警条）。

        Args:
            level: 'info' | 'warning' | 'error'
            msg: 提示文本
        """
        await self.broadcast({"type": "system", "level": level, "msg": msg})
