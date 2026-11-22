"""CPE 登录密码加密。

BetterLTE 系列设备的登录页（login.asp）在浏览器里用 CryptoJS 做 DES 加密，
后端必须送出同样的密文才能登录。JS 原文：

    function encryptByDES(message, key) {
        var keyHex = CryptoJS.enc.Utf8.parse(key);
        var encrypted = CryptoJS.DES.encrypt(message, keyHex, {
            mode: CryptoJS.mode.ECB,
            padding: CryptoJS.pad.Pkcs7
        });
        return encrypted.toString();   // Base64
    }
    // 调用：encryptByDES(pad(userpass.length, 2) + userpass, "12345678")

即：密文 = Base64( DES-ECB-PKCS7( "<2位密码长度>" + 明文, key="12345678" ) )

注意这里是 DES（8 字节块），不是 AES，也不是 3DES。密钥在登录页里写死，
属于设备固件行为，不是我们的选择。
"""

from __future__ import annotations

import base64

from Crypto.Cipher import DES
from Crypto.Util.Padding import pad as pkcs7_pad

_KEY = b"12345678"
"""设备登录页写死的 DES 密钥（8 字节）。"""

MAX_PASSWORD_LEN = 32
"""登录页对密码长度的上限校验。"""


def _pad_len(n: int, width: int = 2) -> str:
    """复现登录页的 pad()：把长度补成 width 位十进制字符串。"""
    s = str(n)
    return s if len(s) >= width else "0" * (width - len(s)) + s


def encrypt_password(password: str) -> str:
    """把明文密码加密成设备可识别的密文。

    Args:
        password: 明文密码（如 Cs@88888）

    Returns:
        Base64 编码的密文，可直接作为 CPE_PASSWORD_ENC 使用。

    Raises:
        ValueError: 密码为空或超长。
    """
    if not password:
        raise ValueError("密码不能为空")
    if len(password) > MAX_PASSWORD_LEN:
        raise ValueError(f"密码长度不能超过 {MAX_PASSWORD_LEN}（与设备登录页校验一致）")

    message = _pad_len(len(password), 2) + password
    cipher = DES.new(_KEY, DES.MODE_ECB)
    encrypted = cipher.encrypt(pkcs7_pad(message.encode("utf-8"), DES.block_size))
    return base64.b64encode(encrypted).decode("ascii")


def mask_secret(value: str | None) -> str:
    """把密文/密码打码成可展示的形式。

    Args:
        value: 原始密文

    Returns:
        形如 ``lIdE****Ww==`` 的字符串；空值返回空串。
    """
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}****{value[-4:]}"
