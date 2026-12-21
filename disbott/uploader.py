"""Local HTTP staging bridge + Discord Web DevTools Console paste uploader.

Adapts owo-helper-pro.js's Slate editor ClipboardEvent('paste') + KeyboardEvent('keydown', Enter)
pattern so uploads run inside the user's own Discord Web DevTools console (Ctrl+Shift+I) while the
Discord Bot remains strictly passive on the server.
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import functools
import io
import json
import logging
import mimetypes
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, BinaryIO, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .bot.tracker import ArchiveTrackerStore, parse_chunk_filename
from .exceptions import BrowserUploadError, DisbottError
from .hashing import format_bytes
from .logging_utils import register_secret, scrub_text
from .models import StagingManifest, validate_safe_filename

_LOG = logging.getLogger("disbott.uploader")
# Enough for the page script (one file stream + status posts + bot-confirm polls) with headroom.
_MAX_CONCURRENT_CONNECTIONS = 8
_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_MAX_STATUS_BODY_BYTES = 64 * 1024  # 64 KiB
_ALLOWED_CORS_ORIGINS = frozenset({
    "https://discord.com",
    "https://ptb.discord.com",
    "https://canary.discord.com",
})


def resolve_staging_manifest(target: Path) -> tuple[StagingManifest, Path]:
    """Resolve a .staging.json path or staging job directory into (StagingManifest, manifest_path)."""
    if target.is_dir():
        candidates = sorted(target.glob("*.staging.json"))
        if not candidates:
            raise DisbottError(
                f"No *.staging.json manifest found in directory: {target}",
                code="ERR_STAGING_MANIFEST_MISSING",
                remediation="Run 'Encrypt & Stage' first or select the .staging.json file directly.",
            )
        if len(candidates) > 1:
            raise DisbottError(
                f"Multiple *.staging.json files found in {target}; specify one directly.",
                code="ERR_STAGING_MANIFEST_AMBIGUOUS",
            )
        manifest_path = candidates[0]
    else:
        manifest_path = target

    if not manifest_path.is_file():
        raise DisbottError(
            f"Staging manifest not found: {manifest_path}",
            code="ERR_STAGING_MANIFEST_MISSING",
        )

    manifest = StagingManifest.load(manifest_path)
    return manifest, manifest_path


def discover_staging_manifests(staging_root: Path) -> list[tuple[StagingManifest, Path]]:
    """Find all valid *.staging.json manifests under staging_root sorted newest first."""
    if not staging_root.exists():
        return []
    found: list[tuple[float, StagingManifest, Path]] = []
    for path in staging_root.rglob("*.staging.json"):
        try:
            manifest = StagingManifest.load(path)
            found.append((path.stat().st_mtime, manifest, path))
        except Exception:
            continue
    found.sort(key=lambda item: item[0], reverse=True)
    return [(m, p) for _ts, m, p in found]


def collect_upload_files(manifest: StagingManifest, manifest_path: Path) -> list[Path]:
    """Return ordered list of verified staging files (.staging.json + .7z.NNN chunks)."""
    raw_dir = str(manifest.staging_dir or ".").strip()
    if raw_dir in ("", ".") or not Path(raw_dir).is_absolute():
        staging_dir = manifest_path.parent.resolve()
    else:
        staging_dir = Path(raw_dir).resolve()
    files: list[Path] = [manifest_path.resolve()]
    for chunk in sorted(manifest.chunks, key=lambda c: c.index):
        validate_safe_filename(chunk.filename, "chunk.filename")
        parsed = parse_chunk_filename(chunk.filename)
        if parsed is None or parsed[0].lower() != manifest.archive_name.lower():
            raise DisbottError(
                f"Staging manifest references unexpected file '{chunk.filename}'.",
                code="ERR_UNSAFE_PATH",
            )
        chunk_path = (staging_dir / chunk.filename).resolve()
        if not chunk_path.is_relative_to(staging_dir):
            raise DisbottError(
                f"Chunk path escapes staging directory: {chunk.filename}",
                code="ERR_UNSAFE_PATH",
            )
        if not chunk_path.is_file():
            raise DisbottError(
                f"Staged chunk file missing: {chunk_path}",
                code="ERR_STAGED_CHUNK_MISSING",
                remediation="Re-run staging or verify the staging directory contents.",
            )
        files.append(chunk_path)
    return files


_PASTE_SCRIPT_PATH = Path(__file__).resolve().parent / "js" / "uploader.js"
_PASTE_SCRIPT_PLACEHOLDERS = (
    "__DISBOTT_BASE_URL__",
    "__DISBOTT_TOKEN__",
    "__DISBOTT_DELAY_MS__",
    "__DISBOTT_SKIP_UPLOADED__",
)
_PASTE_SCRIPT_PLACEHOLDER_RE = re.compile("|".join(_PASTE_SCRIPT_PLACEHOLDERS))


@functools.lru_cache(maxsize=1)
def _load_paste_script_template() -> str:
    """Read ``disbott/js/uploader.js`` (plain JS, no Python brace escaping) and check its placeholders."""
    template = _PASTE_SCRIPT_PATH.read_text(encoding="utf-8").removesuffix("\n")
    for placeholder in _PASTE_SCRIPT_PLACEHOLDERS:
        count = template.count(placeholder)
        if count != 1:
            raise DisbottError(
                f"Upload script template {_PASTE_SCRIPT_PATH.name} has {count} '{placeholder}' placeholders (expected 1).",
                code="ERR_UPLOAD_SCRIPT_TEMPLATE",
            )
    return template


def generate_discord_paste_script(
    port: int,
    token: str,
    delay_ms: int = 1500,
    *,
    skip_uploaded: bool = True,
) -> str:
    """Generate the self-contained Discord Web DevTools Console script using ClipboardEvent paste.

    The script lives in ``disbott/js/uploader.js``; the ``__DISBOTT_*__`` identifiers there are
    replaced in a single pass (so injected values are never re-scanned) with JSON-encoded values.
    """
    values = {
        "__DISBOTT_BASE_URL__": json.dumps(f"http://127.0.0.1:{int(port)}"),
        "__DISBOTT_TOKEN__": json.dumps(token),
        "__DISBOTT_DELAY_MS__": str(int(delay_ms)),
        "__DISBOTT_SKIP_UPLOADED__": "true" if skip_uploaded else "false",
    }
    return _PASTE_SCRIPT_PLACEHOLDER_RE.sub(lambda m: values[m.group(0)], _load_paste_script_template())


def build_forum_post_body(manifest: StagingManifest) -> str:
    """Build starter Forum post text: Bitwarden-style details when public, minimal unidentifiable info when private."""
    source_kind = "Folder" if manifest.is_directory else "Single File"
    if manifest.private_title:
        total_compressed = sum(c.size for c in manifest.chunks)
        return (
            "Disbott Encrypted Archive (Private)\n"
            f"Archive File: {manifest.archive_filename}\n"
            f"Source Type: {source_kind}\n"
            f"Total Chunks: {manifest.total_chunks} ({manifest.chunk_size_mb} MB split)\n"
            f"Compressed Size: {total_compressed} bytes ({format_bytes(total_compressed)})\n"
            f"Created: {manifest.created_at}"
        )
    # The source SHA-256 stays in Bitwarden only: a hash of a well-known file proves what the backup
    # contains (audit L2).
    size_line = (
        f"Source Size: {manifest.original_size} bytes ({format_bytes(manifest.original_size)})\n"
        if manifest.original_size is not None
        else ""
    )
    return (
        "Disbott Encrypted Archive\n"
        f"Archive File: {manifest.archive_filename}\n"
        f"Source Name: {manifest.original_name or manifest.archive_name}\n"
        f"Source Type: {source_kind}\n"
        f"{size_line}"
        f"Total Chunks: {manifest.total_chunks} ({manifest.chunk_size_mb} MB split)\n"
        f"Created: {manifest.created_at}"
    )


class LocalUploadServer:
    """Ephemeral localhost HTTP bridge streaming staged files to Discord Web's console script."""

    def __init__(
        self,
        manifest: StagingManifest,
        manifest_path: Path,
        *,
        bot_data_dir: Path | None = None,
        skip_uploaded: bool = True,
        idle_timeout_s: float = 1800.0,
        auto_shutdown_on_done: bool = True,
        status_cb: Callable[[str], None] | None = None,
        progress_cb: Callable[[float], None] | None = None,
        event_cb: Callable[[str, str, int, int], None] | None = None,
        chunk_progress_cb: Callable[[str, float], None] | None = None,
        bot_active_fn: Callable[[], bool] | None = None,
        staging_live_override: bool | None = None,
    ) -> None:
        self.manifest = manifest
        self.manifest_path = manifest_path
        self.bot_data_dir = bot_data_dir
        self.skip_uploaded = skip_uploaded
        self.idle_timeout_s = float(idle_timeout_s)
        self.auto_shutdown_on_done = auto_shutdown_on_done
        self.files = collect_upload_files(manifest, manifest_path)
        self._file_map: dict[str, Path] = {p.name: p for p in self.files}
        # The manifest on disk holds the source hash and size; Discord gets a copy without them.
        self._public_manifest = manifest.public_bytes()
        self._file_sizes: dict[str, int] = {
            p.name: max(1, self._served_size(p) if p.is_file() else 0)
            for p in self.files
        }
        self._file_progress: dict[str, float] = {p.name: 0.0 for p in self.files}
        self.token = secrets.token_urlsafe(16)
        register_secret(self.token)
        self.status_cb = status_cb
        self.progress_cb = progress_cb
        # Structured per-file events (event, filename, index, total) for UIs that show each chunk.
        self.event_cb = event_cb
        self.chunk_progress_cb = chunk_progress_cb
        self.bot_active_fn = bot_active_fn
        self.staging_live_override = staging_live_override
        self.manifest_fetched: bool = False
        self.last_progress_at: float = 0.0
        self.last_contact_at: float = 0.0
        self.done_event = threading.Event()
        self.error_message: str | None = None
        self.stopped_by_user: bool = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._idle_timer: threading.Timer | None = None
        self._timer_lock = threading.Lock()
        self._baseline_thread_id: str = ""
        self._baseline_urls: dict[str, str] = {}
        if not self.skip_uploaded:
            _sr, _cf, base_urls, _gid, base_tid = self._load_tracker_confirmed()
            self._baseline_thread_id = base_tid
            self._baseline_urls = {self._discord_norm(k): v for k, v in base_urls.items()}

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("LocalUploadServer is not started.")
        return int(self._server.server_address[1])

    def _is_manifest(self, path: Path) -> bool:
        return path.name == self.manifest_path.name

    def _served_size(self, path: Path) -> int:
        return len(self._public_manifest) if self._is_manifest(path) else path.stat().st_size

    def _open_served(self, path: Path) -> BinaryIO:
        return io.BytesIO(self._public_manifest) if self._is_manifest(path) else path.open("rb")

    def _emit_status(self, msg: str) -> None:
        _LOG.info(msg)
        if self.status_cb:
            self.status_cb(msg)

    def _emit_progress(self, pct: float) -> None:
        if self.progress_cb:
            self.progress_cb(max(0.0, min(100.0, pct)))

    def _recompute_overall_progress(self) -> float:
        """Compute overall upload percentage weighted by byte size across all staged files."""
        total_bytes = sum(self._file_sizes.values())
        if total_bytes <= 0:
            return 0.0
        done_bytes = sum(
            self._file_sizes[name] * self._file_progress.get(name, 0.0)
            for name in self._file_sizes
        )
        return max(0.0, min(100.0, (done_bytes / total_bytes) * 100.0))

    @staticmethod
    def _discord_norm(name: str) -> str:
        return re.sub(r"[^A-Za-z0-9._-]+", "", name).lower()

    def _load_tracker_confirmed(self) -> tuple[bool, set[str], dict[str, str], str, str]:
        """Read bot tracker_state.json safely to identify already-confirmed files and thread resume target."""
        if self.bot_data_dir is None:
            return False, set(), {}, "", ""
        state_file = self.bot_data_dir / "tracker_state.json"
        if not state_file.is_file():
            return False, set(), {}, "", ""
        try:
            store = ArchiveTrackerStore(state_file)
            entry = store.get_archive(self.manifest.archive_name)
            if entry is None:
                return False, set(), {}, "", ""
            staging_registered = bool(entry.expected_chunks and entry.total_chunks and entry.manifest_on_discord)
            confirmed = {
                str(rec["filename"])
                for rec in entry.recorded_chunks.values()
                if rec.get("status") == "VERIFIED" and rec.get("filename")
            }
            urls = {
                str(rec["filename"]): str(rec["message_url"])
                for rec in entry.recorded_chunks.values()
                if rec.get("filename") and rec.get("message_url")
            }
            thread_id = str(entry.channel_id or "")
            guild_id = str(entry.guild_id or "")
            return staging_registered, confirmed, urls, guild_id, thread_id
        except Exception:
            return False, set(), {}, "", ""

    def _reset_idle_timer(self) -> None:
        if self.idle_timeout_s <= 0:
            return
        with self._timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if self._server is None:
                return
            t = threading.Timer(self.idle_timeout_s, self._on_idle_timeout)
            t.daemon = True
            t.start()
            self._idle_timer = t

    def _on_idle_timeout(self) -> None:
        if self.done_event.is_set():
            return
        self.error_message = f"LocalUploadServer timed out after {int(self.idle_timeout_s)}s of inactivity."
        self._emit_status(self.error_message)
        self.done_event.set()
        self.stop()

    def _schedule_completion_shutdown(self) -> None:
        if not self.auto_shutdown_on_done:
            return
        t = threading.Timer(0.5, self.stop)
        t.daemon = True
        t.start()

    def _check_archive_name_conflict(self) -> None:
        """Refuse to upload if the tracker already holds a *different* archive under this name.

        Both archives would share chunk filenames, so the new chunks would be skipped as
        "already uploaded" and the index would keep the old archive's Bitwarden password.
        """
        if self.bot_data_dir is None:
            return
        state_file = self.bot_data_dir / "tracker_state.json"
        if not state_file.is_file():
            return
        try:
            entry = ArchiveTrackerStore(state_file).get_archive(self.manifest.archive_name)
        except Exception:
            return
        if entry is None:
            return
        new_id = self.manifest.bitwarden_item_id
        old_id = entry.bitwarden_item_id
        other_item = bool(new_id and old_id and new_id != old_id)
        if other_item or (entry.recorded_chunks and not ArchiveTrackerStore.is_same_backup(entry, self.manifest)):
            raise BrowserUploadError(
                f"An earlier backup named '{self.manifest.archive_name}' was already uploaded with a different "
                "password. Uploading this one would be skipped as a duplicate.",
                code="ERR_ARCHIVE_NAME_CONFLICT",
                remediation="Encrypt & Stage the source again so it gets a unique archive name, then upload that.",
            )

    def start(self) -> int:
        """Start the localhost server in a background daemon thread and return the bound port."""
        if self._server is not None:
            return self.port
        self._check_archive_name_conflict()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 120

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _LOG.debug("LocalUploadServer: " + format, *args)

            def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
                try:
                    msg = format % args if args else format
                except Exception:
                    msg = str(format)
                _LOG.warning("LocalUploadServer error: %s", scrub_text(msg))

            def _send_cors_headers(self) -> None:
                origin = (self.headers.get("Origin") or "").strip()
                if origin in _ALLOWED_CORS_ORIGINS:
                    self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Disbott-Token, Range")
                self.send_header("Access-Control-Expose-Headers", "Accept-Ranges, Content-Range, Content-Length")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Max-Age", "600")

            def _check_host_and_origin(self) -> bool:
                host = (self.headers.get("Host") or "").strip().lower()
                if host != f"127.0.0.1:{parent.port}":
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Untrusted Host header"})
                    return False
                origin = (self.headers.get("Origin") or "").strip()
                if origin not in _ALLOWED_CORS_ORIGINS:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Untrusted or missing Origin header"})
                    return False
                return True

            def _check_auth(self, parsed_query: dict[str, list[str]]) -> bool:
                if not self._check_host_and_origin():
                    return False
                # Header only (audit M4): a token in the URL ends up in browser history, proxy logs and
                # console error messages. ``parsed_query`` is ignored on purpose.
                h_tok = self.headers.get("X-Disbott-Token", "")
                # As bytes: compare_digest raises TypeError for text with non-ASCII characters.
                if h_tok and secrets.compare_digest(h_tok.encode("utf-8"), parent.token.encode("utf-8")):
                    parent.last_contact_at = time.monotonic()
                    parent._reset_idle_timer()
                    return True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid or missing upload token"})
                return False

            def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    self.wfile.write(raw)
                    self.wfile.flush()
                except (ConnectionError, TimeoutError):
                    return

            def do_OPTIONS(self) -> None:  # noqa: N802
                if not self._check_host_and_origin():
                    return
                self.send_response(HTTPStatus.NO_CONTENT)
                self._send_cors_headers()
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not self._check_auth(query):
                    return

                if parsed.path == "/manifest":
                    parent.manifest_fetched = True
                    staging_reg, confirmed_names, msg_urls, guild_id, thread_id = parent._load_tracker_confirmed()
                    staging_live = (
                        parent.staging_live_override
                        if parent.staging_live_override is not None
                        else staging_reg
                    )
                    norm_confirmed = {parent._discord_norm(c) for c in confirmed_names}
                    norm_urls = {parent._discord_norm(k): v for k, v in msg_urls.items()}
                    items = []
                    for fpath in parent.files:
                        mime, _ = mimetypes.guess_type(fpath.name)
                        is_staging = fpath.name == parent.manifest_path.name
                        fnorm = parent._discord_norm(fpath.name)
                        already_up = (
                            staging_live
                            if is_staging
                            else (fpath.name in confirmed_names or fnorm in norm_confirmed)
                        )
                        is_done = bool(already_up and parent.skip_uploaded)
                        if is_done:
                            parent._file_progress[fpath.name] = 1.0
                        items.append(
                            {
                                "name": fpath.name,
                                "size": parent._served_size(fpath),
                                "mime": mime or "application/octet-stream",
                                "already_uploaded": is_done,
                                "message_url": msg_urls.get(fpath.name) or norm_urls.get(fnorm, ""),
                            }
                        )
                    parent._emit_progress(parent._recompute_overall_progress())
                    has_thread = bool((staging_live or confirmed_names) and guild_id and thread_id)
                    resume_url = (
                        f"https://discord.com/channels/{guild_id}/{thread_id}"
                        if (parent.skip_uploaded and has_thread)
                        else ""
                    )
                    forum_title = (
                        parent.manifest.archive_filename
                        if parent.manifest.private_title
                        else (parent.manifest.original_name or parent.manifest.archive_filename)
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "archive_name": parent.manifest.archive_name,
                            "archive_filename": parent.manifest.archive_filename,
                            "original_name": parent.manifest.original_name,
                            "private_title": parent.manifest.private_title,
                            "forum_title": forum_title,
                            "forum_post_body": build_forum_post_body(parent.manifest),
                            "bot_active": bool(parent.bot_active_fn and parent.bot_active_fn()),
                            "thread_id": thread_id if (staging_live or confirmed_names) else "",
                            "resume_url": resume_url,
                            "total_files": len(items),
                            "files": items,
                        },
                    )
                    return

                if parsed.path == "/bot-confirm":
                    fname = query.get("filename", [""])[0]
                    staging_reg, confirmed_names, msg_urls, _gid, thread_id = parent._load_tracker_confirmed()
                    norm_confirmed = {parent._discord_norm(c) for c in confirmed_names}
                    norm_urls = {parent._discord_norm(k): v for k, v in msg_urls.items()}
                    fname_norm = parent._discord_norm(fname)
                    is_staging = fname == parent.manifest_path.name
                    if not parent.skip_uploaded:
                        if is_staging:
                            confirmed = bool(staging_reg and thread_id and thread_id != parent._baseline_thread_id)
                        else:
                            new_url = norm_urls.get(fname_norm, "")
                            confirmed = bool(
                                fname_norm in norm_confirmed
                                and new_url
                                and new_url != parent._baseline_urls.get(fname_norm, "")
                            )
                    else:
                        confirmed = staging_reg if is_staging else (fname in confirmed_names or fname_norm in norm_confirmed)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "filename": fname,
                            "confirmed": confirmed,
                            "bot_active": bool(parent.bot_active_fn and parent.bot_active_fn()),
                            "message_url": msg_urls.get(fname) or norm_urls.get(fname_norm, ""),
                        },
                    )
                    return

                if parsed.path.startswith("/files/"):
                    filename = unquote(parsed.path[len("/files/"):])
                    fpath = parent._file_map.get(filename)
                    if fpath is None or not fpath.is_file():
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"File not found: {filename}"})
                        return

                    size = parent._served_size(fpath)
                    mime, _ = mimetypes.guess_type(fpath.name)
                    range_hdr = (self.headers.get("Range") or "").strip()
                    start = 0
                    end = max(0, size - 1)
                    is_partial = False
                    if range_hdr and size > 0:
                        m_range = re.fullmatch(r"bytes=(\d+)-(\d*)", range_hdr, re.IGNORECASE)
                        if m_range:
                            start = int(m_range.group(1))
                            end = int(m_range.group(2)) if m_range.group(2) else (size - 1)
                            if start >= size or end < start or end >= size:
                                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                                self._send_cors_headers()
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self.send_header("Connection", "close")
                                self.end_headers()
                                self.close_connection = True
                                return
                            is_partial = True
                    content_len = (end - start + 1) if size > 0 else 0

                    self.send_response(HTTPStatus.PARTIAL_CONTENT if is_partial else HTTPStatus.OK)
                    self._send_cors_headers()
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    if is_partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(content_len))
                    # Dedicated connection per chunk avoids stale HTTP/1.1 keep-alive sockets after 90s uploads
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True

                    remaining = content_len
                    try:
                        with parent._open_served(fpath) as fh:
                            if start > 0:
                                fh.seek(start)
                            while remaining > 0:
                                buf = fh.read(min(_STREAM_CHUNK_BYTES, remaining))
                                if not buf:
                                    break
                                self.wfile.write(buf)
                                remaining -= len(buf)
                                parent.last_contact_at = time.monotonic()
                            self.wfile.flush()
                    except (ConnectionError, TimeoutError):
                        return
                    except OSError as exc:
                        _LOG.warning("LocalUploadServer stream error for %s: %s", filename, exc)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not self._check_auth(query):
                    return

                if parsed.path != "/status":
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                    return
                if length < 0 or length > _MAX_STATUS_BODY_BYTES:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Status payload too large"})
                    return
                body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(body.decode("utf-8"))
                except Exception:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                    return

                event = str(data.get("event", ""))
                filename = str(data.get("filename", ""))
                try:
                    idx = int(data.get("index", 0) or 0)
                    total = int(data.get("total", len(parent.files)) or len(parent.files))
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid index or total"})
                    return
                msg = str(data.get("message", ""))

                if event == "start":
                    parent._emit_status(f"Discord paste uploader connected ({msg or f'{total} file(s)'}).")
                    parent._emit_progress(parent._recompute_overall_progress())
                elif event == "file_start":
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(parent._file_progress[filename], 0.01)
                        parent._emit_progress(parent._recompute_overall_progress())
                    parent._emit_status(f"Fetching ({idx}/{total}): {filename}...")
                elif event == "file_pasted":
                    parent.last_progress_at = time.monotonic()
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(parent._file_progress[filename], 0.02)
                        parent._emit_progress(parent._recompute_overall_progress())
                    parent._emit_status(f"Pasted into Discord ({idx}/{total}): {filename}")
                elif event == "file_uploading":
                    parent.last_progress_at = time.monotonic()
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(parent._file_progress[filename], 0.02)
                        parent._emit_progress(parent._recompute_overall_progress())
                    parent._emit_status(f"Uploading to Discord servers ({idx}/{total}): {filename}...")
                elif event == "file_progress":
                    parent.last_progress_at = time.monotonic()
                    try:
                        pct_val = max(0.0, min(99.0, float(data.get("percent", 0) or 0)))
                    except (TypeError, ValueError):
                        pct_val = 0.0
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(
                            parent._file_progress[filename],
                            pct_val / 100.0,
                        )
                        parent._emit_progress(parent._recompute_overall_progress())
                    if parent.chunk_progress_cb is not None and filename:
                        try:
                            parent.chunk_progress_cb(filename, pct_val)
                        except Exception:
                            _LOG.exception("Upload chunk progress callback failed")
                elif event == "file_sent":
                    parent.last_progress_at = time.monotonic()
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = 1.0
                    parent._emit_status(f"Verified sent ({idx}/{total}): {filename}")
                    parent._emit_progress(parent._recompute_overall_progress())
                elif event == "paused":
                    parent._emit_status("Discord paste uploader paused in browser HUD.")
                elif event == "resumed":
                    parent._emit_status("Discord paste uploader resumed.")
                elif event == "stopped":
                    parent.stopped_by_user = True
                    parent._emit_status("Discord paste uploader stopped by user from browser HUD.")
                    parent.done_event.set()
                    parent._schedule_completion_shutdown()
                elif event == "error":
                    parent.error_message = msg or "Unknown browser paste error"
                    parent._emit_status(f"Upload error: {parent.error_message}")
                    parent.done_event.set()
                    parent._schedule_completion_shutdown()
                elif event == "done":
                    for fname in parent._file_progress:
                        parent._file_progress[fname] = 1.0
                    parent._emit_progress(100.0)
                    parent._emit_status(msg or f"All {total} staged file(s) uploaded and verified!")
                    parent.done_event.set()
                    parent._schedule_completion_shutdown()

                if parent.event_cb is not None:
                    try:
                        parent.event_cb(event, filename, idx, total)
                    except Exception:  # a UI callback must never break the upload bridge
                        _LOG.exception("Upload event callback failed")

                self._send_json(HTTPStatus.OK, {"ok": True})

        class _UploadThreadingHTTPServer(ThreadingHTTPServer):
            """Caps concurrent connections so a local process cannot exhaust threads (audit M4)."""

            daemon_threads = True

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._slots = threading.BoundedSemaphore(_MAX_CONCURRENT_CONNECTIONS)
                super().__init__(*args, **kwargs)

            def process_request(self, request: Any, client_address: Any) -> None:
                if not self._slots.acquire(blocking=False):
                    _LOG.warning("Upload bridge busy (%d connections); dropping a new one.", _MAX_CONCURRENT_CONNECTIONS)
                    self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, client_address)
                except BaseException:
                    self._slots.release()
                    raise

            def process_request_thread(self, request: Any, client_address: Any) -> None:
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    self._slots.release()

        self._server = _UploadThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._reset_idle_timer()
        return self.port

    def build_paste_script(self, delay_ms: int = 1500) -> str:
        """Build the browser paste script bound to this server's port and token."""
        return generate_discord_paste_script(
            self.port,
            self.token,
            delay_ms=delay_ms,
            skip_uploaded=self.skip_uploaded,
        )

    def stop(self) -> None:
        """Shut down the localhost HTTP server cleanly."""
        with self._timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        if self._server is not None:
            srv = self._server
            self._server = None
            self._thread = None
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
