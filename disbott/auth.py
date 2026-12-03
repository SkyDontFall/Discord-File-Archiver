"""Application authentication with Argon2id (scrypt fallback), DPAPI protection, and brute-force lockout."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import getpass as _getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from typing import Any, Callable

from .dpapi import protect_secret, unprotect_secret
from .exceptions import AuthError, AuthLockedError
from .logging_utils import register_secret
from .models import save_json_atomic

try:
    from argon2 import PasswordHasher as _Argon2PasswordHasher
    from argon2.exceptions import VerifyMismatchError as _Argon2VerifyMismatchError
    from argon2.low_level import Type as _Argon2Type

    _HAS_ARGON2 = True
except ImportError:  # pragma: no cover - fallback tested explicitly
    _Argon2PasswordHasher = None  # type: ignore[assignment,misc]
    _Argon2VerifyMismatchError = Exception  # type: ignore[assignment,misc]
    _Argon2Type = None  # type: ignore[assignment]
    _HAS_ARGON2 = False

MIN_PASSWORD_LENGTH = 10
MAX_FREE_ATTEMPTS = 5
_LOCKOUT_STEPS_SECONDS = (30, 60, 120, 300)
_WEAK_PASSWORDS = frozenset(
    {
        "password123",
        "password1234",
        "1234567890",
        "qwerty1234",
        "letmein123",
        "admin12345",
        "disbott123",
    }
)


def _apply_restrictive_permissions(path: Path) -> None:
    """Restrict auth.json access to the current Windows user (best-effort) or chmod 0o600."""
    try:
        if sys.platform == "win32":
            username = os.environ.get("USERNAME")
            if username:
                subprocess.run(
                    ["icacls", str(path), "/inheritance:r", "/grant:r", f"{username}:F"],
                    capture_output=True,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        else:
            os.chmod(path, 0o600)
    except Exception:
        pass


def validate_password_strength(password: str) -> None:
    """Enforce minimum password length and character diversity on setup."""
    if not password or len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(
            f"App password must be at least {MIN_PASSWORD_LENGTH} characters long.",
            code="ERR_AUTH_WEAK_PASSWORD",
            remediation="Use at least 10 characters mixing letters, numbers, or symbols.",
        )
    if password.strip() != password or not password.strip():
        raise AuthError(
            "App password cannot start/end with whitespace or be blank.",
            code="ERR_AUTH_WEAK_PASSWORD",
        )
    if password.lower() in _WEAK_PASSWORDS:
        raise AuthError(
            "That password is too common.",
            code="ERR_AUTH_WEAK_PASSWORD",
            remediation="Choose a unique passphrase you do not reuse elsewhere.",
        )
    classes = sum(
        [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        ]
    )
    if classes < 2:
        raise AuthError(
            "App password must include at least 2 character types (e.g., upper/lower/digits/symbols).",
            code="ERR_AUTH_WEAK_PASSWORD",
            remediation="Combine letters with numbers or symbols.",
        )


def _hash_password(password: str, salt: bytes, *, force_scrypt: bool = False) -> tuple[str, str]:
    """Derive a password hash using OWASP Argon2id or hashlib.scrypt fallback."""
    register_secret(password)
    if _HAS_ARGON2 and not force_scrypt:
        # Combine per-install CSPRNG salt with Argon2id internal 16-byte CSPRNG salt
        # so both the explicit install salt and PHC salt are bound to verification.
        ph = _Argon2PasswordHasher(
            time_cost=3,
            memory_cost=65536,
            parallelism=2,
            hash_len=32,
            salt_len=16,
            type=_Argon2Type.ID,
        )
        salted_input = _bind_install_salt(password, salt)
        return "argon2id", ph.hash(salted_input)

    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return "scrypt", base64.b64encode(derived).decode("ascii")


def _bind_install_salt(password: str, salt: bytes) -> str:
    """Bind per-install 16-byte salt into Argon2id input deterministically."""
    return base64.b64encode(salt).decode("ascii") + ":" + password


def _verify_hash(password: str, kdf: str, stored_hash: str, salt: bytes) -> bool:
    """Verify password in constant time without leaking timing differences."""
    register_secret(password)
    if kdf == "argon2id":
        if not _HAS_ARGON2 or _Argon2PasswordHasher is None:
            raise AuthError(
                "Auth metadata uses Argon2id, but 'argon2-cffi' is not installed.",
                code="ERR_MISSING_DEPENDENCY",
                remediation="Install argon2-cffi in .venv (pip install argon2-cffi).",
            )
        ph = _Argon2PasswordHasher()
        try:
            return bool(ph.verify(stored_hash, _bind_install_salt(password, salt)))
        except _Argon2VerifyMismatchError:
            return False
        except Exception:
            return False

    if kdf == "scrypt":
        try:
            expected = base64.b64decode(stored_hash.encode("ascii"))
            actual = hashlib.scrypt(
                password.encode("utf-8"),
                salt=salt,
                n=2**14,
                r=8,
                p=1,
                dklen=len(expected),
            )
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False

    return False


@dataclass
class AuthRecord:
    """Persisted authentication metadata protected via Windows DPAPI when available."""

    kdf: str
    salt_b64: str
    password_hash: str
    failed_attempts: int = 0
    lockout_until: float = 0.0
    idle_lock_minutes: int = 15
    lock_on_minimize: bool = False
    lock_on_session_lock: bool = True
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "kdf": self.kdf,
            "salt_b64": self.salt_b64,
            "password_hash": self.password_hash,
            "failed_attempts": self.failed_attempts,
            "lockout_until": self.lockout_until,
            "idle_lock_minutes": self.idle_lock_minutes,
            "lock_on_minimize": self.lock_on_minimize,
            "lock_on_session_lock": self.lock_on_session_lock,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AuthRecord":
        return cls(
            version=int(data.get("version", 1)),
            kdf=str(data["kdf"]),
            salt_b64=str(data["salt_b64"]),
            password_hash=str(data["password_hash"]),
            failed_attempts=int(data.get("failed_attempts", 0)),
            lockout_until=float(data.get("lockout_until", 0.0)),
            idle_lock_minutes=int(data.get("idle_lock_minutes", 15)),
            lock_on_minimize=bool(data.get("lock_on_minimize", False)),
            lock_on_session_lock=bool(data.get("lock_on_session_lock", True)),
        )


class AppAuthManager:
    """Manages local Disbott app password setup, verification, and brute-force lockout."""

    def __init__(self, base_dir: Path, *, clock: Callable[[], float] | None = None) -> None:
        self.base_dir = base_dir
        self.auth_path = base_dir / "auth.json"
        self._clock = clock or time.time

    def is_configured(self) -> bool:
        return self.auth_path.is_file()

    def load_record(self) -> AuthRecord | None:
        if not self.auth_path.is_file():
            return None
        try:
            raw = json.loads(self.auth_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise AuthError(
                f"Corrupted auth metadata in {self.auth_path}: {exc}",
                code="ERR_AUTH_CORRUPTED",
            ) from exc

        if isinstance(raw, dict) and "dpapi_auth" in raw:
            decrypted = unprotect_secret(str(raw["dpapi_auth"]))
            payload = json.loads(decrypted)
            return AuthRecord.from_dict(payload)
        if isinstance(raw, dict):
            return AuthRecord.from_dict(raw)
        raise AuthError("Invalid auth.json format.", code="ERR_AUTH_CORRUPTED")

    def save_record(self, record: AuthRecord) -> Path:
        inner = record.to_dict()
        if sys.platform == "win32":
            payload: dict[str, Any] = {
                "version": 1,
                "protected": "dpapi",
                "dpapi_auth": protect_secret(json.dumps(inner)),
            }
        else:
            payload = inner
        save_json_atomic(self.auth_path, payload)
        _apply_restrictive_permissions(self.auth_path)
        return self.auth_path

    def setup_password(
        self,
        password: str,
        *,
        idle_lock_minutes: int = 15,
        lock_on_minimize: bool = False,
        lock_on_session_lock: bool = True,
        force_scrypt: bool = False,
    ) -> AuthRecord:
        """Create and persist a salted Argon2id (or scrypt) password hash."""
        validate_password_strength(password)
        salt = secrets.token_bytes(16)
        kdf, pw_hash = _hash_password(password, salt, force_scrypt=force_scrypt)
        rec = AuthRecord(
            kdf=kdf,
            salt_b64=base64.b64encode(salt).decode("ascii"),
            password_hash=pw_hash,
            failed_attempts=0,
            lockout_until=0.0,
            idle_lock_minutes=max(1, int(idle_lock_minutes)),
            lock_on_minimize=bool(lock_on_minimize),
            lock_on_session_lock=bool(lock_on_session_lock),
        )
        self.save_record(rec)
        return rec

    def change_password(self, current_password: str, new_password: str) -> AuthRecord:
        self.verify_password(current_password)
        rec = self.load_record()
        assert rec is not None
        return self.setup_password(
            new_password,
            idle_lock_minutes=rec.idle_lock_minutes,
            lock_on_minimize=rec.lock_on_minimize,
            lock_on_session_lock=rec.lock_on_session_lock,
        )

    def remaining_lockout_seconds(self) -> int:
        rec = self.load_record()
        if rec is None:
            return 0
        rem = rec.lockout_until - self._clock()
        return max(0, int(rem + 0.999)) if rem > 0 else 0

    def verify_password(self, password: str) -> bool:
        """Verify app password with exponential lockout after repeated failures."""
        rec = self.load_record()
        if rec is None:
            raise AuthError(
                "App password is not configured yet.",
                code="ERR_AUTH_NOT_CONFIGURED",
            )

        now = self._clock()
        if rec.lockout_until > now:
            wait_s = max(1, int(rec.lockout_until - now + 0.999))
            raise AuthLockedError(
                f"Too many failed attempts. Try again in {wait_s}s.",
                remediation=f"Wait {wait_s} seconds before retrying your app password.",
                details={"retry_after_seconds": wait_s, "failed_attempts": rec.failed_attempts},
            )

        salt = base64.b64decode(rec.salt_b64.encode("ascii"))
        if _verify_hash(password, rec.kdf, rec.password_hash, salt):
            if rec.failed_attempts != 0 or rec.lockout_until != 0.0:
                rec.failed_attempts = 0
                rec.lockout_until = 0.0
                self.save_record(rec)
            return True

        rec.failed_attempts += 1
        if rec.failed_attempts >= MAX_FREE_ATTEMPTS:
            step_idx = min(
                len(_LOCKOUT_STEPS_SECONDS) - 1,
                rec.failed_attempts - MAX_FREE_ATTEMPTS,
            )
            cooldown = _LOCKOUT_STEPS_SECONDS[step_idx]
            rec.lockout_until = now + cooldown
            self.save_record(rec)
            raise AuthLockedError(
                f"Incorrect password. Locked out for {cooldown}s after {rec.failed_attempts} failed attempts.",
                remediation=f"Wait {cooldown} seconds before attempting unlock again.",
                details={"retry_after_seconds": cooldown, "failed_attempts": rec.failed_attempts},
            )

        self.save_record(rec)
        return False


def verify_cli_auth_if_configured(
    base_dir: Path,
    *,
    prompt_fn: Callable[[str], str] | None = None,
) -> None:
    """Gate CLI commands behind app password verification when auth.json exists."""
    mgr = AppAuthManager(base_dir)
    if not mgr.is_configured():
        return

    rem = mgr.remaining_lockout_seconds()
    if rem > 0:
        raise AuthLockedError(
            f"App authentication is temporarily locked. Try again in {rem}s.",
            details={"retry_after_seconds": rem},
        )

    ask = prompt_fn or _getpass.getpass
    entered = ask("Disbott App Password: ")
    if not entered:
        raise AuthError(
            "App password is required to run this command.",
            code="ERR_AUTH_REQUIRED",
        )
    register_secret(entered)
    if not mgr.verify_password(entered):
        raise AuthError(
            "Incorrect Disbott app password.",
            code="ERR_AUTH_INVALID",
            remediation="Re-run the command and enter the correct Disbott app password.",
        )
