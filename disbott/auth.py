"""Application authentication with Argon2id (scrypt fallback), DPAPI protection, and brute-force lockout."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import getpass as _getpass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

from . import vault
from .dpapi import is_vault_sealed, protect_bytes, protect_secret, unprotect_bytes, unprotect_secret
from .exceptions import AuthError, AuthLockedError, DisbottError
from .logging_utils import register_secret
from .models import save_json_atomic

try:
    from argon2 import PasswordHasher as _Argon2PasswordHasher
    from argon2.exceptions import VerifyMismatchError as _Argon2VerifyMismatchError
    from argon2.low_level import Type as _Argon2Type
    from argon2.low_level import hash_secret_raw as _argon2_hash_secret_raw

    _HAS_ARGON2 = True
except ImportError:  # pragma: no cover - fallback tested explicitly
    _Argon2PasswordHasher = None  # type: ignore[assignment,misc]
    _Argon2VerifyMismatchError = Exception  # type: ignore[assignment,misc]
    _Argon2Type = None  # type: ignore[assignment]
    _argon2_hash_secret_raw = None  # type: ignore[assignment]
    _HAS_ARGON2 = False

_LOG = logging.getLogger("disbott.auth")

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
    if kdf == "argon2id":
        if not _HAS_ARGON2 or _Argon2PasswordHasher is None:
            raise AuthError(
                "Auth metadata uses Argon2id, but 'argon2-cffi' is not installed.",
                code="ERR_MISSING_DEPENDENCY",
                remediation="Install argon2-cffi in .venv (pip install argon2-cffi).",
            )
        ph = _Argon2PasswordHasher()
        try:
            ok = bool(ph.verify(stored_hash, _bind_install_salt(password, salt)))
            if ok:
                register_secret(password)
            return ok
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
            ok = hmac.compare_digest(actual, expected)
            if ok:
                register_secret(password)
            return ok
        except Exception:
            return False

    return False


def _derive_kek(password: str, salt: bytes, kdf: str) -> bytes:
    """Derive the 32-byte key-encryption key that unwraps the vault data key."""
    if kdf == "argon2id":
        if _argon2_hash_secret_raw is None or _Argon2Type is None:
            raise AuthError(
                "Auth metadata uses Argon2id, but 'argon2-cffi' is not installed.",
                code="ERR_MISSING_DEPENDENCY",
                remediation="Install argon2-cffi in .venv (pip install argon2-cffi).",
            )
        return _argon2_hash_secret_raw(
            secret=password.encode("utf-8"),
            salt=salt,
            time_cost=3,
            memory_cost=65536,
            parallelism=2,
            hash_len=32,
            type=_Argon2Type.ID,
        )
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)


def _wrap_data_key(dek: bytes, kek: bytes) -> str:
    if sys.platform == "win32":
        return "dpapi+kek:" + base64.b64encode(protect_bytes(dek, entropy=kek)).decode("ascii")
    # Off Windows there is no DPAPI: XOR with the KEK (both are 32 random-looking bytes) plus an
    # HMAC check so a wrong password is detected. auth.json is 0o600 there.
    mac = hmac.new(kek, b"disbott-dek" + dek, hashlib.sha256).digest()
    wrapped = bytes(a ^ b for a, b in zip(dek, kek))
    return "xor+kek:" + base64.b64encode(wrapped + mac).decode("ascii")


def _unwrap_data_key(wrapped: str, kek: bytes) -> bytes:
    if wrapped.startswith("dpapi+kek:"):
        return unprotect_bytes(base64.b64decode(wrapped[len("dpapi+kek:") :]), entropy=kek)
    if wrapped.startswith("xor+kek:"):
        raw = base64.b64decode(wrapped[len("xor+kek:") :])
        dek = bytes(a ^ b for a, b in zip(raw[:32], kek))
        expected = hmac.new(kek, b"disbott-dek" + dek, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, raw[32:]):
            raise AuthError("The vault key does not match this password.", code="ERR_AUTH_VAULT")
        return dek
    raise AuthError("Unknown vault key format in auth.json.", code="ERR_AUTH_CORRUPTED")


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
    # Vault data key (see vault.py), wrapped with a key derived from the app password.
    kek_salt_b64: str = ""
    wrapped_dek: str = ""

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
            "kek_salt_b64": self.kek_salt_b64,
            "wrapped_dek": self.wrapped_dek,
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
            kek_salt_b64=str(data.get("kek_salt_b64", "") or ""),
            wrapped_dek=str(data.get("wrapped_dek", "") or ""),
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
            decrypted = unprotect_secret(str(raw["dpapi_auth"]), require_dpapi_on_windows=True)
            payload = json.loads(decrypted)
            return AuthRecord.from_dict(payload)
        if isinstance(raw, dict) and sys.platform != "win32":
            return AuthRecord.from_dict(raw)
        raise AuthError("Invalid or unprotected auth.json format.", code="ERR_AUTH_CORRUPTED")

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
        save_json_atomic(self.auth_path, payload, private=True)
        return self.auth_path

    def setup_password(
        self,
        password: str,
        *,
        idle_lock_minutes: int = 15,
        lock_on_minimize: bool = False,
        lock_on_session_lock: bool = True,
        force_scrypt: bool = False,
        data_key: bytes | None = None,
    ) -> AuthRecord:
        """Create and persist a salted Argon2id (or scrypt) password hash and a vault data key.

        ``data_key`` keeps an existing vault key (password change); otherwise a new one is made.
        The data key is also unlocked in memory, since the caller has just proven the password.
        """
        validate_password_strength(password)
        salt = secrets.token_bytes(16)
        kdf, pw_hash = _hash_password(password, salt, force_scrypt=force_scrypt)
        dek = data_key or secrets.token_bytes(32)
        kek_salt = secrets.token_bytes(16)
        rec = AuthRecord(
            kdf=kdf,
            salt_b64=base64.b64encode(salt).decode("ascii"),
            password_hash=pw_hash,
            failed_attempts=0,
            lockout_until=0.0,
            idle_lock_minutes=max(1, int(idle_lock_minutes)),
            lock_on_minimize=bool(lock_on_minimize),
            lock_on_session_lock=bool(lock_on_session_lock),
            kek_salt_b64=base64.b64encode(kek_salt).decode("ascii"),
            wrapped_dek=_wrap_data_key(dek, _derive_kek(password, kek_salt, kdf)),
        )
        self.save_record(rec)
        vault.unlock(dek)
        return rec

    def change_password(self, current_password: str, new_password: str) -> AuthRecord:
        """Re-wrap the same vault data key under the new password (stored secrets stay readable)."""
        if not self.verify_password(current_password):
            raise AuthError("Current app password is incorrect.", code="ERR_AUTH_INVALID")
        dek = self.open_vault(current_password)
        rec = self.load_record()
        assert rec is not None
        return self.setup_password(
            new_password,
            idle_lock_minutes=rec.idle_lock_minutes,
            lock_on_minimize=rec.lock_on_minimize,
            lock_on_session_lock=rec.lock_on_session_lock,
            data_key=dek,
        )

    def open_vault(self, password: str) -> bytes:
        """Unwrap the vault data key with a password that ``verify_password`` already accepted.

        Installs from before the vault existed have no wrapped key: one is created now (the
        caller then re-saves config and tracker state so they become bound to the password).
        Returns the key and holds it in ``vault`` until the app locks.
        """
        rec = self.load_record()
        if rec is None:
            raise AuthError("App password is not configured yet.", code="ERR_AUTH_NOT_CONFIGURED")
        if rec.wrapped_dek and rec.kek_salt_b64:
            kek = _derive_kek(password, base64.b64decode(rec.kek_salt_b64), rec.kdf)
            try:
                dek = _unwrap_data_key(rec.wrapped_dek, kek)
            except DisbottError as exc:
                raise AuthError(
                    "Could not open the stored secrets with this password.",
                    code="ERR_AUTH_VAULT",
                    remediation="auth.json may be damaged. Use 'Reset stored secrets' on the lock screen.",
                ) from exc
        else:
            dek = secrets.token_bytes(32)
            kek_salt = secrets.token_bytes(16)
            rec.kek_salt_b64 = base64.b64encode(kek_salt).decode("ascii")
            rec.wrapped_dek = _wrap_data_key(dek, _derive_kek(password, kek_salt, rec.kdf))
            self.save_record(rec)
            _LOG.info("Created the app-password vault key (upgrading an older install).")
        vault.unlock(dek)
        return dek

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


_CORRUPT_CONFIG_GLOB = "config.json.corrupt-*"
_SEALED_DATA_FILES = (("tracker_state.json", "tracker state"), ("private_titles.json", "private title map"))


def stored_secrets_exist(base_dir: Path) -> bool:
    """True when config.json holds a bot token or the tracker state file exists (read without decrypting)."""
    cfg_path = base_dir / "config.json"
    bot_data = "bot_data"
    if any(base_dir.glob(_CORRUPT_CONFIG_GLOB)):
        return True
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            return True  # unreadable: it may well hold a token
        if isinstance(raw, dict):
            if str(raw.get("discord_bot_token_enc") or "").strip() or str(raw.get("discord_bot_token") or "").strip():
                return True
            bot_data = str(raw.get("bot_data_dir") or "bot_data")
    data_dir = Path(bot_data)
    if not data_dir.is_absolute():
        data_dir = base_dir / data_dir
    return any((data_dir / name).is_file() for name, _label in _SEALED_DATA_FILES)


def bind_file_to_vault(path: Path) -> bool:
    """Re-encrypt a DPAPI state file so it also needs the app password. True when it was changed.

    The new value is decrypted again before the old file is replaced, so a failure keeps the old one.
    """
    key = vault.current_key()
    if key is None or sys.platform != "win32" or not path.is_file():
        return False
    raw = json.loads(path.read_text(encoding="utf-8"))
    field = next((f for f in ("dpapi_state", "dpapi_titles") if isinstance(raw, dict) and raw.get(f)), None)
    if field is None or is_vault_sealed(str(raw[field])):
        return False
    plain = unprotect_secret(str(raw[field]), require_dpapi_on_windows=True)
    sealed = protect_secret(plain, use_vault=True, vault_key=key)
    if unprotect_secret(sealed, vault_key=key) != plain:
        raise AuthError(f"{path.name} could not be re-encrypted safely.", code="ERR_VAULT_MIGRATION")
    raw["protected"], raw[field] = "dpapi+k1", sealed
    save_json_atomic(path, raw, private=True)
    return True


def reset_stored_secrets(base_dir: Path) -> list[str]:
    """Wipe everything the old app password protected so a new one can be set up.

    Used when ``auth.json`` is missing but secrets exist (audit H2): rather than letting anyone pick a
    new password and read the old secrets, the old secrets are destroyed first. The tracker can be
    rebuilt from Discord with Scan; the bot token has to be entered again. Returns what was removed.
    """
    removed: list[str] = []
    cfg_path = base_dir / "config.json"
    bot_data = "bot_data"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            raw = None
        if isinstance(raw, dict):
            bot_data = str(raw.get("bot_data_dir") or "bot_data")
            had_token = bool(raw.get("discord_bot_token_enc") or raw.get("discord_bot_token"))
            raw.pop("discord_bot_token", None)
            raw["discord_bot_token_enc"] = ""
            raw.pop("approved_programs_enc", None)
            save_json_atomic(cfg_path, raw, private=True)
            if had_token:
                removed.append("bot token")
        else:
            cfg_path.unlink()
            removed.append("unreadable config.json")
    data_dir = Path(bot_data)
    if not data_dir.is_absolute():
        data_dir = base_dir / data_dir
    for name, label in _SEALED_DATA_FILES:
        target = data_dir / name
        if target.is_file():
            target.unlink()
            removed.append(label)
    # Damaged copies can still hold a token, and the browser profile holds a signed-in Discord session.
    for damaged in base_dir.glob(_CORRUPT_CONFIG_GLOB):
        damaged.unlink()
        removed.append(damaged.name)
    profile = base_dir / "browser_profile"
    if profile.is_dir():
        shutil.rmtree(profile)
        removed.append("Discord browser session")
    auth_path = base_dir / "auth.json"
    if auth_path.is_file():
        auth_path.unlink()
    vault.lock()
    return removed


def verify_cli_auth_if_configured(
    base_dir: Path,
    *,
    prompt_fn: Callable[[str], str] | None = None,
) -> None:
    """Gate CLI commands behind the app password and unlock the vault (fails closed).

    - ``auth.json`` present: ask for the password, verify it, unlock the vault.
    - ``auth.json`` missing but a bot token or tracker state exists: refuse (someone may have deleted
      auth.json to get past the lock). The user resets stored secrets from the app's lock screen.
    - Nothing stored yet: allowed (first run; there is nothing to protect).
    """
    mgr = AppAuthManager(base_dir)
    if not mgr.is_configured():
        if stored_secrets_exist(base_dir):
            raise AuthError(
                "auth.json is missing, but a stored bot token or tracker state exists.",
                code="ERR_AUTH_MISSING",
                remediation=(
                    "If you deleted auth.json yourself, open the Disbott app and choose 'Reset stored secrets' "
                    "on the lock screen, then set a new app password."
                ),
            )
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
    mgr.open_vault(entered)
