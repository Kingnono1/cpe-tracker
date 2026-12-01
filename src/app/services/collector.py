"""采集调度器。

相比旧版「1 秒轮询 + 取模跳帧」的方案，这里改为绝对时刻推进的精确定时：

    next_at += interval
    await sleep(next_at - now)

好处有三：
1. 间隔精确，不会因每轮处理耗时累积漂移（旧版跑一小时能偏出几十秒）。
2. 空闲时真正休眠，不做无谓的空转唤醒。
3. 间隔可在运行时热更新，立即生效。

存储走独立的批量写入协程，采集循环只管往队列里塞，磁盘卡顿不阻塞采集。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime

from app.config import CRS, MapMode, Settings, SourceType
from app.models.track import TrackPoint
from app.repositories.csv_repo import CSVRepository
from app.repositories.sqlite_repo import SQLiteRepository
from app.schemas.api import CollectorStatus
from app.services.broadcaster import Broadcaster
from app.services.geo_filter import check_point
from app.services.sources.base import DataSource, SourceError
from app.services.sources.cpe import CPESource
from app.services.sources.dual_cpe import DualCPESource
from app.services.sources.mock import MockSource
from app.utils.coord import convert
from app.utils.logging import logger

_FLUSH_BATCH = 20
"""批量落盘的条数阈值。"""

_FLUSH_INTERVAL = 1.0
"""批量落盘的时间阈值（秒），保证低速采集时数据也能及时持久化。"""


class CollectorService:
    """采集生命周期与调度的唯一管理者。"""

    def __init__(
        self,
        settings: Settings,
        broadcaster: Broadcaster,
        repo: SQLiteRepository,
    ) -> None:
        """初始化调度器。

        Args:
            settings: 全局配置
            broadcaster: WebSocket 广播中心
            repo: SQLite 仓储
        """
        self._s = settings
        self._bc = broadcaster
        self._repo = repo
        self._csv: CSVRepository | None = None

        self._source: DataSource | None = None
        self._source_type: SourceType = settings.source_type
        self._interval = settings.collect_interval_sec
        self._paused = not settings.collect_enabled_on_start

        self._task: asyncio.Task | None = None
        self._writer_task: asyncio.Task | None = None
        self._queue: asyncio.Queue[TrackPoint] = asyncio.Queue(maxsize=1000)
        self._interval_changed = asyncio.Event()
        self._write_buf: list[TrackPoint] = []
        self._buf_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()

        self._healthy = False
        self._last_error: str | None = None
        self._total = 0
        self._last_point_at: str | None = None

        # 路测会话：每次开始/切换数据源生成一个新 ID，导出时按它隔离数据。
        self._session_id: str = ""
        self._session_name: str = ""
        self._session_started_at: datetime | None = None
        self._session_points: int = 0
        self._session_active: bool = False
        self._last_valid: TrackPoint | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """启动采集与写入协程。"""
        if self._task is not None:
            return
        # 默认待机：没有「开始路测」就不建会话、不读设备。
        # 只有显式打开 collect_enabled_on_start 时才自动开一次会话。
        if not self._paused and not self._session_id:
            self._rotate_session("启动自动采集")
        else:
            self._session_active = False
        self._writer_task = asyncio.create_task(self._writer_loop(), name="writer")
        self._task = asyncio.create_task(self._collect_loop(), name="collector")
        logger.info(f"采集调度器启动，间隔 {self._interval}s")

    async def stop(self) -> None:
        """优雅停止：取消协程、冲刷缓冲、关闭数据源。"""
        for t in (self._task, self._writer_task):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        self._task = self._writer_task = None

        await self._drain_queue()
        if self._source is not None:
            await self._source.close()
            self._source = None
        self._csv = None
        logger.info("采集调度器已停止")

    # ------------------------------------------------------------------
    # 路测会话
    # ------------------------------------------------------------------
    @staticmethod
    def _new_session_id() -> str:
        """生成一个可读且唯一的会话 ID。"""
        return datetime.now().strftime("%Y%m%d-%H%M%S-%f")

    def _rotate_session(self, name: str = "") -> None:
        """切换到新会话，不广播、不改变采集开关。"""
        self._session_id = self._new_session_id()
        self._session_name = name or f"路测 {datetime.now():%Y-%m-%d %H:%M:%S}"
        self._session_started_at = datetime.now()
        self._session_points = 0
        self._session_active = True
        self._last_valid = None
        self._csv = None
        logger.info(f"路测会话开始：{self._session_name}（{self._session_id}）")

    def _ensure_csv(self) -> None:
        """确保当前会话有对应的 CSV 文件。"""
        if self._csv is not None:
            return
        if self._s.csv_enabled and self._source is not None and self._session_id:
            self._csv = CSVRepository(
                self._s.data_dir, self._source.device_sn, self._session_id
            )

    def current_session(self) -> dict[str, object]:
        """当前会话状态，供 API 返回。"""
        return {
            "id": self._session_id,
            "name": self._session_name,
            "started_at": (
                self._session_started_at.isoformat(timespec="seconds")
                if self._session_started_at
                else None
            ),
            "active": self._session_active,
            "paused": self._paused,
            "points": self._session_points,
        }

    async def start_session(self, name: str = "") -> dict[str, object]:
        """开始一次新路测：新 ID、新 CSV、恢复采集。"""
        # 先保住上一会话还没落盘的点，再切换 ID
        await self.flush_pending()
        self._rotate_session(name)
        self._paused = False
        self._interval_changed.set()
        self._ensure_csv()
        await self._bc.send_system("info", f"开始路测：{self._session_name}")
        await self._bc.send_status(self.status().model_dump(mode="json"))
        return self.current_session()

    async def stop_session(self) -> dict[str, object]:
        """结束当前路测：暂停采集并关闭当前 CSV 会话。"""
        self._paused = True
        self._session_active = False
        await self.flush_pending()
        self._csv = None
        self._interval_changed.set()
        await self._bc.send_system("info", f"路测已结束：{self._session_name}")
        await self._bc.send_status(self.status().model_dump(mode="json"))
        return self.current_session()

    # ------------------------------------------------------------------
    # 数据源选型
    # ------------------------------------------------------------------
    def _build_source(self, kind: SourceType) -> DataSource:
        """按类型构造数据源实例。

        Args:
            kind: 数据源类型（不接受 AUTO，需先解析）

        Returns:
            数据源实例。
        """
        if kind is SourceType.MOCK:
            return MockSource()
        if kind is SourceType.DUAL_CPE:
            return DualCPESource(self._s)
        return CPESource(self._s)

    async def _resolve_source(self) -> DataSource:
        """解析并建立数据源，AUTO 模式下自动降级。

        Returns:
            已 open 的数据源。

        Raises:
            SourceError: 指定为 CPE 且连接失败。
        """
        if self._source_type is SourceType.AUTO:
            cpe = CPESource(self._s)
            if await cpe.probe():
                try:
                    await cpe.open()
                    self._effective = SourceType.CPE
                    return cpe
                except SourceError as e:
                    # 设备明明在线却登录不上，和"没插设备"是两码事，提示必须区分开，
                    # 否则用户会去查网线而不是去查密码配置。
                    logger.error(
                        f"CPE 设备 @ {self._s.cpe_host} 可达但登录失败，降级到模拟数据源: {e}"
                    )
                    await cpe.close()
                    notice = f"CPE 设备已连接但登录失败（{e}），已临时切换为模拟数据源"
            else:
                logger.warning(f"未探测到 CPE 设备 @ {self._s.cpe_host}，降级到模拟数据源")
                notice = f"未检测到 CPE 设备 @ {self._s.cpe_host}，已切换为模拟数据源"
            src = MockSource()
            await src.open()
            self._effective = SourceType.MOCK
            await self._bc.send_system("warning", notice)
            return src

        src = self._build_source(self._source_type)
        await src.open()
        self._effective = self._source_type
        return src

    async def switch_source(self, kind: SourceType) -> None:
        """运行时切换数据源。

        Args:
            kind: 目标数据源类型
        """
        logger.info(f"切换数据源: {self._source_type} -> {kind}")
        await self.flush_pending()
        self._source_type = kind
        if self._source is not None:
            await self._source.close()
            self._source = None
        self._healthy = False
        if kind is not SourceType.AUTO:
            self._effective = kind
        # 切换数据源 = 换设备，结束当前路测会话（已采集的点仍在数据库里，导出不丢）。
        # 否则 session_active 保持 true，前端「开始路测」按钮一直被禁用，用户切源后
        # 无法重新开始路测，表现为「切换后运行不了」。
        self._paused = True
        self._session_active = False
        self._csv = None
        # 只重置跳点基线，避免新设备的第一个点和旧设备末点做速度校验被误标。
        self._last_valid = None
        self._interval_changed.set()  # 打断当前休眠，立即重连
        await self._bc.send_status(self.status().model_dump(mode="json"))

    @property
    def source_type(self) -> SourceType:
        """当前设定的数据源类型（未解析 AUTO 前的原始值）。"""
        return self._source_type

    async def apply_cpe_settings(
        self,
        *,
        host: str,
        username: str,
        password_enc: str | None = None,
    ) -> None:
        """热更新 CPE 连接参数，并强制按新参数重建数据源。

        settings 是进程内共享单例，``CPESource`` 每次建连都现读字段，所以改完
        字段后把当前连接关掉、切到 CPE 源即可，无需重启服务。

        Args:
            host: 设备 IP 或主机名
            username: 登录用户名
            password_enc: 新的密码（明文）；None 表示沿用已保存的密码
        """
        self._s.cpe_host = host
        self._s.cpe_username = username
        if password_enc:
            self._s.cpe_password_enc = password_enc

        # 连接主 CPE 后保持当前数据源类型：用户若已选「双 CPE」，
        # 只更新主 CPE 参数并重建源，不把 dual_cpe 硬切成单 cpe。
        # 仅当当前是 auto / mock 等非 CPE 类型时，才切到 CPE。
        cur = self._source_type
        keep_dual = cur is SourceType.DUAL_CPE
        self._s.source_type = SourceType.DUAL_CPE if keep_dual else SourceType.CPE

        logger.info(
            f"CPE 参数已更新 -> {host}（user={username}），"
            f"数据源保持 {self._s.source_type.value}，重建数据源"
        )
        await self.flush_pending()
        self._source_type = SourceType.DUAL_CPE if keep_dual else SourceType.CPE
        if self._source is not None:
            await self._source.close()
            self._source = None
        self._healthy = False
        self._last_error = None
        # 连接设备不新开路测会话：否则已采集的点留在旧会话里，
        # 导出 CSV/KML 时看起来就像「数据归零」。
        self._last_valid = None
        self._interval_changed.set()
        await self._bc.send_status(self.status().model_dump(mode="json"))

    async def apply_cpe2_settings(
        self,
        *,
        host: str,
        username: str,
        password_enc: str | None = None,
    ) -> None:
        """热更新从 CPE 连接参数，并重建运行中的数据源。

        双 CPE 模式下，从 CPE 的地址/凭据在 ``DualCPESource`` 构造时读入，
        运行中换从 CPE 若只改 ``settings.cpe2_*`` 而不重建源，采集循环仍会
        用旧的 ``_secondary`` 源连旧 IP，表现就是「换了从 CPE 却一直报旧地址错误」。
        这里改完字段后关闭并置空当前源，由采集循环按新参数重建。

        Args:
            host: 从 CPE 设备 IP 或主机名
            username: 从 CPE 登录用户名
            password_enc: 新的从 CPE 密码（明文）；None 表示沿用已保存的密码
        """
        self._s.cpe2_host = host
        self._s.cpe2_username = username
        if password_enc:
            self._s.cpe2_password_enc = password_enc

        # 换从 CPE 不新开路测会话（已采的点仍属本次路测，导出不归零）。
        await self.flush_pending()
        if self._source is not None:
            await self._source.close()
            self._source = None
        self._healthy = False
        self._last_error = None
        self._last_valid = None
        self._interval_changed.set()
        await self._bc.send_status(self.status().model_dump(mode="json"))

    # ------------------------------------------------------------------
    # 控制
    # ------------------------------------------------------------------
    def set_interval(self, seconds: float) -> None:
        """热更新采集间隔，立即生效。

        Args:
            seconds: 新间隔（秒）
        """
        self._interval = max(0.5, min(3600.0, float(seconds)))
        self._interval_changed.set()
        logger.info(f"采集间隔已更新为 {self._interval}s")

    def set_paused(self, paused: bool) -> None:
        """暂停或恢复采集。

        Args:
            paused: True 暂停
        """
        self._paused = paused
        self._interval_changed.set()
        logger.info("采集已暂停" if paused else "采集已恢复")

    def status(self) -> CollectorStatus:
        """当前运行状态快照。

        Returns:
            CollectorStatus 实例。
        """
        return CollectorStatus(
            running=self._task is not None and not self._task.done(),
            paused=self._paused,
            interval_sec=self._interval,
            source=getattr(self, "_effective", self._source_type),
            source_healthy=self._healthy,
            last_error=self._last_error,
            device_sn=self._source.device_sn if self._source else "unknown_sn",
            total_points=self._total,
            last_point_at=self._last_point_at,
            session_id=self._session_id,
            session_name=self._session_name,
            session_started_at=(
                self._session_started_at.isoformat(timespec="seconds")
                if self._session_started_at
                else None
            ),
            session_points=self._session_points,
            session_active=self._session_active,
            gps_no_fix_streak=(
                self._source.gps_no_fix_streak
                if isinstance(self._source, (CPESource, DualCPESource))
                else 0
            ),
            dual=(
                self._source.secondary_status
                if isinstance(self._source, DualCPESource)
                else None
            ),
        )

    # ------------------------------------------------------------------
    # 采集主循环
    # ------------------------------------------------------------------
    async def _sleep_until(self, deadline: float) -> None:
        """休眠到指定单调时刻，期间可被间隔变更打断。

        Args:
            deadline: time.monotonic() 时间轴上的目标时刻
        """
        remain = deadline - time.monotonic()
        if remain <= 0:
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._interval_changed.wait(), timeout=remain)
        self._interval_changed.clear()

    async def _collect_loop(self) -> None:
        """采集主循环。"""
        fail_streak = 0
        next_at = time.monotonic()

        while True:
            try:
                if self._paused:
                    await self._sleep_until(time.monotonic() + 0.5)
                    next_at = time.monotonic()
                    continue

                # 数据源未就绪则先建连
                if self._source is None:
                    try:
                        self._source = await self._resolve_source()
                        self._healthy = True
                        self._last_error = None
                        fail_streak = 0
                        await self._on_source_ready()
                    except SourceError as e:
                        fail_streak += 1
                        await self._on_failure(str(e), fail_streak)
                        await self._sleep_until(time.monotonic() + self._backoff(fail_streak))
                        continue

                point = await self._source.read()

                if not self._healthy:
                    self._healthy = True
                    self._last_error = None
                    await self._bc.send_system("info", "数据源已恢复")
                fail_streak = 0

                if point is not None:
                    await self._handle_point(point)
                else:
                    await self._notify_no_fix()

            except SourceError as e:
                fail_streak += 1
                self._healthy = False
                await self._on_failure(str(e), fail_streak)
                if self._source is not None:
                    await self._source.close()
                    self._source = None
                await self._sleep_until(time.monotonic() + self._backoff(fail_streak))
                next_at = time.monotonic()
                continue

            except asyncio.CancelledError:
                raise

            except Exception as e:  # noqa: BLE001 - 兜底，任何异常都不能让循环退出
                fail_streak += 1
                self._healthy = False
                logger.exception(f"采集循环未预期异常: {e}")
                await self._on_failure(str(e), fail_streak)
                await self._sleep_until(time.monotonic() + self._backoff(fail_streak))
                next_at = time.monotonic()
                continue

            # 绝对时刻推进，避免累积漂移
            next_at += self._interval
            now = time.monotonic()
            if next_at < now:  # 单轮耗时超过间隔，重新对齐
                next_at = now + self._interval
            await self._sleep_until(next_at)

    def _backoff(self, streak: int) -> float:
        """计算失败退避时长。

        Args:
            streak: 连续失败次数

        Returns:
            退避秒数，指数增长并封顶。
        """
        return min(self._interval * (2 ** min(streak, 6)), self._s.retry_backoff_max_sec)

    async def _on_source_ready(self) -> None:
        """数据源建立后的初始化：开 CSV 会话、广播状态。"""
        assert self._source is not None
        self._ensure_csv()
        await self._bc.send_system("info", f"数据源已连接（{self._source.name}）")
        await self._bc.send_status(self.status().model_dump(mode="json"))

    async def _on_failure(self, err: str, streak: int) -> None:
        """失败处理：记录并广播。

        Args:
            err: 错误描述
            streak: 连续失败次数
        """
        self._last_error = err
        logger.error(f"采集失败（第 {streak} 次）: {err}")
        # 只在首次失败时弹告警，避免刷屏
        if streak == 1:
            await self._bc.send_system("error", f"数据源异常：{err}")
        await self._bc.send_status(self.status().model_dump(mode="json"))

    async def _notify_no_fix(self) -> None:
        """GPS 未定位时的对外提示。

        设备明明连着却一直拿不到坐标，最容易被误判成「程序坏了」。
        这里周期性向前端推一条告警，提醒用户检查 GPS 天线。

        提示节奏与 CPESource 内部的日志节奏保持一致（首次 + 每
        ``cpe_gps_notice_every`` 轮），避免每 3 秒刷一条。只有 CPE 源才有
        「GPS 未定位返回 None」的语义，mock 源不会走到这里，故直接短路。
        """
        # 仅 CPE 源存在 GPS 未定位的概念；其它源不会返回 None
        if not isinstance(self._source, (CPESource, DualCPESource)):
            return
        streak = self._source.gps_no_fix_streak
        if streak <= 0:
            return
        every = self._s.cpe_gps_notice_every
        # 与源内 [cpegps] 日志同触发条件：首轮 + 每 N 轮
        if streak == 1 or streak % every == 0:
            await self._bc.send_system(
                "warning",
                f"设备已连接（{self._source.device_sn}）但 GPS 尚未定位，已连续 "
                f"{streak} 次；请确认 GPS 天线已接好并处于露天环境",
            )
            # 同步推一次状态：让前端徽标/面板能显示「等待 GPS 定位」，
            # 否则用户只看到「已连接」，会误以为程序不采集。
            await self._bc.send_status(self.status().model_dump(mode="json"))

    async def _handle_point(self, point: TrackPoint) -> None:
        """处理一个采集点：坐标归一 -> 推送 -> 入队落盘。

        无 GPS 的点（经纬度为 None）只记录信号指标，不做坐标转换与跳点
        检查，也不更新跳点基线。

        Args:
            point: 原始采样点
        """
        # 无坐标：仅记录信号，跳过坐标相关处理
        has_coord = point.longitude is not None and point.latitude is not None

        if has_coord:
            # 统一转换到配置的落库坐标系
            if point.crs != self._s.store_crs:
                lon, lat = convert(
                    point.longitude, point.latitude, src=point.crs.value, dst=self._s.store_crs.value
                )
                point = point.model_copy(
                    update={"longitude": lon, "latitude": lat, "crs": CRS(self._s.store_crs)}
                )

            # GPS 跳点/时间断点检查。坏点保留但标记 valid=0，便于事后复盘。
            check = check_point(
                self._last_valid,
                point,
                max_speed_kmh=self._s.gps_max_speed_kmh,
                margin_m=self._s.gps_jump_margin_m,
                max_gap_sec=self._s.gps_max_gap_sec,
            )
            point = point.model_copy(
                update={
                    "session_id": self._session_id,
                    "valid": check.valid,
                    "gap": check.gap,
                }
            )
            if check.valid:
                self._last_valid = point
            elif check.reason:
                logger.warning(f"丢弃/标记异常点：{check.reason}")
        else:
            # 无坐标：直接标记为有效信号采样（坐标缺失不参与跳点判定）
            point = point.model_copy(update={"session_id": self._session_id})

        self._total += 1
        self._session_points += 1
        self._last_point_at = point.timestamp.isoformat(timespec="seconds")

        await self._bc.send_point(point.to_wire())

        try:
            self._queue.put_nowait(point)
        except asyncio.QueueFull:
            logger.warning("写入队列已满，丢弃最旧数据")
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
                self._queue.put_nowait(point)

    # ------------------------------------------------------------------
    # 批量写入
    # ------------------------------------------------------------------
    async def _writer_loop(self) -> None:
        """批量落盘协程：攒够 N 条或等够 T 秒就刷一次。"""
        last_flush = time.monotonic()

        while True:
            try:
                timeout = max(0.1, _FLUSH_INTERVAL - (time.monotonic() - last_flush))
                try:
                    p = await asyncio.wait_for(self._queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    p = None

                buf: list[TrackPoint] = []
                async with self._buf_lock:
                    if p is not None:
                        self._write_buf.append(p)
                    due = len(self._write_buf) >= _FLUSH_BATCH or (
                        self._write_buf
                        and time.monotonic() - last_flush >= _FLUSH_INTERVAL
                    )
                    if due:
                        buf = self._write_buf
                        self._write_buf = []

                if buf:
                    async with self._flush_lock:
                        await self._flush(buf)
                    last_flush = time.monotonic()

            except asyncio.CancelledError:
                async with self._buf_lock:
                    buf = self._write_buf
                    self._write_buf = []
                if buf:
                    async with self._flush_lock:
                        await self._flush(buf)
                raise
            except Exception as e:  # noqa: BLE001
                logger.exception(f"写入协程异常: {e}")
                async with self._buf_lock:
                    self._write_buf = []
                last_flush = time.monotonic()

    async def flush_pending(self) -> None:
        """把队列与写缓冲里的点立即落盘。

        导出前必须调用，否则最近 1~5 秒的数据可能还在内存里。
        """
        for _ in range(3):
            extra: list[TrackPoint] = []
            while not self._queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    extra.append(self._queue.get_nowait())

            async with self._buf_lock:
                buf = self._write_buf + extra
                self._write_buf = []

            if buf:
                async with self._flush_lock:
                    await self._flush(buf)

            # 给写入协程一个机会处理“已取出但还没放进缓冲”的点
            await asyncio.sleep(0.05)
            async with self._buf_lock:
                if not self._write_buf and self._queue.empty():
                    return

    async def _flush(self, points: list[TrackPoint]) -> None:
        """把缓冲写入 SQLite 与 CSV。

        Args:
            points: 待落盘的点
        """
        if not points:
            return
        await self._repo.insert_many(points)
        if self._csv is not None:
            await self._csv.append_many(points)
        logger.debug(f"已落盘 {len(points)} 点")

    async def _drain_queue(self) -> None:
        """停止时冲刷队列残留数据。"""
        rest: list[TrackPoint] = []
        while not self._queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                rest.append(self._queue.get_nowait())
        if rest:
            await self._flush(rest)


def default_map_mode(settings: Settings, online: bool, has_local: bool = True) -> MapMode:
    """根据外网可用性与本地瓦片存量决定默认地图模式。

    双向智能降级，保证「任何环境下都尽量有底图」：

    - 配置 online 但断网 -> 有本地包降 offline，否则降 grid
    - 配置 offline 但没有任何本地瓦片包 -> 有网就用 online，没网才落 grid

    第二条是关键：默认离线优先，但用户往往没有预置瓦片包，
    此时若死守 offline 就只剩空网格，容易被误认为「地图坏了」。

    Args:
        settings: 全局配置
        online: 外网是否可达
        has_local: 是否存在可用的本地瓦片源（目录瓦片或 mbtiles）

    Returns:
        实际生效的地图模式。
    """
    want = settings.map_default_mode

    if want is MapMode.ONLINE:
        if online:
            return MapMode.ONLINE
        return MapMode.OFFLINE if has_local else MapMode.GRID

    if want is MapMode.OFFLINE:
        if has_local:
            return MapMode.OFFLINE
        # 没有本地瓦片包时，有网就别让用户对着空网格发呆
        return MapMode.ONLINE if online else MapMode.GRID

    return want  # GRID：用户显式要求无底图，尊重原样


def utcnow_iso() -> str:
    """当前时间的 ISO 字符串。

    Returns:
        秒精度的 ISO 8601 字符串。
    """
    return datetime.now().isoformat(timespec="seconds")
