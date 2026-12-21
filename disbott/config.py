"""Application configuration management with DPAPI-protected bot credentials."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Callable

from . import signatures, vault
from .dpapi import VaultLockedError, ensure_private_dir, is_vault_sealed, protect_secret, unprotect_secret
from .exceptions import DisbottError
from .logging_utils import register_secret
from .models import save_json_atomic
from .trust import parse_user_ids

_LOG = logging.getLogger("disbott.config")

DEFAULT_SEVENZIP_CANDIDATES = (
    Path(r"C:\Program Files\7-Zip\7z.exe"),
    Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
)


def _is_in_cwd(candidate: Path) -> bool:
    """True when ``candidate`` is anywhere inside the current directory (or cannot be resolved)."""
    try:
        return candidate.resolve().is_relative_to(Path.cwd().resolve())
    except Exception:
        return True


def _app_tools_dir(base_dir: Path | None) -> Path | None:
    if base_dir is None:
        return None
    try:
        return (base_dir / "tools").resolve()
    except Exception:
        return None


def trusted_program_dirs(base_dir: Path | None = None) -> list[Path]:
    """Folders a 7-Zip / Bitwarden CLI binary may live in (audit M2).

    These are admin-only install folders plus the per-user install locations that winget, the
    Bitwarden installer and npm use, and ``tools`` in the per-user data folder (owner-only; whoever
    can write there can already read and change Disbott's own state).
    """
    dirs: list[Path] = []
    if sys.platform == "win32":
        for var, fallback in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            ("ProgramW6432", r"C:\Program Files"),
        ):
            dirs.append(Path(os.environ.get(var) or fallback))
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            dirs.append(Path(local_app) / "Programs")
            dirs.append(Path(local_app) / "Microsoft" / "WinGet")
            dirs.append(Path(local_app) / "Microsoft" / "WindowsApps")
        app_data = os.environ.get("APPDATA")
        if app_data:
            dirs.append(Path(app_data) / "npm")
        dirs.append(Path(os.environ.get("ProgramData") or r"C:\ProgramData") / "chocolatey" / "bin")
        home = Path.home()
        dirs.append(home / "scoop" / "shims")
        dirs.append(home / "scoop" / "apps")
    else:
        dirs.extend(Path(p) for p in ("/usr/bin", "/usr/local/bin", "/bin", "/opt", "/snap/bin", "/opt/homebrew/bin"))
    tools = _app_tools_dir(base_dir)
    if tools is not None:
        dirs.append(tools)
    out: list[Path] = []
    for d in dirs:
        try:
            resolved = d.resolve()
        except Exception:
            continue
        if resolved not in out:
            out.append(resolved)
    return out


def is_trusted_program_location(path: Path, base_dir: Path | None = None) -> bool:
    """True when ``path`` is a file inside one of ``trusted_program_dirs()``."""
    try:
        resolved = Path(path).resolve()
    except Exception:
        return False
    return any(resolved.is_relative_to(d) for d in trusted_program_dirs(base_dir))


def _trusted_system_path() -> str:
    """Build a PATH string excluding empty, relative, or CWD entries so '.' binaries are never picked."""
    cwd_resolved = Path.cwd().resolve()
    safe_entries: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned or cleaned in (".", ".\\", "./"):
            continue
        p = Path(cleaned)
        if not p.is_absolute():
            continue
        try:
            if p.resolve().is_relative_to(cwd_resolved):
                continue
        except Exception:
            continue
        safe_entries.append(cleaned)
    return os.pathsep.join(safe_entries)


def _allowed_candidate(candidate: Path, base_dir: Path | None) -> bool:
    """Never a binary inside the current directory, except the app's own tools folder."""
    tools = _app_tools_dir(base_dir)
    try:
        if tools is not None and candidate.resolve().is_relative_to(tools):
            return True
    except Exception:
        return False
    return not _is_in_cwd(candidate)


def find_executable(
    name: str,
    explicit_path: str | None = None,
    extra_candidates: tuple[Path, ...] = (),
    *,
    base_dir: Path | None = None,
) -> Path | None:
    """Locate a CLI executable from an explicit path, standard folders, or a trusted PATH (never CWD).

    An explicit path is only used when it is absolute, exists, and lies in a trusted install
    folder (``trusted_program_dirs``); otherwise it is ignored with a warning and the usual search
    runs, so a tampered ``config.json`` cannot point Disbott at an arbitrary binary.
    """
    if explicit_path:
        candidate = Path(explicit_path)
        if candidate.is_absolute() and candidate.is_file() and _allowed_candidate(candidate, base_dir):
            if is_trusted_program_location(candidate, base_dir):
                return candidate
            _LOG.warning(
                "Ignoring %s path %s: it is not in a standard install folder (Program Files, "
                "%%LOCALAPPDATA%%\\Programs, WinGet, npm, or the app's tools folder).",
                name,
                candidate,
            )

    for candidate in extra_candidates:
        if candidate.is_file() and _allowed_candidate(candidate, base_dir):
            return candidate

    safe_path = _trusted_system_path()
    if safe_path:
        found = shutil.which(name, path=safe_path)
        if found:
            found_path = Path(found)
            if _allowed_candidate(found_path, base_dir):
                return found_path
    return None


def find_sevenzip(explicit_path: str | None = None, base_dir: Path | None = None) -> Path | None:
    candidates = list(DEFAULT_SEVENZIP_CANDIDATES)
    tools = _app_tools_dir(base_dir)
    if tools is not None:
        candidates.append(tools / "7z.exe")
    return find_executable("7z", explicit_path, tuple(candidates), base_dir=base_dir)


def find_bitwarden(explicit_path: str | None = None, base_dir: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if base_dir is not None:
        candidates.append(base_dir / "tools" / "bw.exe")
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Microsoft" / "WinGet" / "Links" / "bw.exe")
        candidates.append(Path(local_app) / "Programs" / "Bitwarden CLI" / "bw.exe")
    app_data = os.environ.get("APPDATA")
    if app_data:
        candidates.append(Path(app_data) / "npm" / "bw.cmd")
    return find_executable("bw", explicit_path, tuple(candidates), base_dir=base_dir)


LEGACY_STATE_ENTRIES = ("config.json", "auth.json", "bot_data", "browser_profile", "logs")


def default_data_dir() -> Path:
    """Per-user folder for config, auth, tokens and runtime state — never inside the git checkout.

    Override with the DISBOTT_HOME environment variable. Defaults to
    %LOCALAPPDATA%\\Disbott on Windows, else $XDG_DATA_HOME/disbott (~/.local/share/disbott).
    """
    override = os.environ.get("DISBOTT_HOME", "").strip()
    if override:
        root = Path(override).expanduser()
    elif sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        root = Path(os.environ["LOCALAPPDATA"]) / "Disbott"
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        root = (Path(xdg) if xdg else Path.home() / ".local" / "share") / "disbott"
    if not root.is_dir():
        # Owner-only before any secret is written into it (audit M3). An existing folder is left alone:
        # DISBOTT_HOME may point at one the user manages.
        ensure_private_dir(root)
    return root


def migrate_legacy_state(legacy_dir: Path, data_dir: Path) -> list[str]:
    """Move secret/state files left in an old working directory (e.g. the repo) into data_dir.

    Only moves an entry when the destination does not already exist. Returns moved names.
    """
    moved: list[str] = []
    try:
        if legacy_dir.resolve() == data_dir.resolve():
            return moved
    except OSError:
        return moved
    for name in LEGACY_STATE_ENTRIES:
        src, dst = legacy_dir / name, data_dir / name
        if src.exists() and not dst.exists():
            data_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append(name)
    return moved


def resolve_app_home(legacy_dir: Path | None = None) -> Path:
    """Return the data dir, first migrating any legacy state from legacy_dir (default: cwd)."""
    home = default_data_dir()
    migrate_legacy_state(legacy_dir or Path.cwd(), home)
    return home


DEFAULT_BITWARDEN_ITEM_FORMAT = "DissBot - {datetime} - {original_name} - {encrypted_name}"


def _clamped_int(raw: dict[str, Any], key: str, default: int, lo: int, hi: int, warnings: list[str]) -> int:
    value = raw.get(key, default)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        warnings.append(f"config.json: '{key}' = {value!r} is not a whole number; using {default}.")
        return default
    clamped = max(lo, min(hi, parsed))
    if clamped != parsed:
        warnings.append(f"config.json: '{key}' = {parsed} is outside {lo}..{hi}; using {clamped}.")
    return clamped


@dataclass
class AppConfig:
    """Persistent configuration for local staging, Bitwarden, Discord bot, and retrieval."""

    base_dir: Path = field(default_factory=default_data_dir)
    sevenzip_path: str = ""
    bw_path: str = ""
    staging_dir: str = "staging"
    restore_dir: str = "restore"
    bot_data_dir: str = "bot_data"
    logs_dir: str = "logs"
    chunk_size_mb: int = 950
    compression_level: int = 5
    password_length: int = 32
    bitwarden_item_format: str = DEFAULT_BITWARDEN_ITEM_FORMAT
    discord_guild_id: str = ""
    discord_channel_id: str = ""
    discord_channel_url: str = ""
    discord_bot_token: str = ""
    trusted_uploader_ids: list[str] = field(default_factory=list)
    # New installs hide the source name/size/hash from Discord (audit L2).
    private_title_mode: bool = True
    ui_mode: str = "simplified"
    idle_lock_minutes: int = 15
    lock_on_minimize: bool = False
    lock_on_session_lock: bool = True
    # Programs the user approved although they are not signed by their publisher (path + SHA-256 per
    # program). Only a value sealed with the app-password vault counts, so editing config.json cannot
    # approve anything.
    approved_programs_enc: str = field(default="", repr=False)
    # Not saved as-is: the encrypted token read from disk while the app-password vault was locked,
    # written back unchanged so saving settings while locked never drops or downgrades it.
    sealed_token: str = field(default="", repr=False, compare=False)
    # Problems found while loading config.json (shown to the user after unlock).
    load_warnings: list[str] = field(default_factory=list, repr=False, compare=False)
    # True when the token must be re-saved (plaintext on Windows, or not yet bound to the app password).
    needs_resave: bool = field(default=False, repr=False, compare=False)

    def resolved_discord_url(self) -> str:
        """Return configured Forum/thread URL or derive one from Guild + Channel IDs."""
        if self.discord_channel_url:
            return self.discord_channel_url.strip()
        if self.discord_guild_id and self.discord_channel_id:
            return f"https://discord.com/channels/{self.discord_guild_id}/{self.discord_channel_id}"
        return ""

    def resolved_staging_dir(self) -> Path:
        return self._resolve_dir(self.staging_dir)

    def resolved_restore_dir(self) -> Path:
        return self._resolve_dir(self.restore_dir)

    def resolved_bot_data_dir(self) -> Path:
        return self._resolve_dir(self.bot_data_dir)

    def resolved_logs_dir(self) -> Path:
        return self._resolve_dir(self.logs_dir)

    def _resolve_dir(self, raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (self.base_dir / p)

    def find_program(self, kind: str) -> Path | None:
        """Where the program is, whether or not it may run."""
        if kind == signatures.SEVENZIP:
            return find_sevenzip(self.sevenzip_path or None, base_dir=self.base_dir)
        return find_bitwarden(self.bw_path or None, base_dir=self.base_dir)

    def check_program(self, kind: str, *, cached: bool = False) -> signatures.ProgramTrust | None:
        """The signature verdict for the program Disbott would use (None when it is not installed)."""
        path = self.find_program(kind)
        if path is None:
            return None
        return signatures.check_program(kind, path, approvals=self.approved_programs(), cached=cached)

    def resolve_sevenzip(self) -> Path | None:
        """7-Zip, if it is installed and may run. For display; jobs use ``require_sevenzip``."""
        return self._usable(signatures.SEVENZIP)

    def resolve_bitwarden(self) -> Path | None:
        """The Bitwarden CLI, if it is installed and may run. For display; jobs use ``require_bitwarden``."""
        return self._usable(signatures.BITWARDEN)

    def _usable(self, kind: str) -> Path | None:
        trust = self.check_program(kind, cached=True)
        return trust.path if trust is not None and trust.allowed else None

    def require_sevenzip(self) -> Path | None:
        """7-Zip for immediate use: checked again now. Raises when it may not run, None when missing."""
        return self._require(signatures.SEVENZIP)

    def require_bitwarden(self) -> Path | None:
        """The Bitwarden CLI for immediate use: checked again now. Raises when it may not run."""
        return self._require(signatures.BITWARDEN)

    def _require(self, kind: str) -> Path | None:
        path = self.find_program(kind)
        if path is not None:
            self.ensure_program_allowed(kind, path)
        return path

    def ensure_program_allowed(self, kind: str, path: Path) -> None:
        """Check ``path`` without any cache and raise if it may not run (audit M2)."""
        trust = signatures.check_program(kind, path, approvals=self.approved_programs())
        if trust.allowed:
            return
        raise DisbottError(
            trust.note,
            code="ERR_PROGRAM_NOT_APPROVED" if trust.needs_approval else "ERR_PROGRAM_SIGNATURE",
            remediation=(
                "Install the signed version (winget install Bitwarden.CLI, or 7-Zip in Program Files), or approve this "
                "file in Settings > Tools (Advanced mode) or with 'disbott config --approve-program'."
                if trust.needs_approval
                else "Reinstall the program from its official source."
            ),
        )

    def approved_programs(self) -> dict[str, dict[str, str]]:
        if not is_vault_sealed(self.approved_programs_enc):
            return {}
        try:
            raw = json.loads(unprotect_secret(self.approved_programs_enc))
        except (DisbottError, ValueError):  # locked, or from another user or password
            return {}
        return raw if isinstance(raw, dict) else {}

    def approve_program(self, kind: str, path: Path) -> None:
        """Remember exactly this file as approved. The caller has just checked the app password."""
        if vault.current_key() is None:
            raise DisbottError(
                "Set a Disbott app password first: approvals are protected by it.", code="ERR_AUTH_REQUIRED"
            )
        approved = self.approved_programs()
        approved[kind] = {"path": str(path), "sha256": signatures.program_sha256(path)}
        self.approved_programs_enc = protect_secret(json.dumps(approved), use_vault=True)

    def config_file_path(self) -> Path:
        return self.base_dir / "config.json"

    def save(self) -> Path:
        """Persist configuration to config.json, DPAPI-encrypting the bot token on Windows.

        While the app is unlocked the token is also bound to the app password (``vault.py``).
        """
        data = asdict(self)
        for transient in ("base_dir", "sealed_token", "load_warnings", "needs_resave"):
            data.pop(transient, None)
        data["ui_mode"] = "advanced" if str(self.ui_mode).strip().lower() == "advanced" else "simplified"
        data["trusted_uploader_ids"] = list(self.trusted_uploader_ids)
        token = data.pop("discord_bot_token", "")
        if token:
            register_secret(token)
            if sys.platform == "win32":
                data["discord_bot_token_enc"] = protect_secret(token, use_vault=True)
            else:
                data["discord_bot_token"] = token
        elif self.sealed_token:
            data["discord_bot_token_enc"] = self.sealed_token
        else:
            data["discord_bot_token_enc"] = ""

        cfg_path = self.config_file_path()
        save_json_atomic(cfg_path, data, private=True)
        if token and sys.platform == "win32" and is_vault_sealed(data["discord_bot_token_enc"]):
            self.needs_resave = False
        return cfg_path

    @classmethod
    def load(cls, base_dir: Path | None = None, *, on_warning: Callable[[str], None] | None = None) -> "AppConfig":
        """Load configuration from base_dir/config.json (default: per-user data dir) or return defaults.

        Bad values fall back to defaults with a warning instead of stopping the app (audit L3).
        An unreadable file is moved aside to ``config.json.corrupt-<time>`` so it is not lost.
        """
        root = base_dir or default_data_dir()
        cfg = cls(base_dir=root)
        cfg_path = root / "config.json"
        if not cfg_path.exists():
            return cfg

        warnings: list[str] = cfg.load_warnings
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("top level is not a JSON object")
        except Exception as exc:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            aside = cfg_path.with_name(f"config.json.corrupt-{stamp}")
            try:
                os.replace(cfg_path, aside)
                moved = f" It was moved to {aside.name}."
            except OSError:
                moved = ""
            warnings.append(f"config.json could not be read ({exc}); using default settings.{moved}")
            _LOG.warning(warnings[-1])
            if on_warning:
                on_warning(warnings[-1])
            # Defaults for a broken file must not hide the source name on Discord either way: keep the
            # privacy default.
            return cfg

        def text(key: str, default: str) -> str:
            value = raw.get(key, default)
            return default if value is None else str(value)

        cfg.sevenzip_path = text("sevenzip_path", "")
        cfg.bw_path = text("bw_path", "")
        cfg.approved_programs_enc = text("approved_programs_enc", "")
        cfg.staging_dir = text("staging_dir", "staging") or "staging"
        cfg.restore_dir = text("restore_dir", "restore") or "restore"
        cfg.bot_data_dir = text("bot_data_dir", "bot_data") or "bot_data"
        cfg.logs_dir = text("logs_dir", "logs") or "logs"
        cfg.chunk_size_mb = _clamped_int(raw, "chunk_size_mb", 950, 1, 1000, warnings)
        cfg.compression_level = _clamped_int(raw, "compression_level", 5, 0, 9, warnings)
        cfg.password_length = _clamped_int(raw, "password_length", 32, 12, 128, warnings)
        raw_bw_fmt = text("bitwarden_item_format", DEFAULT_BITWARDEN_ITEM_FORMAT).strip()
        cfg.bitwarden_item_format = raw_bw_fmt or DEFAULT_BITWARDEN_ITEM_FORMAT
        cfg.discord_guild_id = text("discord_guild_id", "")
        cfg.discord_channel_id = text("discord_channel_id", "")
        cfg.discord_channel_url = text("discord_channel_url", "")
        if not cfg.discord_channel_url and cfg.discord_guild_id and cfg.discord_channel_id:
            cfg.discord_channel_url = (
                f"https://discord.com/channels/{cfg.discord_guild_id}/{cfg.discord_channel_id}"
            )
        try:
            cfg.trusted_uploader_ids = parse_user_ids(raw.get("trusted_uploader_ids", []))
        except ValueError as exc:
            warnings.append(f"config.json: trusted_uploader_ids ignored ({exc}).")
            cfg.trusted_uploader_ids = []
        # Private by default for new installs only: a config from before this setting existed keeps
        # posting under the names its owner already uses.
        cfg.private_title_mode = bool(raw.get("private_title_mode", False))
        raw_ui_mode = text("ui_mode", "simplified").strip().lower()
        cfg.ui_mode = "advanced" if raw_ui_mode == "advanced" else "simplified"
        cfg.idle_lock_minutes = _clamped_int(raw, "idle_lock_minutes", 15, 1, 1440, warnings)
        cfg.lock_on_minimize = bool(raw.get("lock_on_minimize", False))
        cfg.lock_on_session_lock = bool(raw.get("lock_on_session_lock", True))

        enc_token = text("discord_bot_token_enc", "")
        plain_token = text("discord_bot_token", "")
        if enc_token:
            try:
                cfg.discord_bot_token = unprotect_secret(enc_token, require_dpapi_on_windows=True)
                if sys.platform == "win32" and not is_vault_sealed(enc_token):
                    cfg.needs_resave = True
            except VaultLockedError:
                cfg.discord_bot_token = ""
                cfg.sealed_token = enc_token
            except DisbottError as exc:
                # Copied from another PC/user, or damaged: do not stop the app over it. Keep the value
                # (so it is not silently destroyed) until the user enters a new token.
                cfg.discord_bot_token = ""
                cfg.sealed_token = enc_token
                warnings.append(
                    f"The stored bot token could not be decrypted ({exc.code}); enter it again in Settings. "
                    "This happens when config.json comes from another Windows user or PC."
                )
        elif plain_token:
            cfg.discord_bot_token = plain_token
            if sys.platform == "win32":
                # Plaintext token in config.json on Windows (audit L1): accept it once, then the next
                # save encrypts it and removes the plaintext key.
                cfg.needs_resave = True
                warnings.append(
                    "config.json held the bot token in plain text; it will be encrypted and the plain copy removed."
                )

        if cfg.discord_bot_token:
            register_secret(cfg.discord_bot_token)
        for w in warnings:
            _LOG.warning(w)
            if on_warning:
                on_warning(w)
        return cfg

    def has_bot_token(self) -> bool:
        """True when a token is stored, even if it is sealed and the app is locked."""
        return bool(self.discord_bot_token or self.sealed_token)
