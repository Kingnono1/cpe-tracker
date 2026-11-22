# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller one-folder build for CPE-Tracker."""

import sys

from pathlib import Path

from PyInstaller.utils.hooks import get_package_paths

ROOT = Path(SPECPATH).parent

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "assets"), "assets"),
    (str(ROOT / "VERSION"), "."),
]
binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
]

excludes = [
    "matplotlib", "numpy", "IPython", "pytest", "sphinx", "docutils",
    "PIL", "pandas", "scipy", "notebook", "jupyter", "nbformat",
    "jsonschema", "black", "yapf", "zmq", "nacl", "bcrypt",
]

if sys.platform == "win32":
    hiddenimports += [
        "webview.platforms.edgechromium",
        "webview.platforms.mshtml",
        "webview.platforms.win32",
        "webview.platforms.winforms",
        "pythonnet",
        "clr_loader",
    ]
    excludes += [
        "gi", "qtpy", "PyQt5", "PyQt6", "PySide2", "PySide6",
        "webview.platforms.gtk", "webview.platforms.qt",
        "webview.platforms.cef", "webview.platforms.cocoa",
    ]
else:
    hiddenimports += [
        "webview.platforms.gtk",
        "webview.platforms.qt",
    ]
    excludes += [
        "webview.platforms.win32", "webview.platforms.winforms",
        "webview.platforms.edgechromium", "webview.platforms.mshtml",
        "webview.platforms.cef", "webview.platforms.cocoa",
    ]

# pywebview 自带 PyInstaller hook，负责收集 js/lib 资源。
_webview_base, _webview_dir = get_package_paths("webview")
webview_hooks = [str(Path(_webview_dir) / "__pyinstaller")]

a = Analysis(
    [str(ROOT / "src" / "app" / "desktop.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=webview_hooks,
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CPE-Tracker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ROOT / "assets" / "icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CPE-Tracker",
)
