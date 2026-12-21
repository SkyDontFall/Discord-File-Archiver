"""Windows DPAPI secret encryption and owner-only file permissions.

DPAPI binds a secret to the current Windows user. An optional ``entropy`` value (see
``disbott/vault.py``) adds a second key that must be supplied to decrypt, which is how stored
secrets are additionally bound to the Disbott app password.

Owner-only permissions are applied in-process with ``SetNamedSecurityInfoW`` using the current
user's SID (never ``%USERNAME%``, which comes from the environment), and new private files are
created with that DACL already in place so there is no window where they inherit the parent
folder's permissions.
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import BinaryIO

from .exceptions import DisbottError

_LOG = logging.getLogger("disbott.dpapi")

_DPAPI_PREFIX = "dpapi:"
# DPAPI with additional entropy (the vault key derived from the app password).
_DPAPI_VAULT_PREFIX = "dpapi+k1:"


class VaultLockedError(DisbottError):
    """A secret is bound to the app password, but the app is locked (no vault key in memory)."""

    def __init__(self, message: str = "This data is protected by the Disbott app password; unlock the app first.") -> None:
        super().__init__(
            message,
            code="ERR_VAULT_LOCKED",
            remediation="Unlock Disbott with your app password, then retry.",
        )


# ---------------------------------------------------------------------------------- permissions
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_TOKEN_QUERY = 0x0008
_TOKEN_USER_CLASS = 1
_SDDL_REVISION_1 = 1


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


_cached_sid: str | None = None


def current_user_sid() -> str:
    """Return the current process user's SID string (e.g. ``S-1-5-21-...``) from the access token."""
    global _cached_sid
    if _cached_sid:
        return _cached_sid
    if sys.platform != "win32":
        raise DisbottError("SIDs are only available on Windows.", code="ERR_UNSUPPORTED_PLATFORM")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    ]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise DisbottError(f"OpenProcessToken failed ({ctypes.get_last_error()}).", code="ERR_ACL")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, buf, needed, ctypes.byref(needed)):
            raise DisbottError(f"GetTokenInformation failed ({ctypes.get_last_error()}).", code="ERR_ACL")
        # TOKEN_USER starts with SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        sid_str = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(sid_str)):
            raise DisbottError(f"ConvertSidToStringSidW failed ({ctypes.get_last_error()}).", code="ERR_ACL")
        try:
            value = str(sid_str.value)
        finally:
            kernel32.LocalFree(sid_str)
    finally:
        kernel32.CloseHandle(token)
    _cached_sid = value
    return value


def _owner_only_sddl(*, is_dir: bool) -> str:
    # D:P = protected DACL (no inheritance from the parent); one ACE: full access for this user.
    # Directories pass the ACE on to files and subfolders (OICI) so new files are private too.
    inherit = "OICI" if is_dir else ""
    return f"D:P(A;{inherit};FA;;;{current_user_sid()})"


def _security_descriptor(sddl: str) -> ctypes.c_void_p:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG)
    ]
    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _SDDL_REVISION_1, ctypes.byref(sd), None
    ):
        raise DisbottError(f"Could not build a security descriptor ({ctypes.get_last_error()}).", code="ERR_ACL")
    return sd


def _set_owner_only_dacl(path: Path, *, is_dir: bool) -> None:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)
    ]
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    sd = _security_descriptor(_owner_only_sddl(is_dir=is_dir))
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise DisbottError(f"GetSecurityDescriptorDacl failed ({ctypes.get_last_error()}).", code="ERR_ACL")
        rc = advapi32.SetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl,
            None,
        )
        if rc != 0:
            raise DisbottError(f"SetNamedSecurityInfoW failed with Windows error {rc}.", code="ERR_ACL")
    finally:
        kernel32.LocalFree(sd)


def _icacls_fallback(path: Path, *, is_dir: bool) -> None:
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    icacls = Path(system_root) / "System32" / "icacls.exe"
    sid = current_user_sid()
    grant = f"*{sid}:(OI)(CI)F" if is_dir else f"*{sid}:F"
    proc = subprocess.run(
        [str(icacls), str(path), "/inheritance:r", "/grant:r", grant],
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise DisbottError(f"icacls exited with {proc.returncode}.", code="ERR_ACL")


def apply_restrictive_permissions(path: Path, *, is_dir: bool = False) -> bool:
    """Restrict ``path`` to the current user (owner-only DACL on Windows, 0o600/0o700 elsewhere).

    Returns True on success. Failures are logged as warnings (they used to be silently ignored).
    """
    try:
        if sys.platform == "win32":
            try:
                _set_owner_only_dacl(path, is_dir=is_dir)
            except Exception as exc:
                _LOG.debug("SetNamedSecurityInfoW failed for %s (%s); trying icacls.", path, exc)
                _icacls_fallback(path, is_dir=is_dir)
        else:
            os.chmod(path, 0o700 if is_dir else 0o600)
        return True
    except Exception as exc:
        _LOG.warning("Could not restrict permissions on %s: %s", path, exc)
        return False


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and make it owner-only, so files created inside inherit that."""
    path.mkdir(parents=True, exist_ok=True)
    apply_restrictive_permissions(path, is_dir=True)
    return path


def create_private_file(path: Path) -> BinaryIO:
    """Create a NEW file that is owner-only from the moment it exists, opened for binary writing.

    Fails if ``path`` already exists (callers write to a unique temp name, then ``os.replace``,
    which keeps the temp file's security descriptor).
    """
    if sys.platform != "win32":
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        return os.fdopen(fd, "wb")

    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_SecurityAttributes),
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    generic_write = 0x40000000
    create_new = 1
    file_attribute_normal = 0x80
    invalid_handle = wintypes.HANDLE(-1).value
    try:
        sd = _security_descriptor(_owner_only_sddl(is_dir=False))
    except Exception as exc:
        _LOG.warning("Could not build an owner-only descriptor for %s (%s); applying it after creation.", path, exc)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_BINARY)
        apply_restrictive_permissions(path)
        return os.fdopen(fd, "wb")
    try:
        sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), sd, False)
        handle = kernel32.CreateFileW(
            str(path), generic_write, 0, ctypes.byref(sa), create_new, file_attribute_normal, None
        )
        if handle == invalid_handle or handle is None:
            err = ctypes.get_last_error()
            if err in (80, 183):  # ERROR_FILE_EXISTS / ERROR_ALREADY_EXISTS
                raise FileExistsError(str(path))
            raise OSError(f"CreateFileW failed for {path} (Windows error {err}).")
    finally:
        kernel32.LocalFree(sd)
    fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    return os.fdopen(fd, "wb")


# ---------------------------------------------------------------------------------- DPAPI
class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _make_blob(data: bytes) -> tuple[_DataBlob, ctypes.Array[ctypes.c_ubyte]]:
    buf = (ctypes.c_ubyte * max(1, len(data))).from_buffer_copy(data or b"\0")
    blob = _DataBlob(len(data), buf)
    return blob, buf


def protect_bytes(data: bytes, *, entropy: bytes | None = None) -> bytes:
    """Encrypt raw bytes with the current user's DPAPI key (plus optional entropy)."""
    if sys.platform != "win32":
        raise DisbottError(
            "DPAPI secret protection is only supported on Windows.",
            code="ERR_UNSUPPORTED_PLATFORM",
        )
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _buf = _make_blob(data)
    ent_blob = None
    _ent_buf = None
    if entropy:
        ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "DisbottSecret",
        ctypes.byref(ent_blob) if ent_blob is not None else None,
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
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def unprotect_bytes(encrypted: bytes, *, entropy: bytes | None = None) -> bytes:
    """Decrypt DPAPI bytes for the current user (the same entropy used to encrypt is required)."""
    if sys.platform != "win32":
        raise DisbottError(
            "DPAPI secret decryption is only supported on Windows.",
            code="ERR_UNSUPPORTED_PLATFORM",
        )
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _buf = _make_blob(encrypted)
    ent_blob = None
    _ent_buf = None
    if entropy:
        ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob) if ent_blob is not None else None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    )
    if not ok:
        raise DisbottError(
            f"Windows DPAPI CryptUnprotectData failed (win32 error {ctypes.GetLastError()}).",
            code="ERR_DPAPI_UNPROTECT",
            remediation="The data may have been saved under a different Windows user or app password.",
        )
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def is_vault_sealed(protected: str) -> bool:
    """True when ``protected`` needs the app-password vault key to decrypt."""
    return str(protected or "").startswith(_DPAPI_VAULT_PREFIX)


def protect_secret(plaintext: str, *, use_vault: bool = False, vault_key: bytes | None = None) -> str:
    """Encrypt a secret string with DPAPI.

    With ``use_vault=True`` the value is also bound to the app password (``vault_key``, or the
    process vault key when unlocked). Without a key it falls back to plain DPAPI.
    """
    if not plaintext:
        return ""
    key = vault_key
    if use_vault and key is None:
        from . import vault

        key = vault.current_key()
    raw = protect_bytes(plaintext.encode("utf-8"), entropy=key)
    prefix = _DPAPI_VAULT_PREFIX if key else _DPAPI_PREFIX
    return prefix + base64.b64encode(raw).decode("ascii")


def unprotect_secret(
    protected: str,
    *,
    require_dpapi_on_windows: bool = False,
    vault_key: bytes | None = None,
) -> str:
    """Decrypt a DPAPI-protected secret string (vault-sealed values need the app unlocked)."""
    if not protected:
        return ""
    if protected.startswith(_DPAPI_VAULT_PREFIX):
        from . import vault

        key = vault_key or vault.current_key()
        if not key:
            raise VaultLockedError()
        encoded = protected[len(_DPAPI_VAULT_PREFIX) :]
        entropy: bytes | None = key
    elif protected.startswith(_DPAPI_PREFIX):
        encoded = protected[len(_DPAPI_PREFIX) :]
        entropy = None
    else:
        if require_dpapi_on_windows and sys.platform == "win32":
            raise DisbottError(
                "Expected a Windows DPAPI-protected secret, found unencrypted data.",
                code="ERR_DPAPI_FORMAT",
                remediation="Re-save the secret or re-create configuration to restore DPAPI protection.",
            )
        return protected

    try:
        encrypted = base64.b64decode(encoded.encode("ascii"))
    except Exception as exc:
        raise DisbottError(
            f"Invalid encrypted secret format: {exc}",
            code="ERR_DPAPI_FORMAT",
            remediation="Re-enter the token in Settings to regenerate the encrypted secret.",
        ) from exc
    return unprotect_bytes(encrypted, entropy=entropy).decode("utf-8")
