"""Windows DPAPI secret encryption helper using CryptProtectData."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import sys

from .exceptions import DisbottError

_DPAPI_PREFIX = "dpapi:"


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _make_blob(data: bytes) -> tuple[_DataBlob, ctypes.Array[ctypes.c_ubyte]]:
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    blob = _DataBlob(len(data), buf)
    return blob, buf


def protect_secret(plaintext: str) -> str:
    """Encrypt a secret string with the current Windows user's DPAPI key."""
    if not plaintext:
        return ""
    if sys.platform != "win32":
        raise DisbottError(
            "DPAPI secret protection is only supported on Windows.",
            code="ERR_UNSUPPORTED_PLATFORM",
        )

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _buf = _make_blob(plaintext.encode("utf-8"))
    out_blob = _DataBlob()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "DisbottSecret",
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise DisbottError(
            f"Windows DPAPI CryptProtectData failed (win32 error {ctypes.GetLastError()}).",
            code="ERR_DPAPI_PROTECT",
            remediation="Ensure your Windows user profile is loaded and retry saving settings.",
        )
    try:
        raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)

    return _DPAPI_PREFIX + base64.b64encode(raw).decode("ascii")


def unprotect_secret(protected: str) -> str:
    """Decrypt a DPAPI-protected secret string for the current Windows user."""
    if not protected:
        return ""
    if not protected.startswith(_DPAPI_PREFIX):
        return protected
    if sys.platform != "win32":
        raise DisbottError(
            "DPAPI secret decryption is only supported on Windows.",
            code="ERR_UNSUPPORTED_PLATFORM",
        )

    encoded = protected[len(_DPAPI_PREFIX) :]
    try:
        encrypted = base64.b64decode(encoded.encode("ascii"))
    except Exception as exc:
        raise DisbottError(
            f"Invalid encrypted secret format: {exc}",
            code="ERR_DPAPI_FORMAT",
            remediation="Re-enter the token in Settings to regenerate the encrypted secret.",
        ) from exc

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _buf = _make_blob(encrypted)
    out_blob = _DataBlob()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise DisbottError(
            f"Windows DPAPI CryptUnprotectData failed (win32 error {ctypes.GetLastError()}).",
            code="ERR_DPAPI_UNPROTECT",
            remediation="The token may have been saved under a different Windows user. Re-enter it in Settings.",
        )
    try:
        raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)

    return raw.decode("utf-8")
