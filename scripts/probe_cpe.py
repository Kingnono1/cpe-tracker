"""CPE 连通性预检：登录 -> 取 GPS -> 取 LTE，打印原始字段与解析结果。

出车前在设备旁边跑一次，能提前发现三类问题：
1. 接口路径与固件不符（登录 404 / 取不到 JSON）；
2. 密码密文错误（登录后没有会话 Cookie）；
3. GPS 未定位（拿到设备数据但解析不出坐标）。

用法（PowerShell）:
    $env:PYTHONPATH='src'
    python scripts\\probe_cpe.py
    python scripts\\probe_cpe.py --loop 10     # 连续采 10 次，看稳定性

也可以双击同目录下的 probe_cpe.bat。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# Windows 控制台默认 GBK，日志里偶尔会有非 GBK 字符，避免直接抛 UnicodeEncodeError
try:
    sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001 - 老版本 Python 没有 reconfigure
    pass

from app.config import get_settings  # noqa: E402
from app.services.sources.base import SourceError  # noqa: E402
from app.services.sources.cpe import CPESource  # noqa: E402


async def probe(loop: int) -> int:
    """执行一次预检，返回进程退出码。"""
    s = get_settings()
    print(f"设备    : {s.cpe_base_url}  用户={s.cpe_username}")
    print(f"GPS 接口: {s.cpe_gps_path}")
    print(f"LTE 接口: {s.cpe_lte_path}")
    print(f"采样间隔: {s.collect_interval_sec}s  单请求超时: {s.cpe_timeout}s")
    print("-" * 64)

    src = CPESource(s)
    t0 = time.perf_counter()
    try:
        await src.open()
    except SourceError as exc:
        print(f"[FAIL] 登录失败: {exc}")
        return 2
    print(f"[OK] 登录成功 {time.perf_counter() - t0:.2f}s，SN={src.device_sn}")

    try:
        gps_js = await src._get_json(s.cpe_gps_path)  # noqa: SLF001 - 预检脚本要看原始字段
        raw = (gps_js.get("data") or {}).get("GPS", "")
        print(f"GPS 原始字段: {raw!r}")
    except SourceError as exc:
        print(f"[FAIL] 读取 GPS 接口失败: {exc}")
        await src.close()
        return 3

    ok = 0
    for i in range(1, loop + 1):
        t = time.perf_counter()
        try:
            p = await src.read()
        except SourceError as exc:
            print(f"[{i}] [FAIL] 读取失败: {exc}")
            break
        ms = (time.perf_counter() - t) * 1000
        if p is None:
            print(f"[{i}] {ms:6.0f}ms  未定位（GPS 无 fix）")
        else:
            ok += 1
            print(
                f"[{i}] {ms:6.0f}ms  {p.longitude:.6f},{p.latitude:.6f}  "
                f"alt={p.altitude}  RSRP={p.rsrp}  SINR={p.sinr}  "
                f"RSRQ={p.rsrq}  PCI={p.pci}  freq={p.freq}"
            )
        await asyncio.sleep(max(0.0, s.collect_interval_sec - (time.perf_counter() - t)))

    await src.close()
    print("-" * 64)
    print(f"成功 {ok}/{loop} 次")
    return 0 if ok else 1


def main() -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="CPE 连通性预检")
    parser.add_argument("--loop", type=int, default=1, help="连续采集次数，默认 1")
    args = parser.parse_args()
    try:
        return asyncio.run(probe(max(1, args.loop)))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
