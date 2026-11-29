"""CPE 连接配置接口。

界面里的「CPE 连接」区靠这几个接口工作：

- ``GET  /cpe/config``：读当前生效的 IP / 账号 / 密码状态（不回传明文，也不回传密文）
- ``POST /cpe/config``：写入新的 IP / 账号 / 密码，落盘到 .env，并可选地立即试连

设计取舍：测试连接用的是配置副本，测通了才把调度器切到 CPE 源。
否则「IP 填错一次」就会把正在跑的模拟数据流也打断，用户看到的是双重故障。
"""

from __future__ import annotations

import re
import time

from fastapi import APIRouter, HTTPException

from app.dependencies import CollectorDep, SettingsDep
from app.config import SourceType
from app.schemas.api import (
    Cpe2ConfigRequest,
    CpeConfigRequest,
    CpeConfigResponse,
    CpeTestResponse,
)
from app.services.sources.base import SourceError
from app.services.sources.cpe import CPESource
from app.utils.crypto import encrypt_password, mask_secret
from app.utils.env_store import update_env
from app.utils.logging import logger

router = APIRouter(tags=["cpe"])

# 允许 IP、主机名，可选端口；不允许带路径/协议（base_url 会自己拼 http://）
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.\-]*[A-Za-z0-9])?(:\d{1,5})?$")


def _normalize_host(raw: str) -> str:
    """把用户输入规整成 host[:port]。

    容忍 ``http://192.168.8.1/`` 这种从浏览器地址栏直接复制过来的写法。

    Args:
        raw: 原始输入

    Returns:
        规整后的 host

    Raises:
        HTTPException: 格式不合法（400）。
    """
    host = (raw or "").strip()
    host = re.sub(r"^[a-zA-Z]+://", "", host)
    host = host.split("/")[0].strip()

    if not host or not _HOST_RE.match(host):
        raise HTTPException(
            status_code=400,
            detail="设备地址格式不正确，请填 IP 或主机名，例如 192.168.8.1（可带端口 :8080）",
        )
    return host


@router.get("/cpe/config", response_model=CpeConfigResponse, summary="读取 CPE 连接配置")
async def get_cpe_config(settings: SettingsDep, collector: CollectorDep) -> CpeConfigResponse:
    """返回当前 CPE 连接配置与设备状态。

    Args:
        settings: 全局配置
        collector: 采集调度器

    Returns:
        配置快照（密码仅以打码形式出现）。
    """
    st = collector.status()
    return CpeConfigResponse(
        host=settings.cpe_host,
        username=settings.cpe_username,
        has_password=bool(settings.cpe_password_enc.strip()),
        password_hint=mask_secret(settings.cpe_password_enc),
        source_type=collector.source_type,
        device_sn="" if st.device_sn == "unknown_sn" else st.device_sn,
        source_healthy=st.source_healthy,
        last_error=st.last_error,
        cpe2_host=settings.cpe2_host,
        cpe2_username=settings.cpe2_username,
        cpe2_has_password=bool(settings.cpe2_password_enc.strip()),
    )


@router.post("/cpe/config", response_model=CpeTestResponse, summary="保存并测试 CPE 连接")
async def set_cpe_config(
    body: CpeConfigRequest, settings: SettingsDep, collector: CollectorDep
) -> CpeTestResponse:
    """保存设备地址与账号密码，并按需立即试连。

    Args:
        body: 新的连接参数
        settings: 全局配置
        collector: 采集调度器

    Returns:
        连接测试结果。
    """
    host = _normalize_host(body.host)
    username = body.username.strip() or "admin"

    # 1) 密码：填了就重新加密，留空沿用旧的
    password_enc: str | None = None
    if body.password:
        try:
            password_enc = encrypt_password(body.password)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    effective_enc = password_enc or settings.cpe_password_enc.strip()
    if not effective_enc:
        raise HTTPException(
            status_code=400,
            detail="还没有可用的登录密码，请填写设备登录密码（浏览器登录设备用的那个）",
        )

    # 2) 落盘：容器重启后仍生效
    updates = {
        "CPE_HOST": host,
        "CPE_USERNAME": username,
        "CPE_PASSWORD_ENC": effective_enc,
    }
    try:
        update_env(updates)
    except OSError as e:
        logger.error(f"写入 .env 失败: {e}")
        raise HTTPException(
            status_code=500, detail=f"配置无法写入 .env（{e}），请检查项目目录权限"
        ) from e

    # 3) 用配置副本试连，避免把当前正在跑的数据源弄断
    trial_settings = settings.model_copy(
        update={
            "cpe_host": host,
            "cpe_username": username,
            "cpe_password_enc": effective_enc,
        }
    )

    t0 = time.perf_counter()
    cpe = CPESource(trial_settings)
    sn = ""
    reachable = False
    ok = False

    try:
        reachable = await cpe.probe()
        if not reachable:
            message = (
                f"连不上 {host}：设备无响应。请确认本机与该 IP 在同一网段、"
                "网线/无线已连上设备，且设备 Web 管理页能在浏览器打开"
            )
        else:
            try:
                await cpe.open()
                sn = cpe.device_sn
                ok = True
                message = f"连接成功，设备序列号 {sn}"
            except SourceError as e:
                message = f"设备可达但登录失败：{e}"
    except Exception as e:  # noqa: BLE001 - 任何意外都要给用户一句人话
        logger.exception(f"CPE 试连异常: {e}")
        message = f"试连异常：{type(e).__name__}: {e}"
    finally:
        await cpe.close()
        elapsed = (time.perf_counter() - t0) * 1000

    # 4) 试通了才真正切到这台设备
    if ok and body.connect:
        await collector.apply_cpe_settings(
            host=host, username=username, password_enc=effective_enc
        )
        # 下次启动按真实设备起，但保持当前数据源类型：
        # 用户若在「双 CPE」下连接主 CPE，不应被硬切回单 CPE。
        cur = collector.source_type
        next_src = "dual_cpe" if cur is SourceType.DUAL_CPE else "cpe"
        try:
            update_env({"SOURCE_TYPE": next_src})
        except OSError as e:
            logger.warning(f"SOURCE_TYPE 未能写入 .env（不影响本次运行）: {e}")
        message += (
            "，已切换为双 CPE 数据源"
            if next_src == "dual_cpe"
            else "，已切换为 CPE 数据源"
        )
    elif ok:
        message += "（仅保存配置，未切换数据源）"

    logger.info(f"[cpe] 配置保存 host={host} user={username} 结果={ok} - {message}")

    return CpeTestResponse(
        ok=ok,
        reachable=reachable,
        message=message,
        device_sn=sn,
        elapsed_ms=round(elapsed, 1),
    )


@router.post("/cpe2/config", response_model=CpeTestResponse, summary="保存并测试从 CPE 连接")
async def set_cpe2_config(
    body: Cpe2ConfigRequest, settings: SettingsDep, collector: CollectorDep
) -> CpeTestResponse:
    """保存从 CPE 的连接参数（双 CPE 模式），并按需立即试连。

    从 CPE 与主 CPE 同型号，复用主 CPE 的登录路径与接口路径，只换地址与凭据。

    Args:
        body: 从 CPE 连接参数
        settings: 全局配置
        collector: 采集调度器（试连成功后重建数据源，让新地址立即生效）

    Returns:
        连接测试结果。
    """
    host = _normalize_host(body.host)
    username = body.username.strip() or "admin"

    # 密码：填了就加密，留空沿用主 CPE 的密码
    password_enc: str | None = None
    if body.password:
        try:
            password_enc = encrypt_password(body.password)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    effective_enc = password_enc or settings.cpe_password_enc.strip()
    if not effective_enc:
        raise HTTPException(
            status_code=400,
            detail="还没有可用的登录密码，请填写从 CPE 密码（或先配置主 CPE 密码）",
        )

    # 落盘从 CPE 参数
    updates = {
        "CPE2_HOST": host,
        "CPE2_USERNAME": username,
    }
    # 从 CPE 密码只有显式填写时才单独保存；否则运行时沿用主 CPE 密码
    if password_enc:
        updates["CPE2_PASSWORD_ENC"] = password_enc
    try:
        update_env(updates)
    except OSError as e:
        logger.error(f"写入 .env 失败: {e}")
        raise HTTPException(
            status_code=500, detail=f"配置无法写入 .env（{e}），请检查项目目录权限"
        ) from e

    # 用副本试连（复用主 CPE 的接口路径）
    trial_settings = settings.model_copy(
        update={
            "cpe2_host": host,
            "cpe2_username": username,
            "cpe2_password_enc": effective_enc,
        }
    )
    t0 = time.perf_counter()
    cpe = CPESource(
        trial_settings,
        host=host,
        username=username,
        password_enc=effective_enc,
    )
    sn = ""
    reachable = False
    ok = False

    try:
        reachable = await cpe.probe()
        if not reachable:
            message = (
                f"连不上从 CPE {host}：设备无响应。请确认本机与该 IP 在同一网段、"
                "网线/无线已连上设备"
            )
        else:
            try:
                await cpe.open()
                sn = cpe.device_sn
                ok = True
                message = f"从 CPE 连接成功，设备序列号 {sn}"
            except SourceError as e:
                message = f"从 CPE 可达但登录失败：{e}"
    except Exception as e:  # noqa: BLE001
        logger.exception(f"从 CPE 试连异常: {e}")
        message = f"试连异常：{type(e).__name__}: {e}"
    finally:
        await cpe.close()
        elapsed = (time.perf_counter() - t0) * 1000

    if ok and body.connect:
        # 试连成功后重建运行中的数据源：否则采集循环仍持有旧的从 CPE 源，
        # 继续用旧 IP 连（表现就是「换了从 CPE 却一直报旧地址错误」）。
        await collector.apply_cpe2_settings(
            host=host, username=username, password_enc=effective_enc
        )
        message += "，已更新从 CPE 参数并重建数据源"
    elif ok:
        message += "（仅保存配置）"

    logger.info(f"[cpe2] 配置保存 host={host} user={username} 结果={ok} - {message}")

    return CpeTestResponse(
        ok=ok,
        reachable=reachable,
        message=message,
        device_sn=sn,
        elapsed_ms=round(elapsed, 1),
    )
