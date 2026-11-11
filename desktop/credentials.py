"""Credentials are bound to the current Windows user; passwords are never stored."""
import base64
import ctypes
from ctypes import wintypes
import json
import os


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]


def _crypt(raw, decrypt=False):
    if os.name != "nt":
        raise RuntimeError("账号凭据需要 Windows 用户保护")
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    result = Blob()
    function = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def protect(value):
    return base64.b64encode(_crypt(json.dumps(value).encode())).decode()


def unprotect(value):
    return json.loads(_crypt(base64.b64decode(value), decrypt=True))
