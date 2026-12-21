"""Who made a helper program, and may Disbott run it (audit M2).

7-Zip and the Bitwarden CLI receive archive passwords and the vault session, so a swapped binary
would get everything. The location allowlist in ``config.py`` limits *where* they may live; this
module checks *what* is there:

- a broken or untrusted signature is always refused;
- a valid signature from the expected publisher is accepted;
- otherwise (unsigned, or signed by someone else) the file is accepted if only an administrator
  can replace it (Program Files), or if the user approved exactly this file with the app password.

The official 7-Zip build is not signed and npm installs ``bw`` as a script, so "unsigned" cannot
simply mean "refused". For ``bw.cmd`` the approval covers the script only, not the Node files it runs.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
from pathlib import Path
import sys
from typing import Mapping

from .hashing import compute_sha256

_LOG = logging.getLogger("disbott.signatures")

SEVENZIP = "sevenzip"
BITWARDEN = "bitwarden"
PROGRAM_LABELS = {SEVENZIP: "7-Zip", BITWARDEN: "Bitwarden CLI"}
_EXPECTED_PUBLISHERS = {SEVENZIP: frozenset({"Igor Pavlov"}), BITWARDEN: frozenset({"Bitwarden Inc."})}


@dataclass(frozen=True)
class Signature:
    status: str  # valid | unsigned | invalid | unsupported (not Windows)
    publisher: str = ""


@dataclass(frozen=True)
class ProgramTrust:
    """Whether a program may run. ``note`` explains anything the user should keep seeing."""

    path: Path
    allowed: bool
    needs_approval: bool = False
    note: str = ""


# ---------------------------------------------------------------------------------- WinVerifyTrust
class _Guid(ctypes.Structure):
    _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]


class _FileInfo(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pcwszFilePath", wintypes.LPCWSTR),
        ("hFile", wintypes.HANDLE),
        ("pgKnownSubject", ctypes.c_void_p),
    ]


class _TrustData(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pPolicyCallbackData", ctypes.c_void_p),
        ("pSIPClientData", ctypes.c_void_p),
        ("dwUIChoice", wintypes.DWORD),
        ("fdwRevocationChecks", wintypes.DWORD),
        ("dwUnionChoice", wintypes.DWORD),
        ("pFile", ctypes.POINTER(_FileInfo)),
        ("dwStateAction", wintypes.DWORD),
        ("hWVTStateData", wintypes.HANDLE),
        ("pwszURLReference", wintypes.LPCWSTR),
        ("dwProvFlags", wintypes.DWORD),
        ("dwUIContext", wintypes.DWORD),
        ("pSignatureSettings", ctypes.c_void_p),
    ]


class _ProviderCert(ctypes.Structure):
    _fields_ = [("cbStruct", wintypes.DWORD), ("pCert", ctypes.c_void_p)]  # only the leading members


_GENERIC_VERIFY_V2 = (0x00AAC56B, 0xCD44, 0x11D0, (0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))
_UI_NONE = 2
_CHOICE_FILE = 1
_STATE_VERIFY = 1
_STATE_CLOSE = 2
_CACHE_ONLY_URL_RETRIEVAL = 0x1000  # never go online for this check
_DISABLE_MD2_MD4 = 0x2000
# No signature, or a file type that cannot carry one (.cmd). Everything else that is not 0 is "invalid".
_UNSIGNED_CODES = frozenset({0x800B0100, 0x800B0003, 0x800B0001})
_CERT_NAME_SIMPLE_DISPLAY_TYPE = 4


def _verify_with_windows(path: Path) -> Signature:
    wintrust = ctypes.WinDLL("wintrust")
    crypt32 = ctypes.WinDLL("crypt32")
    wintrust.WinVerifyTrust.argtypes = [wintypes.HWND, ctypes.POINTER(_Guid), ctypes.POINTER(_TrustData)]
    wintrust.WinVerifyTrust.restype = ctypes.c_long
    wintrust.WTHelperProvDataFromStateData.argtypes = [wintypes.HANDLE]
    wintrust.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvSignerFromChain.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
    ]
    wintrust.WTHelperGetProvSignerFromChain.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvCertFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    wintrust.WTHelperGetProvCertFromChain.restype = ctypes.POINTER(_ProviderCert)
    crypt32.CertGetNameStringW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD
    ]
    crypt32.CertGetNameStringW.restype = wintypes.DWORD

    a, b, c, d = _GENERIC_VERIFY_V2
    action = _Guid(a, b, c, (ctypes.c_ubyte * 8)(*d))
    info = _FileInfo(ctypes.sizeof(_FileInfo), str(path), None, None)
    data = _TrustData()
    data.cbStruct = ctypes.sizeof(_TrustData)
    data.dwUIChoice = _UI_NONE
    data.dwUnionChoice = _CHOICE_FILE
    data.pFile = ctypes.pointer(info)
    data.dwStateAction = _STATE_VERIFY
    data.dwProvFlags = _CACHE_ONLY_URL_RETRIEVAL | _DISABLE_MD2_MD4
    no_window = wintypes.HWND(-1)
    code = wintrust.WinVerifyTrust(no_window, ctypes.byref(action), ctypes.byref(data)) & 0xFFFFFFFF
    try:
        if code in _UNSIGNED_CODES:
            return Signature("unsigned")
        if code != 0:
            _LOG.warning("Signature check of %s failed with 0x%08X.", path, code)
            return Signature("invalid")
        publisher = ""
        provider = wintrust.WTHelperProvDataFromStateData(data.hWVTStateData)
        signer = wintrust.WTHelperGetProvSignerFromChain(provider, 0, False, 0) if provider else None
        cert = wintrust.WTHelperGetProvCertFromChain(signer, 0) if signer else None
        if cert:
            buf = ctypes.create_unicode_buffer(256)
            crypt32.CertGetNameStringW(cert.contents.pCert, _CERT_NAME_SIMPLE_DISPLAY_TYPE, 0, None, buf, 256)
            publisher = buf.value
        return Signature("valid", publisher)
    finally:
        data.dwStateAction = _STATE_CLOSE
        wintrust.WinVerifyTrust(no_window, ctypes.byref(action), ctypes.byref(data))


def _file_key(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    return str(path), st.st_mtime_ns, st.st_size


_signature_cache: dict[tuple[str, int, int], Signature] = {}
_hash_cache: dict[tuple[str, int, int], str] = {}


def read_signature(path: Path, *, cached: bool = False) -> Signature:
    """Check the Authenticode signature of ``path``.

    ``cached`` reuses the last answer while time and size are unchanged. That is for drawing the page
    only: a file can be swapped without changing either, so jobs always check again.
    """
    if sys.platform != "win32":
        return Signature("unsupported")
    key = _file_key(path)
    if cached and key in _signature_cache:
        return _signature_cache[key]
    result = _verify_with_windows(path)
    _signature_cache[key] = result
    return result


def program_sha256(path: Path, *, cached: bool = False) -> str:
    key = _file_key(path)
    if cached and key in _hash_cache:
        return _hash_cache[key]
    _hash_cache[key] = digest = compute_sha256(path)
    return digest


# ---------------------------------------------------------------------------------- policy
def _admin_only_dirs() -> list[Path]:
    """Program Files, from the machine registry: environment variables can be set by any program."""
    import winreg

    out: list[Path] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion") as key:
            for name in ("ProgramFilesDir", "ProgramFilesDir (x86)", "ProgramW6432Dir"):
                try:
                    out.append(Path(str(winreg.QueryValueEx(key, name)[0])).resolve())
                except OSError:
                    continue
    except OSError:
        _LOG.warning("Could not read the Program Files location from the registry.")
    return out


def _is_admin_only(path: Path) -> bool:
    resolved = path.resolve()
    return any(resolved.is_relative_to(d) for d in _admin_only_dirs())


def check_program(
    kind: str, path: Path, *, approvals: Mapping[str, Mapping[str, str]], cached: bool = False
) -> ProgramTrust:
    """Decide whether the ``kind`` program at ``path`` may run. ``approvals`` maps kind to path and sha256."""
    label = PROGRAM_LABELS[kind]
    try:
        sig = read_signature(path, cached=cached)
        if sig.status == "unsupported":
            return ProgramTrust(path, True)
        if sig.status == "invalid":
            return ProgramTrust(
                path, False, note=f"The signature of {path} is not valid: the file was changed or its certificate is not trusted."
            )
        if sig.status == "valid" and sig.publisher in _EXPECTED_PUBLISHERS[kind]:
            return ProgramTrust(path, True)
        who = f"signed by {sig.publisher or 'an unknown publisher'}" if sig.status == "valid" else "not signed"
        if _is_admin_only(path):
            return ProgramTrust(
                path, True, note=f"This {label} is {who}. It is accepted because only an administrator can change that folder."
            )
        approved = approvals.get(kind) or {}
        if approved.get("path") == str(path) and approved.get("sha256") == program_sha256(path, cached=cached):
            return ProgramTrust(path, True, note=f"This {label} is {who}. You approved exactly this file.")
        changed = " It changed since you approved it." if approved.get("path") == str(path) else ""
        return ProgramTrust(
            path, False, needs_approval=True, note=f"This {label} is {who}, so it needs your approval before it can run.{changed}"
        )
    except OSError as exc:
        return ProgramTrust(path, False, note=f"Could not check {path}: {exc}")
