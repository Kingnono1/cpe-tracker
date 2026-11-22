"""就地改写 `.env`。

界面里改 CPE 的 IP / 账号 / 密码后要持久化，否则重启就丢。直接重写整个文件
会把用户写的注释和顺序全部冲掉，所以这里做「按行替换、缺失追加」：
注释、空行、顺序、其它键一律原样保留，只动需要改的那几行。

写入用临时文件 + os.replace，避免写到一半断电留下半截 .env（配置解析失败会
直接导致服务起不来）。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

from app.paths import env_path


def _iter_kv(line: str) -> tuple[str, str] | None:
    """把一行解析成 (key, value)；非键值行（注释/空行）返回 None。"""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    key, _, value = stripped.partition("=")
    key = key.strip()
    if not key:
        return None
    return key, value


def update_env(updates: dict[str, str], path: Path | None = None) -> Path:
    """把若干键值写进 .env，已存在的键就地替换，缺失的追加到末尾。

    Args:
        updates: 待写入的键值对，键必须是大写环境变量名
        path: 目标文件，默认项目根目录 .env

    Returns:
        实际写入的文件路径。

    Raises:
        OSError: 文件不可写。
    """
    target = path or env_path()
    old_text = target.read_text(encoding="utf-8") if target.exists() else ""
    old_lines = old_text.splitlines()

    done: set[str] = set()
    new_lines: list[str] = []

    for line in old_lines:
        kv = _iter_kv(line)
        if kv and kv[0] in updates:
            new_lines.append(f"{kv[0]}={updates[kv[0]]}")
            done.add(kv[0])
        else:
            new_lines.append(line)

    missing = [k for k in updates if k not in done]
    if missing:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        prefix = "" if old_lines else "# CPE Tracker 配置（由界面写入）\n"
        block = prefix + "\n".join(f"{k}={updates[k]}" for k in missing)
        new_lines.append(block)

    content = "\n".join(new_lines) + "\n"

    mode = 0o644
    if target.exists():
        mode = target.stat().st_mode & 0o777

    fd, tmp_name = tempfile.mkstemp(prefix=".env.", dir=str(target.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise

    return target
