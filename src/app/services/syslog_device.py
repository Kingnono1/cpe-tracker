"""CPE Web 登录、远程日志配置和 sys_log 拉取。

对应原版 syslog.tar.gz 的 ``point_device_to_us`` / ``Backfill``：
设备页面没有端口输入框，但后端保存接口接受 ``log_remote_server=<ip>:<port>``。
先登录，再 POST ``/goform/saveGeneralOpt``，最后回读远程日志页确认。
"""

from __future__ import annotations

import http.cookiejar
import re
import socket
import urllib.parse
import urllib.request
from typing import Optional

from app.services.syslog_parser import decode_line
from app.utils.crypto import encrypt_password


class CPEWebError(RuntimeError):
    """CPE Web 登录/保存/拉取失败。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """保留 302，便于判断登录是否成功。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

    def http_error_302(self, req, fp, code, msg, headers):
        fp.status = code
        fp.code = code
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_302


class CPEWebClient:
    """同步 CPE Web 客户端；在后台线程/线程池中使用。"""

    def __init__(
        self,
        host: str,
        username: str,
        password_enc: str,
        timeout: float = 10.0,
    ) -> None:
        self.host = (host or "").strip().rstrip("/")
        self.username = (username or "admin").strip() or "admin"
        self.password_enc = (password_enc or "").strip()
        self.timeout = timeout
        self.base = f"http://{self.host}" if not self.host.startswith("http") else self.host
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.cj),
            _NoRedirect(),
        )
        self.logged_in = False

    def login(self) -> None:
        """登录 CPE；失败抛 CPEWebError。明文优先，失败回退密文。"""
        if not self.password_enc:
            raise CPEWebError("没有可用的 CPE 登录密码，请先在路测页保存 CPE 密码")
        try:
            self.opener.open(self.base + "/login.asp", timeout=self.timeout).read()
        except Exception:
            # login.asp 不可达时下面仍会给出更具体的错误
            pass

        # 明文优先，密文兜底
        attempts = [("false", self.password_enc)]
        try:
            attempts.append(("true", encrypt_password(self.password_enc)))
        except Exception:  # noqa: BLE001
            pass

        last_loc = ""
        for encrypted_flag, pass_value in attempts:
            data = urllib.parse.urlencode(
                {
                    "_csrf": "",
                    "language": "zhcn",
                    "encrypted": encrypted_flag,
                    "betterlte_login_user": self.username,
                    "betterlte_login_pass": pass_value,
                    "submit": "登录",
                }
            ).encode()
            req = urllib.request.Request(
                self.base + "/goform/UserLogin", data=data, method="POST"
            )
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
            req.add_header("Referer", self.base + "/login.asp")
            req.add_header("User-Agent", "Mozilla/5.0")
            try:
                resp = self.opener.open(req, timeout=self.timeout)
                resp.read()
            except Exception as e:  # noqa: BLE001
                raise CPEWebError(f"登录 CPE 失败：{e}") from e
            last_loc = (resp.headers.get("Location", "") or "").lower()
            if "login" not in last_loc:
                self.logged_in = True
                return
        raise CPEWebError("登录 CPE 失败：账号或密码不对")

    def _get(self, path: str, timeout: Optional[float] = None) -> bytes:
        if not self.logged_in:
            self.login()
        req = urllib.request.Request(self.base + path, method="GET")
        req.add_header("User-Agent", "Mozilla/5.0")
        try:
            return self.opener.open(req, timeout=timeout or self.timeout).read()
        except Exception as e:  # noqa: BLE001
            raise CPEWebError(f"请求 {path} 失败：{e}") from e

    def point_remote_log(
        self, server: str, port: int, protocol: str = "UDP"
    ) -> dict:
        """把设备远程日志指向 server:port，并回读确认。"""
        if not self.logged_in:
            self.login()
        target = f"{server}:{port}"
        data = urllib.parse.urlencode(
            {
                "_csrf": "",
                "form_action": "LogRemote",
                "log_remote_enable": "yes",
                "log_remote_protocol": protocol,
                "log_remote_server": target,
                "submit": "保存",
            }
        ).encode()
        req = urllib.request.Request(
            self.base + "/goform/saveGeneralOpt", data=data, method="POST"
        )
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        req.add_header(
            "Referer", self.base + "/frame/main.asp?method=Log&action=LogRemote"
        )
        req.add_header("User-Agent", "Mozilla/5.0")
        try:
            self.opener.open(req, timeout=self.timeout).read()
        except Exception as e:  # noqa: BLE001
            raise CPEWebError(f"保存远程日志配置失败：{e}") from e

        # 回读确认；设备可能把 :端口 改写掉
        try:
            raw = self._get(
                "/frame/main.asp?method=Log&action=LogRemote", timeout=self.timeout
            )
            html = decode_line(raw)
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False,
                "server": server,
                "port": port,
                "readback": "",
                "message": f"配置已提交，但回读失败：{e}",
            }
        m = re.search(r'name="log_remote_server"[^>]*value="([^"]*)"', html)
        actual = m.group(1).strip() if m else ""
        enabled = False
        for tag in re.findall(r"<input[^>]*name=\"log_remote_enable\"[^>]*>", html):
            if re.search(r"\schecked(?=[\s/>])", tag):
                enabled = bool(re.search(r'\svalue="yes"', tag))
                break
        ok = actual == target and enabled
        if ok:
            message = f"已把设备远程日志指向 {target}"
        elif actual == server:
            message = (
                f"配置已提交，但设备把端口改成了 514（回读 {actual!r}）。"
                "该固件可能只接受纯 IP；请开 514 或使用 HTTP 补漏。"
            )
        else:
            message = f"配置已提交，但回读为 {actual!r}，目标 {target!r} 未生效"
        return {
            "ok": ok,
            "server": server,
            "port": port,
            "readback": actual,
            "enabled": enabled,
            "message": message,
        }

    def read_remote_log(self) -> dict:
        """读取设备当前远程日志配置。"""
        raw = self._get("/frame/main.asp?method=Log&action=LogRemote")
        html = decode_line(raw)
        m = re.search(r'name="log_remote_server"[^>]*value="([^"]*)"', html)
        server = m.group(1).strip() if m else ""
        enabled = False
        for tag in re.findall(r"<input[^>]*name=\"log_remote_enable\"[^>]*>", html):
            if re.search(r"\schecked(?=[\s/>])", tag):
                enabled = bool(re.search(r'\svalue="yes"', tag))
                break
        return {"server": server, "enabled": enabled}

    def fetch_sys_log(self) -> bytes:
        """拉取完整 sys_log；必要时重新登录。"""
        for attempt in (1, 2):
            try:
                raw = self._get("/goform/down?filetype=sys_log", timeout=25)
            except CPEWebError:
                if attempt == 1:
                    self.logged_in = False
                    self.login()
                    continue
                raise
            if raw and b"<html" not in raw[:300].lower():
                return raw
            if attempt == 1:
                self.logged_in = False
                self.login()
                continue
        raise CPEWebError("拉取 sys_log 内容异常（返回了 HTML 或空内容）")


def local_ip_for(host: str) -> str:
    """取本机到 CPE 的路由源 IP，用于自动配置远程日志地址。"""
    target = (host or "").strip()
    if "://" in target:
        target = target.split("://", 1)[1]
    target = target.split("/", 1)[0]
    if ":" in target:
        target = target.rsplit(":", 1)[0]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 80))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


__all__ = ["CPEWebClient", "CPEWebError", "local_ip_for"]
