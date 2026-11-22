"""One-command build: tests -> PyInstaller -> optional Inno Setup installer.

Usage:
    python scripts/build.py
    python scripts/build.py --skip-tests
    python scripts/build.py --no-installer --zip
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def run(cmd: list[str], *, cwd: Path = ROOT) -> None:
    print("[BUILD]", " ".join(cmd))
    subprocess.run(cmd, cwd=cwd, check=True)


def find_iscc() -> Path | None:
    """查找 Inno Setup 的 ISCC.exe。"""
    env = shutil.which("iscc") or shutil.which("ISCC")
    if env:
        return Path(env)
    candidates = [
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files (x86)\Inno Setup 5\ISCC.exe"),
    ]
    return next((p for p in candidates if p.exists()), None)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--no-installer", action="store_true")
    parser.add_argument("--zip", action="store_true", help="额外生成便携 zip")
    args = parser.parse_args()

    print(f"[BUILD] CPE-Tracker {VERSION}")
    print(f"[BUILD] project: {ROOT}")

    if not args.skip_tests:
        run([sys.executable, "-m", "pytest", "-q"])

    shutil.rmtree(ROOT / "build", ignore_errors=True)
    shutil.rmtree(ROOT / "dist", ignore_errors=True)

    try:
        run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
             str(ROOT / "packaging" / "CPE-Tracker.spec")])
    except subprocess.CalledProcessError:
        print("[ERR] PyInstaller 失败。先执行：python -m pip install pyinstaller")
        return 1

    dist = ROOT / "dist" / "CPE-Tracker"
    if not (dist / "CPE-Tracker.exe").exists():
        print("[ERR] 没有找到 dist/CPE-Tracker/CPE-Tracker.exe")
        return 1

    # 发布产物放在仓库外：Prj3_Tracer/release，源码目录保持干净。
    release = ROOT.parent / "release"
    release.mkdir(exist_ok=True)

    if args.zip:
        archive = release / f"CPE-Tracker-{VERSION}-Windows-x64-portable"
        # zip 内放 portable.flag：解压后数据写在 exe 旁边。
        # dist 本身不放，保持它是“发布版”目录。
        flag = dist / "portable.flag"
        flag.write_text("portable", encoding="utf-8")
        try:
            shutil.make_archive(
                str(archive), "zip", root_dir=ROOT / "dist", base_dir="CPE-Tracker"
            )
        finally:
            flag.unlink(missing_ok=True)
        print(f"[OK] 便携版：{archive}.zip")

    if not args.no_installer:
        iscc = find_iscc()
        if iscc is None:
            print("[WARN] 没找到 Inno Setup 的 ISCC.exe，跳过安装包。")
            print("       安装 Inno Setup 6 后重新运行本脚本。")
        else:
            run([str(iscc), f"/DAppVersion={VERSION}",
                 str(ROOT / "packaging" / "installer.iss")])
            print(f"[OK] 安装包：{release / f'CPE-Tracker-{VERSION}-Setup.exe'}")

    print("[DONE]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
