"""Windows DPAPI 封装：用当前 Windows 用户的凭据加密账号刷新令牌。"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

CRYPTPROTECT_UI_FORBIDDEN = 0x1
_ENTROPY = b"MingZheLauncher/WindowsDPAPI/v1"


class CryptoError(RuntimeError):
    pass


if sys.platform == "win32":
    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def _require_windows() -> None:
    if sys.platform != "win32":
        raise CryptoError("账号凭据加密目前只支持 Windows DPAPI")


def _blob_from_bytes(data: bytes) -> tuple["_DataBlob", ctypes.Array]:
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob()
    blob.cbData = len(data)
    blob.pbData = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
    return blob, buffer


def _win_error_message(code: int) -> str:
    try:
        formatted = ctypes.FormatError(code)  # type: ignore[attr-defined]
        return str(formatted).strip() or f"Windows 错误 {code}"
    except Exception:
        return f"Windows 错误 {code}"


def protect(data: bytes) -> bytes:
    """用当前用户的 DPAPI 密钥加密一段数据。"""
    _require_windows()
    if not data:
        raise CryptoError("不能加密空数据")
    input_blob, input_buffer = _blob_from_bytes(data)
    entropy_blob, entropy_buffer = _blob_from_bytes(_ENTROPY)
    output_blob = _DataBlob()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not ok:
        code = ctypes.get_last_error()
        raise CryptoError(f"DPAPI 加密失败: {_win_error_message(code)}")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        _kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))


def unprotect(data: bytes) -> bytes:
    """解密由 protect() 在同一 Windows 用户下生成的数据。"""
    _require_windows()
    if not data:
        raise CryptoError("不能解密空数据")
    input_blob, input_buffer = _blob_from_bytes(data)
    entropy_blob, entropy_buffer = _blob_from_bytes(_ENTROPY)
    output_blob = _DataBlob()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not ok:
        code = ctypes.get_last_error()
        raise CryptoError(f"DPAPI 解密失败: {_win_error_message(code)}")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        _kernel32.LocalFree(ctypes.cast(output_blob.pbData, ctypes.c_void_p))
