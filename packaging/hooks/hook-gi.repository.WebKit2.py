"""显式收集 WebKit2 的 GI typelib 与动态库，供 pywebview 的 GTK 后端使用。

背景：pywebview 6.x 在 webview/platforms/gtk.py 里是运行时才 import
gi.repository.WebKit2 / Soup / Gtk 的（延迟/动态 import）。PyInstaller 的
静态分析抓不到这些 import，导致内置的 hook-gi.repository.* 不被触发，
最终 _internal 里既没有 gi 模块、也没有 GTK/WebKit 的 .so 和 typelib，
deb 从 ~52MB 掉到 ~16MB，安装后 pywebview 无法弹窗、降级成浏览器。

这里用 PyInstaller 提供的 get_gi_typelibs 显式收集这几个 namespace 的
typelib + 动态库，绕过静态分析的局限。
"""

from PyInstaller.utils.hooks import get_gi_typelibs

binaries = []
datas = []
hiddenimports = []

for _ns, _ver in (
    ("WebKit2", "4.0"),
    ("JavaScriptCore", "4.0"),
    ("Soup", "2.4"),
    ("Gtk", "3.0"),
    ("Gdk", "3.0"),
    ("Gio", "2.0"),
    ("GLib", "2.0"),
):
    try:
        _b, _d, _h = get_gi_typelibs(_ns, _ver)
        binaries += _b
        datas += _d
        hiddenimports += _h
    except Exception:  # noqa: BLE001 - 某个 typelib 不存在时跳过，不中断打包
        pass
