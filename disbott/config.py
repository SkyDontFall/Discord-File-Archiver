"""Application configuration management with DPAPI-protected bot credentials."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import shutil
import sys

from .dpapi import apply_restrictive_permissions, protect_secret, unprotect_secret
from .logging_utils import register_secret
from .models import save_json_atomic

DEFAULT_SEVENZIP_CANDIDATES = (
    Path(r"C:\Program Files\7-Zip\7z.exe"),
    Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
)


def _is_in_cwd(candidate: Path) -> bool:
    try:
        return candidate.resolve().parent == Path.cwd().resolve()
    except Exception:
        return True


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
            if p.resolve() == cwd_resolved:
                continue
        except Exception:
            continue
        safe_entries.append(cleaned)
    return os.pathsep.join(safe_entries)


def find_executable(name: str, explicit_path: str | None = None, extra_candidates: tuple[Path, ...] = ()) -> Path | None:
    """Locate a required Windows CLI executable from explicit path, trusted PATH, or standard folders (never CWD)."""
    if explicit_path:
        candidate = Path(explicit_path)
        if candidate.is_absolute() and candidate.is_file() and not _is_in_cwd(candidate):
            return candidate

    for candidate in extra_candidates:
        if candidate.is_file() and not _is_in_cwd(candidate):
            return candidate

    safe_path = _trusted_system_path()
    if safe_path:
        found = shutil.which(name, path=safe_path)
        if found:
            found_path = Path(found)
            if not _is_in_cwd(found_path):
                return found_path
    return None


def find_sevenzip(explicit_path: str | None = None) -> Path | None:
    return find_executable("7z", explicit_path, DEFAULT_SEVENZIP_CANDIDATES)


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
    return find_executable("bw", explicit_path, tuple(candidates))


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
    root.mkdir(parents=True, exist_ok=True)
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
    private_title_mode: bool = False
    ui_mode: str = "simplified"
    idle_lock_minutes: int = 15
    lock_on_minimize: bool = False
    lock_on_session_lock: bool = True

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

    def resolve_sevenzip(self) -> Path | None:
        return find_sevenzip(self.sevenzip_path or None)

    def resolve_bitwarden(self) -> Path | None:
        return find_bitwarden(self.bw_path or None, base_dir=self.base_dir)

    def config_file_path(self) -> Path:
        return self.base_dir / "config.json"

    def save(self) -> Path:
        """Persist configuration to config.json, DPAPI-encrypting the bot token on Windows."""
        data = asdict(self)
        data.pop("base_dir", None)
        data["ui_mode"] = "advanced" if str(self.ui_mode).strip().lower() == "advanced" else "simplified"
        token = data.pop("discord_bot_token", "")
        if token:
            register_secret(token)
            if sys.platform == "win32":
                data["discord_bot_token_enc"] = protect_secret(token)
            else:
                data["discord_bot_token"] = token
        else:
            data["discord_bot_token_enc"] = ""

        cfg_path = self.config_file_path()
        save_json_atomic(cfg_path, data)
        apply_restrictive_permissions(cfg_path)
        return cfg_path

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "AppConfig":
        """Load configuration from base_dir/config.json (default: per-user data dir) or return defaults."""
        root = base_dir or default_data_dir()
        cfg = cls(base_dir=root)
        cfg_path = root / "config.json"
        if not cfg_path.exists():
            return cfg

        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.sevenzip_path = str(raw.get("sevenzip_path", ""))
        cfg.bw_path = str(raw.get("bw_path", ""))
        cfg.staging_dir = str(raw.get("staging_dir", "staging"))
        cfg.restore_dir = str(raw.get("restore_dir", "restore"))
        cfg.bot_data_dir = str(raw.get("bot_data_dir", "bot_data"))
        cfg.logs_dir = str(raw.get("logs_dir", "logs"))
        cfg.chunk_size_mb = max(1, min(1000, int(raw.get("chunk_size_mb", 950))))
        cfg.compression_level = int(raw.get("compression_level", 5))
        cfg.password_length = max(12, min(128, int(raw.get("password_length", 32))))
        raw_bw_fmt = str(raw.get("bitwarden_item_format", DEFAULT_BITWARDEN_ITEM_FORMAT)).strip()
        cfg.bitwarden_item_format = raw_bw_fmt or DEFAULT_BITWARDEN_ITEM_FORMAT
        cfg.discord_guild_id = str(raw.get("discord_guild_id", ""))
        cfg.discord_channel_id = str(raw.get("discord_channel_id", ""))
        cfg.discord_channel_url = str(raw.get("discord_channel_url", ""))
        if not cfg.discord_channel_url and cfg.discord_guild_id and cfg.discord_channel_id:
            cfg.discord_channel_url = (
                f"https://discord.com/channels/{cfg.discord_guild_id}/{cfg.discord_channel_id}"
            )
        cfg.private_title_mode = bool(raw.get("private_title_mode", False))
        raw_ui_mode = str(raw.get("ui_mode", "simplified")).strip().lower()
        cfg.ui_mode = "advanced" if raw_ui_mode == "advanced" else "simplified"
        cfg.idle_lock_minutes = max(1, int(raw.get("idle_lock_minutes", 15)))
        cfg.lock_on_minimize = bool(raw.get("lock_on_minimize", False))
        cfg.lock_on_session_lock = bool(raw.get("lock_on_session_lock", True))

        enc_token = str(raw.get("discord_bot_token_enc", ""))
        if enc_token:
            cfg.discord_bot_token = unprotect_secret(enc_token, require_dpapi_on_windows=True)
        else:
            cfg.discord_bot_token = str(raw.get("discord_bot_token", ""))

        if cfg.discord_bot_token:
            register_secret(cfg.discord_bot_token)
        return cfg
