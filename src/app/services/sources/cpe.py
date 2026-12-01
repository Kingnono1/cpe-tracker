"""CPE 设备数据源（HTTP 轮询）。

相比旧版的改进：
- requests 同步阻塞 -> httpx 异步，GPS 与 LTE 两个接口并发抓取，单轮耗时减半。
- 会话失效自动重新登录，不再靠外层 while 循环反复试探。
- 所有异常收敛为 SourceError，由调度器统一做指数退避。
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime

import httpx

from app.config import CRS, GPS_PATTERN, Settings
from app.models.track import TrackPoint
from app.services.sources.base import DataSource, SourceError
from app.utils.crypto import encrypt_password
from app.utils.logging import logger

_SESSION_COOKIE = "-goahead-session-"
_SN_RE = re.compile(r'<tr id="tr_Serialno">.*?<td>(.*?)</td>', re.S)


class CPESource(DataSource):
    """对接 BetterLTE 系列 CPE 的 Web 接口。"""

    name = "cpe"

    def __init__(
        self,
        settings: Settings,
        *,
        host: str | None = None,
        username: str | None = None,
        password_enc: str | None = None,
    ) -> None:
        """初始化。

        Args:
            settings: 全局配置，提供设备地址与接口路径。
            host: 覆盖 settings.cpe_host（从 CPE 场景用）
            username: 覆盖 settings.cpe_username
            password_enc: 覆盖 settings.cpe_password_enc
        """
        self._s = settings
        # 双 CPE 场景：从 CPE 用不同地址/凭据，但复用主 CPE 的接口路径
        self._host = host or settings.cpe_host
        self._username = username if username is not None else settings.cpe_username
        self._password_enc = (
            password_enc if password_enc is not None else settings.cpe_password_enc
        )
        self._client: httpx.AsyncClient | None = None
        self._sn = "unknown_sn"
        self._no_fix_streak = 0  # GPS 连续未定位次数，用于对外提示
        # 数据停滞检测：设备掉线/死机时常把最后一次成功响应缓存住，
        # 每轮都吐完全相同的数据，落库就变成「同一坐标重复保存」。
        self._last_fingerprint: str | None = None
        self._stale_streak = 0

    @property
    def host(self) -> str:
        """本实例实际连接的设备 IP。"""
        return self._host

    @property
    def base_url(self) -> str:
        """本实例的根 URL。"""
        return f"http://{self._host}"

    @property
    def referer(self) -> str:
        """本实例的 Referer。"""
        return f"{self.base_url}{self._s.cpe_sys_path}"

    @property
    def device_sn(self) -> str:
        """设备序列号，登录后才有真实值。"""
        return self._sn

    @property
    def gps_no_fix_streak(self) -> int:
        """GPS 连续未定位的采集轮次数，0 表示已定位。"""
        return self._no_fix_streak

    def _new_client(self) -> httpx.AsyncClient:
        """创建带默认请求头的 HTTP 客户端。

        注意 ``trust_env=False``：设备在本机网段（192.168.x.x），而系统/终端里
        常配着 HTTP_PROXY 指向公司代理。httpx 默认读环境变量，请求会被代理接走，
        表现为 404 / ReadError / 502，极易误判成「设备坏了」。内网设备一律直连。
        """
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self._s.cpe_timeout,
            follow_redirects=True,
            trust_env=False,
            headers={
                "User-Agent": "Mozilla/5.0",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": self.referer,
            },
        )

    async def probe(self) -> bool:
        """探测设备是否在线。

        只做一次短超时的 TCP+HTTP 触碰，不登录，用于 auto 模式选型。

        Returns:
            True 表示设备可达。
        """
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self._s.cpe_probe_timeout,
                trust_env=False,
            ) as c:
                r = await c.get("/", follow_redirects=True)
                return r.status_code < 500
        except Exception as e:  # noqa: BLE001
            logger.debug(f"CPE 探测失败: {e}")
            return False

    async def open(self) -> None:
        """建立会话并登录，随后获取设备 SN。

        Raises:
            SourceError: 登录失败或设备不可达。
        """
        await self.close()
        self._client = self._new_client()
        await self._login()
        self._sn = await self._fetch_sn()

    async def _login(self) -> None:
        """执行登录，校验会话 Cookie。

        全过程打 ``[cpelogin]`` 日志：请求地址、表单字段、HTTP 状态、重定向链、
        Cookie 收取情况。登录失败时给出可操作的排查结论，而不是一句笼统报错。

        Raises:
            SourceError: 密码未配置、请求失败或未拿到会话 Cookie。
        """
        assert self._client is not None
        url = f"{self.base_url}{self._s.cpe_login_path}"
        pwd = self._password_enc.strip()

        logger.info(
            f"[cpelogin] 开始登录 {url} | user={self._username} "
            f"| 密码长度={len(pwd)} | 超时={self._s.cpe_login_timeout}s"
        )

        # 前置拦截：空密码是最高频的失败原因，提前给出可操作提示，不浪费一次请求
        if not pwd:
            raise SourceError(
                "未配置 CPE 登录密码（CPE_PASSWORD 为空）。"
                "请在界面「CPE 连接」里填写设备登录密码（浏览器登录设备用的那个明文密码）。"
            )

        # 登录策略：优先明文提交（与浏览器登录页一致），失败再回退密文提交。
        # 不同固件的登录页对 encrypted 字段的接受程度不同，双保险最稳妥。
        attempts = [
            ("false", pwd, "明文"),
        ]
        try:
            attempts.append(("true", encrypt_password(pwd), "密文"))
        except Exception as e:  # noqa: BLE001 - 加密失败不应阻断明文尝试
            logger.warning(f"[cpelogin] 密文兜底准备失败（忽略，仍可走明文）: {e}")

        last_reason = ""
        for encrypted_flag, pass_value, label in attempts:
            payload = {
                "_csrf": "",
                "language": "zhcn",
                "encrypted": encrypted_flag,
                "betterlte_login_user": self._username,
                "betterlte_login_pass": pass_value,
                "submit": "提 交",
            }
            logger.debug(
                f"[cpelogin] 尝试{label}登录 | Referer={self.referer} | 字段={list(payload)}"
            )

            t0 = time.perf_counter()
            try:
                r = await self._client.post(
                    self._s.cpe_login_path,
                    data=payload,
                    timeout=self._s.cpe_login_timeout,
                )
            except httpx.HTTPError as e:
                ms = (time.perf_counter() - t0) * 1000
                logger.error(
                    f"[cpelogin] ✗ {label}登录请求异常 {ms:.0f}ms — {type(e).__name__}: {e}"
                )
                raise SourceError(
                    f"登录请求失败（{type(e).__name__}）: {e}；"
                    f"请确认本机与 {self._host} 在同一网段且设备 Web 服务正常"
                ) from e

            ms = (time.perf_counter() - t0) * 1000
            chain = " -> ".join(str(h.status_code) for h in r.history) or "无"
            logger.info(
                f"[cpelogin] {label}登录 HTTP {r.status_code} {ms:.0f}ms | "
                f"重定向链=[{chain}] | 落地={r.url}"
            )

            names = list(self._client.cookies.keys())
            logger.info(f"[cpelogin] {label}登录 收到 Cookie: {names or '无'}")

            if _SESSION_COOKIE in self._client.cookies:
                logger.success(f"[cpelogin] ✓ {label}登录成功 @ {self._host}（{ms:.0f}ms）")
                return

            last_reason = self._diagnose_login_failure(r)
            logger.warning(f"[cpelogin] {label}登录未成功 — {last_reason}")

        logger.error(f"[cpelogin] ✗ 登录失败（明文+密文均未成功）— {last_reason}")
        raise SourceError(f"登录失败：{last_reason}")

    def _diagnose_login_failure(self, r: httpx.Response) -> str:
        """根据登录响应推断失败原因。

        Args:
            r: 登录请求的响应

        Returns:
            一句可操作的失败原因描述。
        """
        if r.status_code >= 500:
            return f"设备返回 HTTP {r.status_code}，设备侧 Web 服务异常"
        if r.status_code == 404:
            return f"登录接口 404，路径 {self._s.cpe_login_path} 与当前固件不符"
        if r.status_code >= 400:
            return f"设备拒绝请求 HTTP {r.status_code}"
        body = r.text
        # 未跳转到主页 = 设备把我们留在登录页，通常就是凭据不对
        if not r.history:
            return (
                "未发生重定向且无会话 Cookie，设备仍停留在登录页——"
                "账号或密码可能不正确"
            )
        if "UserLogin" in str(r.url) or "login" in str(r.url).lower():
            return "被重定向回登录页，账号或密码不正确"
        if any(k in body for k in ("密码错误", "用户名或密码", "incorrect", "invalid")):
            return "设备明确提示凭据错误，请核对账号和密码"
        return (
            "HTTP 正常但未下发会话 Cookie，可能设备已达最大登录会话数"
            "（请退出设备 Web 页面其他登录，或重启设备后重试）"
        )

    async def _fetch_sn(self) -> str:
        """抓取设备序列号。

        Returns:
            序列号；抓取失败返回 'unknown_sn'（不阻断采集）。
        """
        assert self._client is not None
        try:
            r = await self._client.get(self._s.cpe_sys_path)
            r.raise_for_status()
            if m := _SN_RE.search(r.text):
                sn = m.group(1).strip()
                logger.info(f"设备 SN: {sn}")
                return sn
        except Exception as e:  # noqa: BLE001
            logger.warning(f"获取 SN 失败: {e}")
        return "unknown_sn"

    async def _get_json(self, path: str) -> dict:
        """GET 一个 JSON 接口。

        Args:
            path: 接口路径

        Returns:
            解析后的字典。

        Raises:
            SourceError: 请求或解析失败。
        """
        assert self._client is not None
        try:
            r = await self._client.get(path)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            raise SourceError(f"接口 {path} 请求失败: {e}") from e

    async def read(self) -> TrackPoint | None:
        """采集一个点。

        Returns:
            采样点。无 GPS 定位时返回经纬度为 None、但带 LTE 信号指标的点；
            只有会话失效/通信异常才返回 None 或抛 SourceError。

        Raises:
            SourceError: 会话失效或通信异常。
        """
        if self._client is None:
            raise SourceError("会话未建立")

        # 会话过期时自动重登，避免上层反复重建整个数据源
        if _SESSION_COOKIE not in self._client.cookies:
            logger.warning("会话 Cookie 丢失，重新登录")
            await self._login()

        # 两个接口互不依赖，并发抓取
        gps_js, lte_js = await asyncio.gather(
            self._get_json(self._s.cpe_gps_path),
            self._get_json(self._s.cpe_lte_path),
        )

        self._check_stale(gps_js, lte_js)

        d = lte_js.get("data") or {}
        gps_raw = (gps_js.get("data") or {}).get("GPS", "") or ""
        m = GPS_PATTERN.search(gps_raw)

        # 无 GPS 定位：仍记录 LTE 信号指标，坐标置空。
        # 设备连着但拿不到坐标，是最容易被误判成"程序坏了"的状态，必须让它可见。
        if not m:
            self._no_fix_streak += 1
            if (
                self._no_fix_streak == 1
                or self._no_fix_streak % self._s.cpe_gps_notice_every == 0
            ):
                logger.warning(
                    f"[cpegps] 设备未返回有效定位（GPS 字段={gps_raw!r}），"
                    f"已连续 {self._no_fix_streak} 次，仅记录信号指标。"
                    f"当前 LTE: RSRP={d.get('RSRP') or 'N/A'} SINR={d.get('SINR') or 'N/A'}"
                )
            return TrackPoint(
                timestamp=datetime.now(),
                longitude=None,
                latitude=None,
                altitude=None,
                pci=d.get("PCI"),
                freq=d.get("FREQ"),
                rsrp=d.get("RSRP"),
                sinr=d.get("SINR"),
                rsrq=d.get("RSRQ"),
                rssi=d.get("RSSI"),
                device_sn=self._sn,
                device_type="CPE",
                crs=CRS.WGS84,
            )

        if self._no_fix_streak:
            logger.success(f"[cpegps] ✓ GPS 已定位（此前连续 {self._no_fix_streak} 次未定位）")
            self._no_fix_streak = 0

        lon = abs(float(m.group("lon")))
        lat = abs(float(m.group("lat")))
        if m.group("lon_dir") == "W":
            lon = -lon
        if m.group("lat_dir") == "S":
            lat = -lat

        return TrackPoint(
            timestamp=datetime.now(),
            longitude=lon,
            latitude=lat,
            altitude=m.group("alt"),
            pci=d.get("PCI"),
            freq=d.get("FREQ"),
            rsrp=d.get("RSRP"),
            sinr=d.get("SINR"),
            rsrq=d.get("RSRQ"),
            rssi=d.get("RSSI"),
            device_sn=self._sn,
            device_type="CPE",
            crs=CRS.WGS84,  # 设备输出的是 GPS 原始坐标
        )

    async def close(self) -> None:
        """关闭 HTTP 客户端。可重复调用。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        self._last_fingerprint = None
        self._stale_streak = 0

    def _check_stale(self, gps_js: dict, lte_js: dict) -> None:
        """检测设备是否在反复吐同一份缓存数据。

        设备掉线/固件卡死的典型表现：接口照常返回 200，但内容是最后一次
        成功时的缓存，于是每轮采集都落库同一个坐标——路测图上什么都看不出，
        导出 CSV 才发现全是重复旧数据。

        判定依据是「GPS + LTE 两轮有效载荷逐字节相同」。正常设备即使静止，
        RSRP/SINR 也会随无线环境抖动，连续 N 轮完全一致基本不可能是真实数据。

        Args:
            gps_js: GPS 接口响应
            lte_js: LTE 接口响应

        Raises:
            SourceError: 连续 cpe_stale_rounds 轮数据完全不变，交给调度器自动重连。
        """
        fingerprint = repr(
            (gps_js.get("data"), lte_js.get("data"))
        )
        if fingerprint == self._last_fingerprint:
            self._stale_streak += 1
        else:
            self._stale_streak = 0
            self._last_fingerprint = fingerprint

        if self._stale_streak >= self._s.cpe_stale_rounds:
            streak = self._stale_streak
            self._stale_streak = 0
            self._last_fingerprint = None
            logger.error(
                f"[cpestale] 连续 {streak} 轮返回完全相同的数据，判定设备连接停滞，触发重连"
            )
            raise SourceError(
                f"设备连续 {streak} 次返回完全相同的数据（疑似掉线后缓存旧数据），自动重连"
            )
