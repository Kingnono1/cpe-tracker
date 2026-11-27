"""给 pywebview 6.x 的 GTK 后端补 WebKit2 4.0 兼容分支。

Ubuntu 20.04 的 WebKitGTK 2.28 只有 WebKit2 4.0：
- WebView 没有 evaluate_javascript()，只有 run_javascript()
- NavigationAction 没有 get_frame_name()，只有 NavigationPolicyDecision 有

pywebview 6.x 直接调用 4.1 的 API，表现为窗口能开、页面能加载，但 JS bridge
和导航回调报 AttributeError。这里在打包前做一次源码级补丁，运行时按 hasattr
自动选择 4.0 / 4.1 的调用方式。
"""

from __future__ import annotations

import importlib.metadata as metadata
from pathlib import Path


def _replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"[patch_pywebview] {label}: expected 1 match, found {count}")
    return text.replace(old, new)


def main() -> None:
    dist = metadata.distribution("pywebview")
    path = Path(dist.locate_file("webview/platforms/gtk.py"))
    text = path.read_text(encoding="utf-8")
    if "hasattr(action, 'get_frame_name')" in text:
        print("[patch_pywebview] already patched, skip")
        return

    text = _replace_once(
        text,
        "            if decision.get_navigation_action().get_frame_name() == '_blank':\n",
        "            action = decision.get_navigation_action()\n"
        "            frame_name = (\n"
        "                action.get_frame_name()\n"
        "                if hasattr(action, 'get_frame_name')\n"
        "                else decision.get_frame_name()\n"
        "            )\n"
        "            if frame_name == '_blank':\n",
        "navigation frame name",
    )

    text = _replace_once(
        text,
        "                self.webview.evaluate_javascript(\n"
        "                    script=script,\n"
        "                    length=len(script),\n"
        "                    world_name=None,\n"
        "                    source_uri=None,\n"
        "                    cancellable=None,\n"
        "                    callback=_callback,\n"
        "                )\n",
        "                if hasattr(self.webview, 'evaluate_javascript'):\n"
        "                    self.webview.evaluate_javascript(\n"
        "                        script=script,\n"
        "                        length=len(script),\n"
        "                        world_name=None,\n"
        "                        source_uri=None,\n"
        "                        cancellable=None,\n"
        "                        callback=_callback,\n"
        "                    )\n"
        "                else:\n"
        "                    def _run_callback(webview, result, user_data):\n"
        "                        _callback(webview, result)\n"
        "\n"
        "                    self.webview.run_javascript(script, None, _run_callback, None)\n",
        "evaluate javascript call",
    )

    text = _replace_once(
        text,
        "                value = webview.evaluate_javascript_finish(task)\n",
        "                if hasattr(webview, 'evaluate_javascript_finish'):\n"
        "                    value = webview.evaluate_javascript_finish(task)\n"
        "                else:\n"
        "                    js_result = webview.run_javascript_finish(task)\n"
        "                    value = (\n"
        "                        js_result.get_js_value()\n"
        "                        if hasattr(js_result, 'get_js_value')\n"
        "                        else js_result\n"
        "                    )\n",
        "evaluate javascript callback",
    )

    path.write_text(text, encoding="utf-8")
    print(f"[patch_pywebview] patched {path}")

    js_path = Path(dist.locate_file("webview/js/lib/polyfill.js"))
    js = js_path.read_text(encoding="utf-8")
    js = _replace_once(
        js,
        '  if (typeof window.EventTarget === "function") return false; // If EventTarget exists\n',
        "  if (typeof window.EventTarget === \"function\") {\n"
        "    try {\n"
        "      new window.EventTarget();\n"
        "      return false; // Native EventTarget is constructible\n"
        "    } catch (e) {\n"
        "      // WebKitGTK 2.28 exposes EventTarget but does not allow construction\n"
        "    }\n"
        "  }\n",
        "EventTarget constructibility check",
    )
    js_path.write_text(js, encoding="utf-8")
    print(f"[patch_pywebview] patched {js_path}")

    js = js_path.read_text(encoding="utf-8")
    js = _replace_once(
        js,
        "  window.EventTarget = EventTarget;\n",
        "  try {\n"
        "    Object.defineProperty(window, 'EventTarget', {\n"
        "      value: EventTarget,\n"
        "      writable: true,\n"
        "      configurable: true,\n"
        "    });\n"
        "  } catch (e) {\n"
        "    window.EventTarget = EventTarget;\n"
        "  }\n",
        "EventTarget assignment",
    )
    js_path.write_text(js, encoding="utf-8")
    print(f"[patch_pywebview] patched EventTarget assignment in {js_path}")

    state_path = Path(dist.locate_file("webview/js/state.js"))
    state = state_path.read_text(encoding="utf-8")
    state = _replace_once(
        state,
        "    var eventTarget = new EventTarget();\n",
        "    var eventTarget = {\n"
        "      _listeners: {},\n"
        "      addEventListener: function (type, callback) {\n"
        "        (this._listeners[type] = this._listeners[type] || []).push(callback);\n"
        "      },\n"
        "      removeEventListener: function (type, callback) {\n"
        "        var stack = this._listeners[type] || [];\n"
        "        var index = stack.indexOf(callback);\n"
        "        if (index >= 0) stack.splice(index, 1);\n"
        "      },\n"
        "      dispatchEvent: function (event) {\n"
        "        var stack = (this._listeners[event.type] || []).slice();\n"
        "        for (var i = 0; i < stack.length; i++) stack[i].call(this, event);\n"
        "        return !event.defaultPrevented;\n"
        "      }\n"
        "    };\n",
        "state.js EventTarget constructor",
    )
    state_path.write_text(state, encoding="utf-8")
    print(f"[patch_pywebview] patched {state_path}")


if __name__ == "__main__":
    main()
